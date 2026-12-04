"""Stream cleanup: with one recording per person, keep each microphone quiet while its owner isn't talking.

Every person's track is open for the whole conversation, so mixed together the tracks put breaths,
clicks, chair creaks and every little "yeah" and "mm-hmm" under whoever is speaking. From each track's
loudness outline (10 ms steps) this module works out when its owner is really talking and gives the
track a volume curve:

    full volume   through their turns (pauses included, until someone else speaks), and for short
                  things said in the clear: a "yeah" in a pause, a laugh after the punchline
    silent        the rest of the time: the room's own noise, breaths, clicks and bumps, and short
                  sounds made while someone else has the floor (the "interruptions")

Nothing is thrown away. The build keeps every cleaned track (`<episode>/tracks/`), so an interruption
can be brought back (`restore`), a stretch taken out by hand (`quiet`), and the episode mixed again in
a few minutes without cleaning the voices again.

How it decides (tuned on The Dig 5.4, Dec 3, 2026: three StreamYard tracks, 1 h 42 min):

1. Sound: the track is louder than its own background by OVER_FLOOR dB, or within UNDER_TALK dB of how
   loud its owner talks, whichever is higher. Dips shorter than JOIN don't end a sound.
2. Voice: a sound whose loudest moment comes within VOICE_UNDER dB of the talking level and that lasts
   VOICE_MIN. Everything else (a click, a breath, a bump) is noise.
3. Phrases: voices closer together than PHRASE_GAP. A phrase with TURN_SOUND seconds of sound in it, one
   unbroken sound of TURN_ONE, or TURN_SPAN from start to end (a laugh is mostly gaps) is a turn: its owner
   is talking, and has the floor through pauses up to FLOOR_GAP.
4. A shorter phrase stays if it is within NEAR_TURN of its owner's own turn (that turn's first or last
   words), or if less than UNDER of it lands on someone else's talking: a "yeah" in the talker's pause
   stays, one on top of their words goes.
5. What lands on someone else's talking is told apart by speech to text on that person's own track (when
   the build has it): words ("yeah", "right", a false start) make it an interruption, which goes and is
   listed with what was said; no words but loud (within REACTION_UNDER dB of the talking level for
   REACTION_MIN) is a laugh or another reaction, which stays; no words and quiet is noise. Without speech
   to text, everything short on top of someone's talking counts as an interruption.
6. What stays gets room before and after, follows its sound down to the background, takes the breath
   before it along, and stays open through its owner's own pauses (up to HOLD) while nobody else talks.
"""

from __future__ import annotations

import bisect
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

import numpy as np

from . import audio

HOP = audio.HOP

# 1. Sound
OVER_FLOOR = 12.0  # dB over the track's own background...
UNDER_TALK = 30.0  # ...or this far under its owner's talking level, whichever is higher
FLOOR_CAP = 20.0  # ...but never closer to the talking level than this, however loud the room is
JOIN = 0.25  # seconds: a dip shorter than this inside a word doesn't end a sound
TALK_OVER_FLOOR = 15.0  # dB: a track whose loudest part isn't this far over its background has nobody talking on it
BACKGROUND_WINDOW = 30.0  # seconds: the background level is read from the quietest moments of each window
# 2. Voice
VOICE_UNDER = 18.0  # dB under the talking level its loudest moment may be
VOICE_MIN = 0.12  # seconds
# 3. Phrases and turns
PHRASE_GAP = 0.5
TURN_SOUND = 0.7
TURN_ONE = 0.8
TURN_SPAN, TURN_SPAN_SOUND = 1.0, 0.5  # this long from start to end, with at least this much sound in it
FLOOR_GAP = 0.8
# 4. Short phrases
NEAR_TURN = 1.0
UNDER = 0.5
# 5. Words or a laugh
REACTION_UNDER = 6.0  # dB under the talking level its loudest moment may be
REACTION_MIN = 0.2  # seconds of sound
WORD_ROOM = 0.10  # seconds either side of a phrase where a word still counts as part of it
LAUGHS = {"ha", "hah", "haha", "hahaha", "hahahaha", "heh", "hehe", "hehehe"}  # speech to text's ways of writing a laugh
# 6. What stays
BEFORE, AFTER = 0.10, 0.20  # seconds of room kept before and after
REACH_BEFORE, REACH_AFTER = 0.25, 0.40  # how far to follow a sound down to the background
ABOVE_FLOOR = 8.0  # dB over the background that still counts as part of the sound
BREATH = 0.8  # seconds: a quiet sound this short, right before a turn, is its breath and stays
BREATH_GAP = 0.3
HOLD = 2.5  # seconds: a talker's microphone stays open through their own pauses this long...
ATTACK, RELEASE = 0.04, 0.15  # seconds of fade in and fade out
BRIDGE = ATTACK + RELEASE + 0.16  # stretches closer than this are joined, so a microphone doesn't flutter
# Matching the voices' levels
MATCH_LIMIT = 12.0  # dB: the most a track is turned up or down to match the others
MATCH_MIN_TALK = 3.0  # seconds of talking needed before a track's level is trusted

Range = tuple[float, float]


@dataclass
class Track:
    id: str  # the recording's id in the episode
    name: str  # who it is
    env: np.ndarray  # loudness outline in dB, one reading per HOP, in recording time


@dataclass
class Phrase:
    a: int  # first reading
    b: int  # reading after the last
    sound: float  # seconds of sound in it
    longest: float  # its longest unbroken sound, seconds
    peak: float  # dB
    kind: str = ""  # "turn", "edge" (first or last words of a turn), "aside" (in the clear), "reaction" (a laugh
    # on top of someone's talking), "interruption" (words on top of someone's talking) or "noise"
    under: float = 0.0  # share of it that lands on someone else's talking
    said: str | None = None  # an interruption's words, when speech to text heard the track


@dataclass
class Result:
    keeps: dict[str, list[Range]]  # track id -> stretches at full volume, recording time
    gains: dict[str, float]  # track id -> dB to match the voices' levels
    interruptions: list[dict[str, Any]]  # what was taken out for being on top of someone else's talking
    tracks: list[dict[str, Any]]  # numbers for each track, for the report
    reactions: list[dict[str, Any]] = field(default_factory=list)  # laughs on top of talking that stayed
    on: bool = True
    heard_words: bool = False  # speech to text was there to tell words from laughs

    def report(self) -> dict[str, Any]:
        return {"on": self.on, "words": self.heard_words, "tracks": self.tracks,
                "interruptions": self.interruptions, "reactions": self.reactions}


# ------------------------------------------------------------------ measuring
def outline(path: Path, offset: float, total: float) -> np.ndarray:
    """A working file's loudness outline placed in recording time (it starts `offset` seconds in)."""
    env = audio.envelope(audio.Pcm(path))
    n = max(1, int(round(total / HOP)))
    out = np.full(n, -120.0, dtype=np.float32)
    a = max(0, int(round(offset / HOP)))
    m = max(0, min(len(env), n - a))
    out[a:a + m] = env[:m]
    return out


def talk_level(env: np.ndarray) -> float:
    """How loud this track's owner talks, in dBFS: the upper part of the top 30 dB of the track, so it
    comes out the same whether they talk for five minutes or for ninety."""
    heard = env[env > -100.0]
    if heard.size < 10:
        return -90.0
    top = float(np.percentile(heard, 99.9))
    speech = heard[heard > top - 30.0]
    return float(np.percentile(speech, 75))


def background(env: np.ndarray, window: float = BACKGROUND_WINDOW) -> np.ndarray:
    """The track's background level through the recording (dB per reading): the quietest 5% of each
    window, joined smoothly. It follows a fan that comes on halfway; talking never fills 95% of a window."""
    n = len(env)
    size = max(1, int(round(window / HOP)))
    if n < 2 * size:
        return np.full(n, float(np.percentile(env, 5)) if n else -120.0, dtype=np.float32)
    k = n // size
    blocks = np.percentile(env[:k * size].reshape(k, size), 5, axis=1)
    centres = (np.arange(k) + 0.5) * size
    return np.interp(np.arange(n), centres, blocks).astype(np.float32)


def _runs(mask: np.ndarray) -> np.ndarray:
    edges = np.flatnonzero(np.diff(np.concatenate([[False], mask, [False]]).astype(np.int8)))
    return edges.reshape(-1, 2)


def _join(runs: Iterable[tuple[int, int]], gap: int) -> list[list[int]]:
    out: list[list[int]] = []
    for a, b in runs:
        if out and a - out[-1][1] < gap:
            out[-1][1] = int(b)
        else:
            out.append([int(a), int(b)])
    return out


@dataclass
class _Heard:
    """One track, listened to."""

    track: Track
    talk: float
    floor: np.ndarray
    active: np.ndarray  # readings with sound
    sounds: list[list[int]]  # every sound, as [first reading, reading after the last]
    starts: list[int]  # where each sound starts (for looking one up)
    voiced: list[bool]  # which of them are voices
    phrases: list[Phrase]
    has_floor: np.ndarray  # readings where this person has the floor (their turns and the short pauses in them)
    talking: np.ndarray  # readings where a turn of theirs is actually sounding


def _listen(track: Track) -> _Heard:
    env = track.env
    talk = talk_level(env)
    floor = background(env)
    gate = np.maximum(np.minimum(floor, talk - FLOOR_CAP - OVER_FLOOR) + OVER_FLOOR, talk - UNDER_TALK)
    active = env >= gate
    if len(env) and talk < float(np.median(floor)) + TALK_OVER_FLOOR:  # only background: nobody talks on this track
        active = np.zeros(len(env), dtype=bool)
    sounds = _join(_runs(active), int(round(JOIN / HOP)))
    voiced, voices = [], []
    for a, b in sounds:
        peak = float(env[a:b].max())
        is_voice = peak >= talk - VOICE_UNDER and (b - a) * HOP >= VOICE_MIN
        voiced.append(is_voice)
        if is_voice:
            voices.append((a, b, peak, float(active[a:b].sum()) * HOP))
    phrases: list[Phrase] = []
    gap = int(round(PHRASE_GAP / HOP))
    for a, b, peak, sound in voices:
        if phrases and a - phrases[-1].b < gap:
            p = phrases[-1]
            p.b, p.sound, p.longest, p.peak = b, p.sound + sound, max(p.longest, (b - a) * HOP), max(p.peak, peak)
        else:
            phrases.append(Phrase(a, b, sound, (b - a) * HOP, peak))
    has_floor = np.zeros(len(env), dtype=bool)
    talking = np.zeros(len(env), dtype=bool)
    last_end = None
    hold = int(round(FLOOR_GAP / HOP))
    for p in phrases:
        if (p.sound >= TURN_SOUND or p.longest >= TURN_ONE
                or ((p.b - p.a) * HOP >= TURN_SPAN and p.sound >= TURN_SPAN_SOUND)):
            p.kind = "turn"
            start = last_end if last_end is not None and p.a - last_end < hold else p.a
            has_floor[start:p.b] = True
            talking[p.a:p.b] = active[p.a:p.b]
            last_end = p.b
    return _Heard(track, talk, floor, active, sounds, [a for a, _ in sounds], voiced, phrases, has_floor, talking)


# ------------------------------------------------------------------- deciding
def _near_own_turn(heard: _Heard) -> None:
    """Short phrases right before or after their owner's own turn are that turn's first or last words."""
    turns = [p for p in heard.phrases if p.kind == "turn"]
    if not turns:
        return
    starts = [p.a for p in turns]
    near = int(round(NEAR_TURN / HOP))
    for p in heard.phrases:
        if p.kind:
            continue
        k = bisect.bisect_left(starts, p.a)
        after = turns[k].a - p.b if k < len(turns) else None  # the next turn starts this long after it
        before = p.a - turns[k - 1].b if k > 0 else None  # the turn before ended this long before it
        if (after is not None and after < near) or (before is not None and before < near):
            p.kind = "edge"


def _stretch(heard: _Heard, p: Phrase) -> tuple[int, int]:
    """Where a phrase that stays really starts and ends: follow its sound down to the background and,
    for a turn, take the breath before it along."""
    env, floor, n = heard.track.env, heard.floor, len(heard.track.env)
    a, b = p.a, p.b
    if p.kind in ("turn", "edge"):  # a quiet sound just before it (a breath in) belongs to it
        k = bisect.bisect_left(heard.starts, a) - 1
        if k >= 0 and not heard.voiced[k]:
            sa, sb = heard.sounds[k]
            if a - sb < BREATH_GAP / HOP and (sb - sa) * HOP <= BREATH:
                a = sa
    lo = max(0, a - int(round(REACH_BEFORE / HOP)))
    while a > lo and env[a - 1] > floor[a - 1] + ABOVE_FLOOR:
        a -= 1
    hi = min(n, b + int(round(REACH_AFTER / HOP)))
    while b < hi and env[b] > floor[b] + ABOVE_FLOOR:
        b += 1
    return a, b


def merge(ranges: Iterable[Range], gap: float = 0.0) -> list[Range]:
    """Stretches in order, with any that overlap or lie closer than `gap` joined."""
    out: list[list[float]] = []
    for a, b in sorted((float(a), float(b)) for a, b in ranges if b > a):
        if out and a - out[-1][1] <= gap:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


def subtract(ranges: Iterable[Range], holes: Iterable[Range]) -> list[Range]:
    """`ranges` with every part inside `holes` taken out."""
    out = merge(ranges)
    for ha, hb in merge(holes):
        nxt: list[Range] = []
        for a, b in out:
            if hb <= a or ha >= b:
                nxt.append((a, b))
                continue
            if ha > a:
                nxt.append((a, ha))
            if hb < b:
                nxt.append((hb, b))
        out = nxt
    return out


def _said(heard_words: tuple[list[float], list[str]] | None, a: float, b: float) -> str | None:
    """The words this person says between two recording times (None when their track wasn't transcribed);
    laughs written out as words don't count."""
    if heard_words is None:
        return None
    mids, texts = heard_words
    i, j = bisect.bisect_left(mids, a - WORD_ROOM), bisect.bisect_right(mids, b + WORD_ROOM)
    words = [w for w in texts[i:j] if "".join(c for c in w.lower() if c.isalpha()) not in LAUGHS]
    return " ".join(words)


def _wanted(items: Iterable[dict[str, Any]] | None, track_id: str) -> list[Range]:
    return [(float(x["start"]), float(x["end"])) for x in items or [] if x.get("track") == track_id]


def analyse(tracks: list[Track], *, on: bool = True, restore: Iterable[dict[str, Any]] | None = None,
            quiet: Iterable[dict[str, Any]] | None = None,
            words: dict[str, list[tuple[float, float, str]]] | None = None) -> Result:
    """Decide what each microphone keeps. `restore` and `quiet` are Nick's own choices, as
    {"track": id, "start": s, "end": s}: stretches to bring back, and stretches to silence.
    `words` is speech to text on each person's own track, as track id -> [(start, end, word)] in
    recording time; with it, laughs on top of someone's talking stay and interruptions come with their words.
    With on=False every microphone stays open (the tracks are only matched in level and mixed)."""
    heard = [_listen(t) for t in tracks]
    spoken_by: dict[str, tuple[list[float], list[str]]] = {}
    for track_id, items in (words or {}).items():
        ordered = sorted(((float(a) + float(b)) / 2, str(w)) for a, b, w in items)
        spoken_by[track_id] = ([m for m, _ in ordered], [w for _, w in ordered])
    total = max((len(t.env) for t in tracks), default=0) * HOP
    keeps: dict[str, list[Range]] = {}
    interruptions: list[dict[str, Any]] = []
    reactions: list[dict[str, Any]] = []
    numbers: list[dict[str, Any]] = []
    for k, h in enumerate(heard):
        n = len(h.track.env)
        others = np.zeros(n, dtype=bool)  # someone else has the floor
        talked_over = np.zeros(n, dtype=bool)  # someone else's turn is sounding
        for j, o in enumerate(heard):
            if j != k:
                others[:len(o.has_floor)] |= o.has_floor[:n]
                talked_over[:len(o.talking)] |= o.talking[:n]
        _near_own_turn(h)
        kept: list[Range] = []
        for p in h.phrases:
            if not p.kind:
                p.under = float(talked_over[p.a:p.b].mean()) if p.b > p.a else 0.0
                if p.under < UNDER:
                    p.kind = "aside"
                else:
                    p.said = _said(spoken_by.get(h.track.id), p.a * HOP, p.b * HOP)
                    if p.said is None or p.said:
                        p.kind = "interruption"
                    elif p.peak >= h.talk - REACTION_UNDER and p.sound >= REACTION_MIN:
                        p.kind = "reaction"
                    else:
                        p.kind = "noise"
            if p.kind in ("interruption", "noise"):
                continue
            a, b = _stretch(h, p)
            kept.append((max(0.0, a * HOP - BEFORE), min(total, b * HOP + AFTER)))
        kept = merge(kept, BRIDGE)
        # A talker's microphone stays open through their own pauses while nobody else has the floor.
        held: list[Range] = []
        for a, b in kept:
            if held and a - held[-1][1] <= HOLD and not others[int(held[-1][1] / HOP):int(a / HOP)].any():
                held[-1] = (held[-1][0], b)
            else:
                held.append((a, b))
        own = merge(held)
        if not on:
            own = [(0.0, total)]
        own = merge(subtract(merge(own + _wanted(restore, h.track.id)), _wanted(quiet, h.track.id)))
        keeps[h.track.id] = own
        gone = [p for p in h.phrases if p.kind == "interruption"] if on else []
        if on:
            reactions += [{"track": h.track.id, "who": h.track.name, "start": round(p.a * HOP, 2),
                           "end": round(p.b * HOP, 2), "level": round(p.peak - h.talk, 1)}
                          for p in h.phrases if p.kind == "reaction"]
        for p in gone:
            a, b = round(p.a * HOP, 2), round(p.b * HOP, 2)
            back = any(ra <= a and rb >= b for ra, rb in own)
            interruptions.append({
                "id": f"x{k + 1}-{int(round(a * 100))}", "track": h.track.id, "who": h.track.name,
                "start": a, "end": b, "sound": round(p.sound, 2), "level": round(p.peak - h.talk, 1),
                "under": round(p.under, 2), "said": p.said, "back": back})
        shut = np.ones(n, dtype=bool)  # readings where this microphone is silent
        for a, b in own:
            shut[int(a / HOP):int(np.ceil(b / HOP))] = False
        spoken = np.zeros(n, dtype=bool)  # readings inside the interruptions
        for p in gone:
            spoken[p.a:p.b] = True
        numbers.append({
            "track": h.track.id, "who": h.track.name, "talk_db": round(h.talk, 1),
            "background_db": round(float(np.median(h.floor)), 1) if n else None,
            "open": round(float((~shut).sum()) * HOP, 1),
            "turns": sum(1 for p in h.phrases if p.kind == "turn"),
            "reactions": sum(1 for p in h.phrases if p.kind == "reaction"),
            "interruptions": sum(1 for x in interruptions if x["track"] == h.track.id and not x["back"]),
            "interruption_seconds": round(float((h.active & shut & spoken).sum()) * HOP, 1),
            "noise_seconds": round(float((h.active & shut & ~spoken).sum()) * HOP, 1),
        })
    interruptions.sort(key=lambda x: (x["start"], x["id"]))
    reactions.sort(key=lambda x: x["start"])
    gains = match_levels(heard)
    for row in numbers:
        row["gain_db"] = gains[row["track"]]
    return Result(keeps=keeps, gains=gains, interruptions=interruptions, tracks=numbers, reactions=reactions, on=on,
                  heard_words=words is not None)


def match_levels(heard: list[_Heard]) -> dict[str, float]:
    """dB to turn each track up or down so everyone talks about as loud: each track's level while its
    owner has the floor (the loud part of it), brought to the middle one."""
    levels: dict[str, float] = {}
    for h in heard:
        env = h.track.env
        talking = h.has_floor & (env >= h.talk - 20.0)
        if talking.sum() * HOP >= MATCH_MIN_TALK:
            levels[h.track.id] = float(10 * np.log10(np.mean(10 ** (env[talking].astype(np.float64) / 10))))
    target = float(np.median(list(levels.values()))) if levels else 0.0
    return {h.track.id: round(float(np.clip(target - levels[h.track.id], -MATCH_LIMIT, MATCH_LIMIT)), 2)
            if h.track.id in levels else 0.0 for h in heard}


# ------------------------------------------------------------------- applying
def curve_points(keeps: list[Range]) -> tuple[list[float], list[float]]:
    """The volume curve as corner points (seconds, 0..1): up over ATTACK before each stretch, down
    over RELEASE after it; shorter where two stretches are close."""
    keeps = merge(keeps)
    xs: list[float] = []
    ys: list[float] = []
    for k, (a, b) in enumerate(keeps):
        room_before = a - keeps[k - 1][1] if k else float("inf")
        room_after = keeps[k + 1][0] - b if k + 1 < len(keeps) else float("inf")
        attack = min(ATTACK, 0.4 * room_before)
        release = min(RELEASE, 0.6 * room_after)
        xs += [a - attack, a, b, b + release]
        ys += [0.0, 1.0, 1.0, 0.0]
    for k in range(1, len(xs)):  # np.interp needs the times to rise
        if xs[k] <= xs[k - 1]:
            xs[k] = xs[k - 1] + 1e-6
    return xs, ys


def apply(src: Path, dst: Path, keeps: list[Range], *, offset: float = 0.0, gain_db: float = 0.0,
          check: Callable[[], None] | None = None) -> Path:
    """Write the working file `src` (which starts `offset` seconds into the recording) to `dst`:
    full volume inside `keeps` (recording time), silent outside, smooth fades between, `gain_db` louder."""
    pcm = audio.Pcm(src)
    frames, rate = pcm.frames, pcm.rate
    if frames == 0:
        dst.write_bytes(b"")
        return dst
    data = pcm.open()[:, 0]
    out = np.memmap(dst, dtype="<f4", mode="w+", shape=(frames,))
    xs, ys = curve_points([(a - offset, b - offset) for a, b in keeps])
    factor = float(10 ** (gain_db / 20.0))
    for pos in range(0, frames, audio.BLOCK):
        if check:
            check()
        chunk = np.asarray(data[pos:pos + audio.BLOCK], dtype=np.float32)
        t0, t1 = pos / rate, (pos + len(chunk)) / rate
        i, j = bisect.bisect_left(xs, t0), bisect.bisect_right(xs, t1)
        if i == j:  # no corner inside this piece: it is all open or all shut
            level = float(np.interp((t0 + t1) / 2, xs, ys)) if xs else 0.0
            out[pos:pos + len(chunk)] = chunk * factor if level > 0.5 else 0.0
            continue
        t = (pos + np.arange(len(chunk), dtype=np.float64)) / rate
        g = np.interp(t, xs, ys) if xs else np.zeros(len(chunk))
        g = np.sin(g * (np.pi / 2)) ** 2  # a rounded fade instead of a straight ramp
        out[pos:pos + len(chunk)] = chunk * (g * factor).astype(np.float32)
    out.flush()
    del out
    return dst


def describe(report: dict[str, Any] | None) -> str | None:
    """One plain sentence for the build's summary."""
    if not report or not report.get("tracks"):
        return None
    if not report.get("on", True):
        return "Stream cleanup is off: every microphone stays open."
    count = sum(1 for x in report.get("interruptions", []) if not x.get("back"))
    noise = sum(t.get("noise_seconds") or 0 for t in report["tracks"])
    laughs = len(report.get("reactions") or [])
    return (f"Stream cleanup: each microphone is silent while its owner isn't talking; "
            f"{count} short interruption{'s' if count != 1 else ''} on top of someone else's talking taken out"
            + (f" ({laughs} laughs and reactions kept)" if report.get("words") else "")
            + f", and {noise:.0f} s of clicks, breaths and other noise.")
