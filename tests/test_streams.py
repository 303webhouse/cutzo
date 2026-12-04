"""Stream cleanup: one recording per person, each microphone silent while its owner isn't talking.
The deciding is tested on made-up loudness outlines; the build on made-up tracks (FFmpeg needed)."""

from pathlib import Path

import numpy as np
import pytest

from cutzo import tools
from cutzo.core import audio
from cutzo.core import streams as st
from cutzo.core.errors import CutzoError, NotFound

FFMPEG = tools.find("ffmpeg") is not None and tools.find("ffprobe") is not None
needs_ffmpeg = pytest.mark.skipif(not FFMPEG, reason="FFmpeg isn't installed here")
RATE = audio.RATE
HOP = st.HOP


def outline(total, pieces, floor=-60.0, seed=0):
    """A loudness outline: background at `floor` dB with (start, end, dB) sounds on it."""
    rng = np.random.default_rng(seed)
    env = floor + rng.normal(0, 1.0, int(total / HOP))
    for a, b, level in pieces:
        env[int(a / HOP):int(b / HOP)] = level + rng.normal(0, 2.0, int(b / HOP) - int(a / HOP))
    return env.astype(np.float32)


def inside(ranges, t):
    return any(a <= t <= b for a, b in ranges)


def three_people():
    alice = st.Track("a", "Alice", outline(60, [(2, 20, -20)], seed=1))
    bob = st.Track("b", "Bob", outline(60, [(5.0, 5.3, -22),  # a "yeah" on top of Alice's talking
                                            (8.0, 8.03, -25),  # a click
                                            (21.0, 21.3, -22),  # a "yeah" after she has finished
                                            (25, 35, -21)], seed=2))
    cat = st.Track("c", "Cat", outline(60, [(10, 10.4, -45),  # a breath
                                            (24.2, 24.5, -24), (25.2, 30, -19),  # "well," then her turn, over Bob's
                                            (40, 40.25, -23), (41.0, 41.3, -23)], floor=-80, seed=3))
    return [alice, bob, cat]


def test_turns_stay_and_a_yeah_on_top_of_talking_goes():
    found = st.analyse(three_people())
    a, b, c = (found.keeps[k] for k in "abc")
    assert len(a) == 1 and a[0][0] == pytest.approx(1.9, abs=0.3) and a[0][1] == pytest.approx(20.2, abs=0.5)
    assert not inside(b, 5.15) and not inside(b, 8.01)  # the "yeah" under Alice and the click are gone
    assert inside(b, 21.15) and inside(b, 30)  # the "yeah" in the clear and Bob's own turn stay
    assert not inside(c, 10.2)  # a breath while someone else talks
    assert inside(c, 24.35) and inside(c, 27)  # the first word of her turn stays with it, though Bob is talking
    assert inside(c, 40.1) and inside(c, 40.7) and inside(c, 41.1)  # her microphone stays open through her own pause
    assert [(x["who"], x["start"]) for x in found.interruptions] == [("Bob", 5.0)]
    assert found.interruptions[0]["id"] == "x2-500" and found.interruptions[0]["said"] is None
    people = {t["who"]: t for t in found.tracks}
    assert people["Bob"]["interruptions"] == 1 and people["Alice"]["interruptions"] == 0
    assert people["Alice"]["turns"] == 1 and people["Alice"]["talk_db"] == pytest.approx(-19, abs=2)
    assert "1 short interruption" in st.describe(found.report())


def test_a_yeah_in_the_talkers_pause_stays():
    alice = st.Track("a", "Alice", outline(30, [(2, 10, -20), (10.6, 18, -20)], seed=1))  # a 0.6 s pause at 10
    bob = st.Track("b", "Bob", outline(30, [(10.15, 10.45, -22), (14.0, 14.3, -22)], seed=2))
    found = st.analyse([alice, bob])
    assert inside(found.keeps["b"], 10.3)  # lands in her pause: nothing of hers is covered
    assert not inside(found.keeps["b"], 14.15)  # lands on her words
    assert len(found.interruptions) == 1 and found.interruptions[0]["start"] == pytest.approx(14.0, abs=0.02)


def test_a_laugh_is_a_turn_even_when_it_is_mostly_gaps():
    alice = st.Track("a", "Alice", outline(30, [(2, 20, -20)], seed=1))
    laugh = [(8.0 + 0.3 * k, 8.14 + 0.3 * k, -18) for k in range(5)]  # ha-ha-ha-ha-ha: 1.3 s, 0.7 s of it sound
    bob = st.Track("b", "Bob", outline(30, laugh, seed=2))
    found = st.analyse([alice, bob])
    assert inside(found.keeps["b"], 8.6) and not found.interruptions


def test_words_tell_an_interruption_from_a_laugh():
    alice = st.Track("a", "Alice", outline(40, [(2, 30, -20)], seed=1))
    bob = st.Track("b", "Bob", outline(40, [(5.0, 5.3, -22),  # "Yeah."
                                            (9.0, 9.4, -18),  # a loud laugh, no words
                                            (13.0, 13.3, -34),  # a quiet grunt, no words
                                            (17.0, 17.4, -19)], seed=2))  # a laugh speech to text wrote as "Ha ha."
    words = {"a": [(2.0 + k, 2.4 + k, "talking") for k in range(28)],
             "b": [(5.05, 5.25, "Yeah."), (17.05, 17.2, "Ha"), (17.2, 17.35, "ha.")]}
    found = st.analyse([alice, bob], words=words)
    kept = found.keeps["b"]
    assert not inside(kept, 5.15) and inside(kept, 9.2) and not inside(kept, 13.15) and inside(kept, 17.2)
    assert [(x["said"], x["start"]) for x in found.interruptions] == [("Yeah.", 5.0)]
    assert [x["start"] for x in found.reactions] == [9.0, 17.0]
    report = found.report()
    assert report["words"] and "(2 laughs and reactions kept)" in st.describe(report)
    # Without speech to text, everything short on top of her talking that sounds like a voice goes.
    plain = st.analyse([alice, bob])
    assert [x["start"] for x in plain.interruptions] == [5.0, 9.0, 13.0, 17.0] and not plain.reactions


def test_bring_back_silence_by_hand_and_off():
    tracks = three_people()
    found = st.analyse(tracks, restore=[{"track": "b", "start": 4.9, "end": 5.5}],
                       quiet=[{"track": "a", "start": 12.0, "end": 13.0}])
    assert inside(found.keeps["b"], 5.15) and found.interruptions[0]["back"] is True
    assert inside(found.keeps["a"], 11.9) and not inside(found.keeps["a"], 12.5) and inside(found.keeps["a"], 13.1)
    assert next(t for t in found.tracks if t["who"] == "Bob")["interruptions"] == 0
    off = st.analyse(tracks, on=False, quiet=[{"track": "a", "start": 12.0, "end": 13.0}])
    assert off.keeps["b"] == [(0.0, 60.0)] and off.keeps["a"] == [(0.0, 12.0), (13.0, 60.0)]
    assert off.interruptions == [] and "off" in st.describe(off.report())


def test_voices_are_matched_in_level():
    loud = st.Track("a", "Alice", outline(60, [(2, 20, -14)], seed=1))
    middle = st.Track("b", "Bob", outline(60, [(22, 40, -20)], seed=2))
    soft = st.Track("c", "Cat", outline(60, [(42, 58, -29)], seed=3))
    silent = st.Track("d", "Dan", outline(60, [], seed=4))
    gains = st.analyse([loud, middle, soft, silent]).gains
    assert gains["a"] == pytest.approx(-6, abs=1) and gains["b"] == pytest.approx(0, abs=0.5)
    assert gains["c"] == pytest.approx(9, abs=1) and gains["d"] == 0.0


def test_ranges_merge_and_subtract():
    assert st.merge([(3, 4), (1, 2), (1.9, 2.5), (2.6, 2.8)], gap=0.2) == [(1.0, 2.8), (3.0, 4.0)]
    assert st.subtract([(0, 10)], [(2, 3), (9, 12)]) == [(0.0, 2.0), (3.0, 9.0)]
    assert st.subtract([(0, 1), (2, 3)], [(0, 5)]) == []


def test_the_volume_curve_is_silent_outside_and_untouched_inside(tmp_path):
    src, dst = tmp_path / "in.f32", tmp_path / "out.f32"
    samples = np.full(6 * RATE, 0.5, dtype=np.float32)
    samples.tofile(src)
    st.apply(src, dst, [(2.0, 3.0), (4.0, 4.5)], offset=0.5, gain_db=-6.0)  # the file starts 0.5 s into the recording
    out = np.fromfile(dst, dtype="<f4")
    assert len(out) == len(samples)
    at = lambda t: out[int(round((t - 0.5) * RATE))]  # noqa: E731 - recording time -> sample
    half = 0.5 * 10 ** (-6 / 20)
    assert at(1.0) == 0 and at(1.9) == 0 and at(3.5) == 0 and at(5.5) == 0
    assert at(2.0) == pytest.approx(half, rel=1e-3) and at(2.5) == pytest.approx(half, rel=1e-4)
    assert at(4.25) == pytest.approx(half, rel=1e-4)
    assert 0 < at(2.0 - st.ATTACK / 2) < half and 0 < at(3.0 + st.RELEASE / 2) < half  # fades, no clicks
    fade = out[int((3.0 - 0.5) * RATE):int((3.0 + st.RELEASE - 0.5) * RATE)]
    assert np.all(np.diff(fade) <= 1e-7)  # down all the way
    # Two stretches very close together: the fades shrink to fit between them.
    xs, ys = st.curve_points([(1.0, 2.0), (2.05, 3.0)])
    assert xs == sorted(xs) and ys == [0.0, 1.0, 1.0, 0.0] * 2


# ----------------------------------------------------------------- the build
def tone(seconds, freq, level=0.3):
    t = np.arange(int(seconds * RATE)) / RATE
    return (level * np.sin(2 * np.pi * freq * t)).astype(np.float32)


def person(total, freq, pieces, seed):
    """One person's track: quiet room noise with (start, length) stretches of their 'voice' (a tone)."""
    out = np.random.default_rng(seed).normal(0, 0.0008, int(total * RATE)).astype(np.float32)
    for start, length in pieces:
        a = int(start * RATE)
        burst = tone(length, freq)
        out[a:a + len(burst)] += burst
    return out


def write_wav(path: Path, samples: np.ndarray) -> Path:
    import wave

    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes((np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes())
    return path


def strength(samples: np.ndarray, start: float, end: float, freq: float) -> float:
    """How much of one pitch there is between two times (dB)."""
    piece = samples[int(start * RATE):int(end * RATE)].astype(np.float64)
    t = np.arange(len(piece)) / RATE
    return float(20 * np.log10(max(1e-9, 2 * abs(np.mean(piece * np.exp(-2j * np.pi * freq * t))))))


ALICE, BOB, CAT = 180.0, 420.0, 660.0  # each person's "voice"


@pytest.fixture()
def three_tracks(tmp_path):
    if not FFMPEG:
        pytest.skip("FFmpeg isn't installed here")
    from cutzo.core import Cutzo

    folder = tmp_path / "raw"
    folder.mkdir()
    write_wav(folder / "Test-Alice_Smith-audio-00h_00m_00s_000ms-StreamYard.wav", person(26, ALICE, [(1.0, 7.0), (14.0, 4.0)], 1))
    write_wav(folder / "Test-Bob_Jones-audio-00h_00m_00s_100ms-StreamYard.wav",
              person(26, BOB, [(3.9, 0.3),  # "yeah" on top of Alice (4.0 s in recording time)
                               (9.9, 3.0),  # his turn
                               (19.4, 0.3)], 2))  # "yeah" after she has finished
    write_wav(folder / "Test-Cat_Lee-audio-00h_00m_00s_000ms-StreamYard.wav", person(26, CAT, [(20.5, 4.0)], 3))
    app = Cutzo(tmp_path / "library", speed=0.0)
    ep_id = app.create_episode(show="The Dig", title="Three tracks")["episode"]["id"]
    app.jobs.wait(app.import_media(ep_id, [str(folder)])["job"]["id"], 60)
    app.set_voice(ep_id, 0)  # no noise removal: these are tones, and it saves time
    yield app, ep_id
    app.jobs.shutdown()


def build(app, ep_id):
    job = app.jobs.wait(app.build_episode(ep_id)["job"]["id"], 300)
    assert job["status"] == "done", job.get("error")
    return np.fromfile(app._ep_dir(ep_id) / "voice.f32", dtype="<f4")


def test_build_with_one_recording_per_person(three_tracks):
    app, ep_id = three_tracks
    assert app.get_episode(ep_id)["streams"] == {
        "on": True, "built": False, "built_on": None, "people": [], "interruptions": [], "taken_out": 0,
        "brought_back": 0, "reactions": None, "quiet": [], "quick_rebuild": False, "summary": None}
    voice = build(app, ep_id)
    ep = app.get_episode(ep_id)
    streams = ep["streams"]
    assert streams["built"] and streams["built_on"] and streams["quick_rebuild"] and streams["taken_out"] == 1
    x = streams["interruptions"][0]
    assert x["who"] == "Bob Jones" and x["start"] == pytest.approx(4.0, abs=0.05) and x["back"] is False
    assert [p["who"] for p in streams["people"]] == ["Alice Smith", "Bob Jones", "Cat Lee"]
    assert any(n.startswith("Stream cleanup: each microphone is silent") for n in ep["build_notes"])
    assert "Stream cleanup: each microphone silent while its owner isn't talking" in ep["voice"]["steps"]
    assert ep["voice"]["steps"][-1] == "Leveling between voices"
    # Alice's turn is there; Bob's "yeah" on top of it is gone; his turn and his "yeah" in the clear are there.
    assert strength(voice, 4.05, 4.25, ALICE) > -30
    assert strength(voice, 4.05, 4.25, BOB) < -70
    assert strength(voice, 11.0, 12.0, BOB) > -30 and strength(voice, 19.55, 19.75, BOB) > -30
    # Nobody talks from 8.0 to 10.0: every microphone is shut, so the mix is silent, not room noise turned up.
    assert float(np.abs(voice[int(8.9 * RATE):int(9.4 * RATE)]).max()) < 1e-4
    original = np.fromfile(app._ep_dir(ep_id) / "original.f32", dtype="<f4")
    assert strength(original, 4.05, 4.25, BOB) > -30  # "hear the original" still has everything
    tracks = sorted(p.name for p in (app._ep_dir(ep_id) / "tracks").iterdir())
    assert len([n for n in tracks if n.endswith(".flac")]) == 3 and len([n for n in tracks if n.endswith(".json")]) == 3


def test_bring_back_silence_and_switch_off_take_a_rebuild(three_tracks):
    app, ep_id = three_tracks
    build(app, ep_id)
    kept = app._ep_dir(ep_id) / "tracks"
    made = {p.name: p.stat().st_mtime_ns for p in kept.glob("*.flac")}
    x = app.get_episode(ep_id)["streams"]["interruptions"][0]
    with pytest.raises(NotFound):
        app.restore_interruption(ep_id, "x9-1")
    res = app.restore_interruption(ep_id, x["id"], source="claude")
    assert res["needs_rebuild"] and "Brought back Bob Jones's 0:04.0" in res["summary"]
    assert res["streams"]["brought_back"] == 1 and app.get_episode(ep_id)["needs_rebuild"]
    with pytest.raises(CutzoError):
        app.restore_interruption(ep_id, x["id"])  # already back
    res = app.quiet_stretch(ep_id, "cat", "0:21", "0:22")
    assert "Silenced Cat Lee's microphone 0:21.0" in res["summary"] and res["streams"]["quiet"][0]["who"] == "Cat Lee"
    with pytest.raises(CutzoError):
        app.quiet_stretch(ep_id, "nobody", 1, 2)
    voice = build(app, ep_id)
    assert {p.name: p.stat().st_mtime_ns for p in kept.glob("*.flac")} == made  # the cleaned tracks were used again
    assert strength(voice, 4.05, 4.25, BOB) > -30  # the "yeah" is back
    assert strength(voice, 20.7, 20.95, CAT) > -30 and strength(voice, 21.2, 21.8, CAT) < -70  # silenced by hand
    ep = app.get_episode(ep_id)
    assert not ep.get("needs_rebuild") and ep["streams"]["interruptions"][0]["back"] and ep["streams"]["taken_out"] == 0
    # Undo takes the silencing back, then the bring-back; switching off leaves every microphone open.
    assert "Silenced Cat Lee" in app.undo(ep_id)["summary"] and app.get_episode(ep_id)["streams"]["quiet"] == []
    assert "Brought back" in app.undo(ep_id)["summary"] and app.get_episode(ep_id)["streams"]["brought_back"] == 0
    app.restore_interruption(ep_id, x["id"])
    assert "again" in app.restore_interruption(ep_id, x["id"], back=False)["summary"]
    q = app.quiet_stretch(ep_id, "Alice Smith", 2.0, 2.5)["streams"]["quiet"][0]
    assert "no longer silenced" in app.unquiet_stretch(ep_id, q["id"])["summary"]
    assert "off" in app.set_stream_cleanup(ep_id, False)["summary"]
    voice = build(app, ep_id)
    ep = app.get_episode(ep_id)
    assert ep["streams"]["on"] is False and ep["streams"]["built_on"] is False and ep["streams"]["interruptions"] == []
    assert "Stream cleanup off: every microphone open" in ep["voice"]["steps"]
    assert strength(voice, 4.05, 4.25, BOB) > -30 and float(np.abs(voice[int(8.9 * RATE):int(9.4 * RATE)]).max()) > 1e-4


def test_stream_cleanup_needs_one_recording_per_person(tmp_path):
    from cutzo.core import Cutzo

    app = Cutzo(tmp_path / "library", speed=0.0)
    try:
        sample = next(e for e in app.list_episodes() if e.get("sample"))
        assert app.get_episode(sample["id"])["streams"] is None
        with pytest.raises(CutzoError):
            app.set_stream_cleanup(sample["id"], False)
    finally:
        app.jobs.shutdown()


def test_engine_and_connector_for_streams(three_tracks):
    from fastapi.testclient import TestClient

    from cutzo import mcp_server
    from cutzo.engine import create_app

    app, ep_id = three_tracks
    build(app, ep_id)
    headers = {"X-Cutzo-Source": "claude"}
    with TestClient(create_app(app, extra_hosts=("testserver",))) as client:
        ep = client.get(f"/api/episodes/{ep_id}").json()
        x = ep["streams"]["interruptions"][0]
        brief = mcp_server._streams_brief(ep["streams"], details=True)
        assert brief["on"] and brief["interruptions_taken_out"] == 1 and brief["interruptions"][0]["id"] == x["id"]
        assert [m["who"] for m in brief["microphones"]] == ["Alice Smith", "Bob Jones", "Cat Lee"]
        assert isinstance(mcp_server._streams_brief(ep["streams"], details=False)["interruptions"], str)
        assert mcp_server._streams_brief(None, details=False) is None
        r = client.post(f"/api/episodes/{ep_id}/streams/restore", json={"id": x["id"]}, headers=headers)
        assert r.status_code == 200 and r.json()["needs_rebuild"]
        assert client.post(f"/api/episodes/{ep_id}/streams/restore", json={"id": "nope"}, headers=headers).status_code == 404
        r = client.post(f"/api/episodes/{ep_id}/streams/quiet", json={"person": "bob", "start": "0:10", "end": "0:11"},
                        headers=headers)
        quiet = r.json()["streams"]["quiet"]
        assert r.status_code == 200 and quiet[0]["by"] == "claude"
        assert client.delete(f"/api/episodes/{ep_id}/streams/quiet/{quiet[0]['id']}", headers=headers).status_code == 200
        assert client.post(f"/api/episodes/{ep_id}/streams", json={"on": False}, headers=headers).json()["summary"].startswith(
            "Stream cleanup off")
        brief = mcp_server._streams_brief(client.get(f"/api/episodes/{ep_id}").json()["streams"], details=False)
        assert brief["on"] is False and "build again" in brief["note"] and brief["brought_back"][0]["who"] == "Bob Jones"
