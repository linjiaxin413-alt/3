import io
import json
import sys
import types
import urllib.error
from fractions import Fraction
from pathlib import Path

import pytest

av = pytest.importorskip("av")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import visual_study as vs  # noqa: E402

REAL_READ_ALL = vs.read_all
GREY = {"dark": 30, "mid": 128, "light": 220, "black": 0}


def make_video(path, scenes, fps=10, size=(320, 180)):
    """A tiny H.264 file: each scene is `seconds` of one grey level with a lighter band across the bottom
    (so it is not a flat picture); "black" is a flat black flash."""
    with av.open(str(path), "w") as c:
        stream = c.add_stream("libx264", rate=fps)
        stream.width, stream.height, stream.pix_fmt = size[0], size[1], "yuv420p"
        n = 0
        for level, seconds in scenes:
            for _ in range(int(seconds * fps)):
                frame = av.VideoFrame(size[0], size[1], "yuv420p")
                y = frame.planes[0]
                rows = y.buffer_size // y.line_size
                band = 0 if level == "black" else 30
                y.update(b"".join(bytes([GREY[level] + (band if r > rows * 3 // 4 else 0)]) * y.line_size for r in range(rows)))
                for plane in frame.planes[1:]:
                    plane.update(bytes([128]) * plane.buffer_size)
                frame.pts, frame.time_base = n, Fraction(1, fps)
                n += 1
                c.mux(stream.encode(frame))
        c.mux(stream.encode(None))


def brightness(jpg):
    with av.open(io.BytesIO(jpg)) as c:
        frame = next(c.decode(video=0))
    return frame.reformat(format="gray").planes[0], frame.width, frame.height


def pic(level):
    return bytes([level]) * 80 + bytes([level + 30]) * 20       # not flat: there is something on it


def test_pick_takes_one_moment_per_stretch_two_thirds_in():
    samples = [(float(t), pic(10)) for t in range(6)] + [(float(t), pic(200)) for t in range(6, 12)]
    assert vs.pick(samples) == [3, 9]


def test_pick_keeps_the_longest_held_screens_when_there_are_too_many():
    samples, t = [], 0
    for level, seconds in ((10, 2), (200, 9), (60, 1), (150, 7), (20, 1), (220, 5)):
        samples += [(float(t + k), pic(level)) for k in range(seconds)]
        t += seconds
    kept = vs.pick(samples, max_frames=3)
    assert [samples[i][1] for i in kept] == [pic(200), pic(150), pic(220)]


def test_pick_never_takes_a_flat_flash():
    black = bytes([0]) * 100
    flicker = []
    for t in range(12):                                     # the 12-21 smoke clip: black and picture in turn
        flicker.append((float(t), black if t % 2 else pic(180 + t)))
    kept = vs.pick(flicker, max_frames=6)
    assert kept and all(not vs.blank(flicker[i][1]) for i in kept)
    assert vs.pick([(0.0, black), (1.0, black)]) == []


def test_pick_looks_again_at_a_slow_screen(tmp_path):
    samples = [(float(t), pic(50)) for t in range(100)]
    assert len(vs.pick(samples, max_gap=45)) == 3          # 0-44, 45-89, 90-99


def test_cut_frames_saves_one_readable_jpeg_per_scene(tmp_path):
    video = tmp_path / "v.mp4"
    make_video(video, [("dark", 4), ("black", 1), ("light", 4), ("mid", 4)])
    index = vs.cut_frames(video, tmp_path)
    assert [i["clock"] for i in index] == ["00:02", "00:07", "00:11"]
    assert json.loads((tmp_path / "frames.json").read_text(encoding="utf-8")) == index
    levels = []
    for item in index:
        plane, w, h = brightness((tmp_path / "frames" / item["file"]).read_bytes())
        assert (w, h) == (320, 180)
        levels.append(bytes(plane)[0])
    assert levels[0] < 60 < levels[2] < 180 < levels[1]


def test_jpeg_can_be_made_narrower_for_a_small_model(tmp_path):
    video = tmp_path / "v.mp4"
    make_video(video, [("mid", 2)])
    index = vs.cut_frames(video, tmp_path)
    small = vs.rescale((tmp_path / "frames" / index[0]["file"]).read_bytes(), 160)
    _, w, h = brightness(small)
    assert (w, h) == (160, 90)


class Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _frames(tmp_path, n=4):
    (tmp_path / "frames").mkdir()
    index = [{"t": float(i * 10), "clock": vs.clock(i * 10), "file": f"t{i * 10:05d}.jpg"} for i in range(n)]
    for item in index:
        (tmp_path / "frames" / item["file"]).write_bytes(b"jpg")
    (tmp_path / "frames.json").write_text(json.dumps(index), encoding="utf-8")
    return index


def _answer(obj):
    return Resp(json.dumps({"message": {"content": json.dumps(obj, ensure_ascii=False)}}).encode())


def test_read_keeps_known_keys_and_picks_up_where_it_stopped(tmp_path):
    _frames(tmp_path)
    calls = []

    def opener(req, timeout=0):
        calls.append(json.loads(req.data)["model"])
        if len(calls) == 2:
            raise urllib.error.HTTPError(req.full_url, 500, "oom", {}, None)
        return _answer({"画面": "代码编辑器", "屏幕文字": ["def main()"], "在做什么": "写代码", "AI工具": "", "多余": 1})
    out = vs.read_all(tmp_path, "m", width=None, opener=opener)
    assert out == {"status": "DONE_WITH_GAPS", "read": 3, "failed": 1, "already": 0}
    rows = [json.loads(x) for x in (tmp_path / "readings.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [r["clock"] for r in rows] == ["00:00", "00:20", "00:30"] and "多余" not in rows[0]
    again = vs.read_all(tmp_path, "m", width=None, opener=lambda req, timeout=0: _answer({"画面": "补上了"}))
    assert again == {"status": "DONE", "read": 1, "failed": 0, "already": 3}


def test_read_stops_when_the_model_keeps_failing(tmp_path):
    _frames(tmp_path, 6)
    calls = []

    def opener(req, timeout=0):
        calls.append(1)
        raise urllib.error.URLError("refused")
    out = vs.read_all(tmp_path, "m", width=None, opener=opener)
    assert out["status"] == "STOPPED_MODEL_FAILING" and len(calls) == 3


def test_timeline_puts_what_was_said_under_what_was_shown(tmp_path):
    rows = [{"t": 0.0, "clock": "00:00", "file": "a", "画面": "主播的脸", "在做什么": "开场"},
            {"t": 20.0, "clock": "00:20", "file": "b", "画面": "编辑器", "在做什么": "让 AI 写代码",
             "屏幕文字": ["fix the bug", "Error: undefined"], "AI工具": "Codex"}]
    (tmp_path / "readings.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
    asr = tmp_path / "asr.json"
    asr.write_text(json.dumps({"segments": [{"start": 1, "end": 5, "text": "大家好"}, {"start": 21, "end": 25, "text": "他开始吼 AI"}]},
                              ensure_ascii=False), encoding="utf-8")
    page = vs.timeline(tmp_path, asr, "测试")
    first, second = page.split("## 00:20")
    assert "大家好" in first and "他开始吼 AI" not in first
    assert "屏幕文字：fix the bug｜Error: undefined" in second and "AI 工具：Codex" in second and "他开始吼 AI" in second
    assert (tmp_path / "timeline.md").read_text(encoding="utf-8") == page


def test_timeline_without_readings_says_so(tmp_path):
    with pytest.raises(SystemExit) as e:
        vs.timeline(tmp_path)
    assert "readings.jsonl" in str(e.value)


def test_choose_track_wants_h264_video_only_not_above_the_height():
    formats = [{"format_id": "a", "vcodec": "none", "acodec": "mp4a", "url": "u"},
               {"format_id": "30080", "vcodec": "avc1.640033", "acodec": "none", "height": 1080, "url": "u"},
               {"format_id": "30064", "vcodec": "avc1.640033", "acodec": "none", "height": 720, "url": "u"},
               {"format_id": "100026", "vcodec": "av01.0.08M", "acodec": "none", "height": 1080, "url": "u"}]
    assert vs.choose_track(formats, 1080)["format_id"] == "30080"
    assert vs.choose_track(formats, 900)["format_id"] == "30064"
    assert vs.choose_track(formats[:1]) is None


@pytest.fixture
def fake_collector(monkeypatch):
    cv = types.ModuleType("collect_video")
    cv.BILIBILI_BROWSER_UA = "UA"
    cv.parse_source = lambda url: ("BV1xx411c7mD", "https://www.bilibili.com/video/BV1xx411c7mD/", url)
    monkeypatch.setitem(sys.modules, "collect_video", cv)


def test_fetch_saves_the_track_and_never_writes_the_signed_url(tmp_path, fake_collector):
    signed = "https://cdn.example/v.m4s?sign=SECRET"
    info = {"title": "标题", "uploader": "UP", "duration": 12.0, "http_headers": {"User-Agent": "EXTRACTOR-UA", "Cookie": "x=1", "Authorization": "Bearer T", "Proxy-Authorization": "Basic T"},
            "formats": [{"format_id": "30080", "vcodec": "avc1", "acodec": "none", "height": 1080, "url": signed}]}
    seen = {}

    def opener(req, timeout=0):
        seen.update(url=req.full_url, headers=dict(req.header_items()))
        return Resp(b"VIDEOBYTES")
    out = vs.fetch("https://www.bilibili.com/video/BV1xx411c7mD/", tmp_path, opener=opener, extract=lambda u: info)
    assert out["status"] == "DOWNLOADED" and (tmp_path / "video.mp4").read_bytes() == b"VIDEOBYTES"
    assert seen["url"] == signed and "Cookie" not in seen["headers"]
    assert not {"Authorization", "Proxy-authorization"} & set(seen["headers"])
    assert seen["headers"]["User-agent"] == "EXTRACTOR-UA"      # the UA the media URL was issued to
    assert "SECRET" not in (tmp_path / "meta.json").read_text(encoding="utf-8") and "SECRET" not in json.dumps(out)
    assert vs.fetch("https://www.bilibili.com/video/BV1xx411c7mD/", tmp_path, opener=opener, extract=lambda u: info)["status"] == "EXISTING"


def test_fetch_records_a_refusal_and_does_not_retry(tmp_path, fake_collector):
    calls = []

    def extract(u):
        calls.append(u)
        raise RuntimeError("HTTP Error 412: Precondition Failed")
    out = vs.fetch("https://www.bilibili.com/video/BV1xx411c7mD/", tmp_path, extract=extract)
    assert out == {"status": "REFUSED", "reason": "RuntimeError"} and len(calls) == 1
    assert not (tmp_path / "video.mp4").exists()
    again = vs.fetch("https://www.bilibili.com/video/BV1xx411c7mD/", tmp_path, extract=extract)
    assert again["status"] == "REFUSED_EARLIER" and again["reason"] == "RuntimeError" and len(calls) == 1


def test_a_refused_media_download_is_not_asked_for_again_in_the_same_folder(tmp_path, fake_collector):
    info = {"formats": [{"format_id": "1", "vcodec": "avc1", "acodec": "none", "height": 360, "url": "https://cdn.example/v?sign=S"}]}
    asked = []

    def opener(req, timeout=0):
        asked.append(req.full_url)
        raise urllib.error.HTTPError(req.full_url, 567, "no", {}, None)
    url = "https://www.bilibili.com/video/BV1xx411c7mD/"
    assert vs.fetch(url, tmp_path, opener=opener, extract=lambda u: info) == {"status": "REFUSED", "reason": "HTTP 567"}
    assert vs.fetch(url, tmp_path, opener=opener, extract=lambda u: info)["status"] == "REFUSED_EARLIER"
    assert len(asked) == 1 and "sign=S" not in (tmp_path / "refused.json").read_text(encoding="utf-8")


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


def test_watch_keeps_the_picked_moments_and_deletes_every_other_screenshot(tmp_path):
    clk = FakeClock()

    def grab():                                   # 10 s of one screen, a black flash, then another screen
        level = 40 if clk.t < 10 else 0 if clk.t < 12 else 200
        return f"jpg@{clk.t}".encode(), (bytes([0]) * 100 if level == 0 else pic(level))
    out = vs.watch(tmp_path, minutes=0.5, every=2.0, grab=grab, sleep=clk.sleep, now=clk.now, playing=lambda: False)
    assert out == {"status": "DONE", "looked": 15, "frames": 2, "seconds": 28}
    index = json.loads((tmp_path / "frames.json").read_text(encoding="utf-8"))
    assert [i["clock"] for i in index] == ["00:04", "00:22"]
    assert sorted(p.name for p in (tmp_path / "frames").iterdir()) == ["t00004.jpg", "t00022.jpg"]
    assert (tmp_path / "frames" / "t00004.jpg").read_bytes() == b"jpg@4.0"
    assert not (tmp_path / "shots").exists()                      # nothing else of the screen is kept


def test_watch_never_looks_while_the_game_runs(tmp_path):
    def grab():
        raise AssertionError("the screen must not be read")
    assert vs.watch(tmp_path, 1, grab=grab, playing=lambda: True) == {"status": "REFUSED_GAME_RUNNING"}
    assert not (tmp_path / "frames.json").exists()


def test_watch_stops_when_asked(tmp_path):
    clk = FakeClock()

    def grab():
        if clk.t >= 4:
            (tmp_path / "STOP").write_text("", encoding="utf-8")
        return b"jpg", pic(90)
    out = vs.watch(tmp_path, minutes=10, every=2.0, grab=grab, sleep=clk.sleep, now=clk.now, playing=lambda: False)
    assert out["looked"] == 3 and out["status"] == "DONE"


def test_game_check_fails_closed(monkeypatch):
    def boom(*a, **k):
        raise OSError("no tasklist")
    monkeypatch.setattr(vs.subprocess, "run", boom)
    assert vs.game_running() is True


def test_watch_says_so_when_the_screen_is_locked_or_asleep(tmp_path):
    clk = FakeClock()
    out = vs.watch(tmp_path, minutes=0.1, every=2.0, grab=lambda: (b"jpg", bytes([0]) * 100), sleep=clk.sleep,
                   now=clk.now, playing=lambda: False)
    assert out == {"status": "NOTHING_ON_SCREEN", "looked": 3}
    assert not (tmp_path / "frames.json").exists() and not (tmp_path / "shots").exists()


def test_pick_shots_keeps_the_stills_worth_reading_and_deletes_the_rest(tmp_path):
    video = tmp_path / "v.mp4"
    make_video(video, [("dark", 2), ("black", 1), ("light", 2)], fps=2)
    (tmp_path / "shots").mkdir()
    shots = []
    with av.open(str(video)) as c:
        for n, frame in enumerate(c.decode(video=0)):
            name = f"{n:05d}.jpg"
            (tmp_path / "shots" / name).write_bytes(vs.jpeg(frame))
            shots.append({"t": n * 2.0, "file": name})
    (tmp_path / "shots.json").write_text(json.dumps(shots), encoding="utf-8")
    out = vs.pick_shots(tmp_path)
    assert out["status"] == "DONE" and out["looked"] == 10 and out["clocks"] == ["00:04", "00:16"]
    assert sorted(p.name for p in (tmp_path / "frames").iterdir()) == ["t00004.jpg", "t00016.jpg"]
    assert not (tmp_path / "shots").exists()
    assert vs.pick_shots(tmp_path) == {"status": "EXISTING"}


def test_reading_drops_repeats_and_a_cut_off_answer_counts_as_a_miss(tmp_path):
    _frames(tmp_path, 2)
    answers = iter([
        _answer({"画面": "卡通画面", "屏幕文字": ["IT'S VIBE CODING TIME!"] + ["TOM"] * 500 + ["x" * 900]}),
        Resp(json.dumps({"message": {"content": '{"画面": "编辑器", "屏幕文字": ["def main()", "ret'}}).encode()),
    ])
    seen = []

    def opener(req, timeout=0):
        seen.append(json.loads(req.data)["options"])
        return next(answers)
    out = vs.read_all(tmp_path, "m", width=None, opener=opener)
    assert out == {"status": "DONE_WITH_GAPS", "read": 1, "failed": 1, "already": 0}
    row = json.loads((tmp_path / "readings.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert row["屏幕文字"] == ["IT'S VIBE CODING TIME!", "TOM", "x" * 400]
    assert all(o.get("num_predict") for o in seen)            # the answer length is capped


# ---------- review round 1: the findings that were real, each as a test ----------

def test_watch_throws_everything_away_when_the_game_starts_while_it_is_looking(tmp_path):
    clk = FakeClock()
    grabbed = []

    def grab():
        grabbed.append(clk.t)
        return b"jpg", pic(40 if clk.t < 6 else 200)
    out = vs.watch(tmp_path, minutes=5, every=2.0, grab=grab, sleep=clk.sleep, now=clk.now,
                   playing=lambda: clk.t >= 7)
    assert out == {"status": "STOPPED_GAME_STARTED", "looked": 4, "kept": 0, "left_behind": 0}
    assert max(grabbed) < 7                                       # checked before every screenshot: none after it started
    assert not (tmp_path / "shots").exists() and not (tmp_path / "frames.json").exists()
    assert not (tmp_path / "frames").exists() or not list((tmp_path / "frames").iterdir())


def test_watch_checks_the_game_once_more_before_keeping_anything(tmp_path):
    clk = FakeClock()
    out = vs.watch(tmp_path, minutes=0.1, every=2.0, grab=lambda: (b"jpg", pic(90)), sleep=clk.sleep, now=clk.now,
                   playing=lambda: clk.t >= 5.5)                   # started after the last screenshot
    assert out["status"] == "STOPPED_GAME_STARTED" and not (tmp_path / "frames.json").exists()


@pytest.mark.parametrize("code, stdout, expected", [
    (1, "", True),                                               # the command failed without raising
    (0, "", True),                                               # it listed nothing: we do not know
    (0, "Image Name\nexplorer.exe  1234\nPathOfExileSteam.exe  99\n", True),
    (0, "Image Name\nexplorer.exe  1234\nchrome.exe  5\n", False),
])
def test_game_check_only_says_no_when_the_process_list_was_really_read(monkeypatch, code, stdout, expected):
    monkeypatch.setattr(vs.subprocess, "run",
                        lambda *a, **k: vs.subprocess.CompletedProcess(["tasklist"], code, stdout=stdout, stderr="Access denied"))
    assert vs.game_running() is expected


def test_watch_does_not_report_success_when_a_screenshot_could_not_be_deleted(tmp_path, monkeypatch):
    clk = FakeClock()
    monkeypatch.setattr(vs.shutil, "rmtree", lambda *a, **k: None)          # the delete silently does nothing
    out = vs.watch(tmp_path, minutes=0.5, every=2.0, grab=lambda: (b"jpg", pic(40 if clk.t < 10 else 200)),
                   sleep=clk.sleep, now=clk.now, playing=lambda: False)
    assert out["status"] == "CLEANUP_FAILED" and out["left_behind"] == 13
    assert not (tmp_path / "frames.json").exists() and not list((tmp_path / "frames").iterdir())


def test_watch_refuses_a_shots_folder_it_did_not_make(tmp_path):
    (tmp_path / "shots").mkdir()
    (tmp_path / "shots" / "important.jpg").write_bytes(b"mine")

    def grab():
        raise AssertionError("the screen must not be read")
    assert vs.watch(tmp_path, 1, grab=grab, playing=lambda: False) == {"status": "REFUSED_SHOTS_FOLDER_EXISTS"}
    assert (tmp_path / "shots" / "important.jpg").read_bytes() == b"mine"


def test_pick_shots_deletes_the_rest_even_when_one_still_is_broken(tmp_path):
    video = tmp_path / "v.mp4"
    make_video(video, [("dark", 2), ("light", 2)], fps=2)
    (tmp_path / "shots").mkdir()
    shots = []
    with av.open(str(video)) as c:
        for n, frame in enumerate(c.decode(video=0)):
            name = f"{n:05d}.jpg"
            (tmp_path / "shots" / name).write_bytes(b"not a jpeg" if n == 1 else vs.jpeg(frame))
            shots.append({"t": n * 2.0, "file": name})
    (tmp_path / "shots.json").write_text(json.dumps(shots), encoding="utf-8")
    out = vs.pick_shots(tmp_path)
    assert out["status"] == "DONE" and out["unreadable"] == 1
    kept = sorted(p.name for p in (tmp_path / "frames").iterdir())
    assert kept and "t00002.jpg" not in kept                      # the broken still (t = 2 s) is never picked
    assert not (tmp_path / "shots").exists()


def test_pick_shots_does_not_report_success_when_stills_are_left_behind(tmp_path, monkeypatch):
    video = tmp_path / "v.mp4"
    make_video(video, [("dark", 2), ("light", 2)], fps=2)
    (tmp_path / "shots").mkdir()
    shots = []
    with av.open(str(video)) as c:
        for n, frame in enumerate(c.decode(video=0)):
            (tmp_path / "shots" / f"{n:05d}.jpg").write_bytes(vs.jpeg(frame))
            shots.append({"t": n * 2.0, "file": f"{n:05d}.jpg"})
    (tmp_path / "shots.json").write_text(json.dumps(shots), encoding="utf-8")
    monkeypatch.setattr(vs.shutil, "rmtree", lambda *a, **k: None)
    out = vs.pick_shots(tmp_path)
    assert out["status"] == "CLEANUP_FAILED" and out["left_behind"] == 6
    assert not (tmp_path / "frames.json").exists()


def test_commands_refuse_an_output_folder_outside_dot_local(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "plain").mkdir()
    for argv in (["watch", "--out", "plain", "--minutes", "1"], ["shots", "plain"], ["read", "plain"],
                 ["fetch", "https://www.bilibili.com/video/BV1xx411c7mD/", "--out", "plain"],
                 ["watch", "--out", ".local/../plain", "--minutes", "1"], ["shots", ".local"]):
        with pytest.raises(SystemExit) as e:
            vs.main(argv)
        assert ".local" in str(e.value)
    assert list((tmp_path / "plain").iterdir()) == []
    assert vs.inside_local(Path(".local/visual-study/x")) == (tmp_path / ".local/visual-study/x").resolve()


def test_read_and_fetch_exit_codes_say_when_it_did_not_work(tmp_path, monkeypatch, fake_collector):
    monkeypatch.chdir(tmp_path)
    out = tmp_path / ".local" / "vs"
    out.mkdir(parents=True)
    _frames(out, 3)

    def down(req, timeout=0):
        raise urllib.error.URLError("refused")
    monkeypatch.setattr(vs.urllib.request, "urlopen", down)
    monkeypatch.setattr(vs, "read_all", lambda d, m, w: REAL_READ_ALL(d, m, None, opener=down))
    assert vs.main(["read", str(out)]) == 3                                  # STOPPED_MODEL_FAILING is not exit 0
    cv = sys.modules["collect_video"]

    class Down:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def extract_info(self, u, download=False): raise RuntimeError("HTTP Error 412")
    cv.build_downloader = lambda: Down()
    assert vs.main(["fetch", "https://www.bilibili.com/video/BV1xx411c7mD/", "--out", str(out)]) == 2


@pytest.mark.parametrize("answer", [
    {"message": {"content": json.dumps({"画面": "", "屏幕文字": [], "在做什么": "", "AI工具": ""})}},
    {"message": {"content": json.dumps({"画面": "TOM TOM TOM TOM TOM TOM TOM TOM"})}},
    {"message": {"content": json.dumps({"画面": "A A A A A A A A"})}},
    {"message": {"content": json.dumps({"画面": "加载中 加载中 加载中 加载中 加载中 加载中。"})}},
    {"message": {"content": json.dumps({"画面": "点击按钮 点击确认 点击按钮 点击确认 点击按钮 点击确认"})}},
    {"done_reason": "length", "message": {"content": json.dumps({"画面": "编辑器", "屏幕文字": ["def main()"]})}},
])
def test_an_empty_looping_or_capped_answer_is_a_miss_not_a_reading(tmp_path, answer):
    _frames(tmp_path, 3)
    out = vs.read_all(tmp_path, "m", width=None, opener=lambda req, timeout=0: Resp(json.dumps(answer).encode()))
    assert out["status"] == "STOPPED_MODEL_FAILING" and out["read"] == 0
    assert not (tmp_path / "readings.jsonl").exists()            # nothing recorded, so a rerun reads them again


def test_real_screen_text_with_runs_and_repeats_is_kept():
    got = vs.tidy({"画面": "弹幕", "屏幕文字": ["哈哈哈哈哈哈哈哈", "--------------------", "GO GO GO", "no no no no no no no"],
                   "在做什么": "x" * 900})
    assert got["屏幕文字"] == ["哈哈哈哈哈哈哈哈", "--------------------", "GO GO GO"]
    assert len(got["在做什么"]) == 400


def test_a_shots_folder_that_is_still_there_is_never_counted_as_clean(tmp_path, monkeypatch):
    folder = tmp_path / "shots"
    folder.mkdir()
    monkeypatch.setattr(vs.shutil, "rmtree", lambda *a, **k: None)
    monkeypatch.setattr(vs.Path, "rglob", lambda self, pattern: iter(()))     # the folder cannot be listed
    assert vs._remove_all(folder) == 1


# ---------- review round 3 ----------

def test_watch_checks_the_game_before_the_very_first_look_too(tmp_path):
    answers = iter([False, True])                 # on the way in: not running; then it starts while we get ready

    def grab():
        raise AssertionError("the screen must not be read")
    out = vs.watch(tmp_path, 1, grab=grab, playing=lambda: next(answers), sleep=lambda s: None)
    assert out == {"status": "STOPPED_GAME_STARTED", "looked": 0, "kept": 0, "left_behind": 0}


def test_fetch_does_not_ask_again_after_the_browser_was_stopped_in_the_same_folder(tmp_path, fake_collector):
    url = "https://www.bilibili.com/video/BV1xx411c7mD/"

    def extract(u):
        raise AssertionError("the site must not be asked")
    for status, asked in (("STOPPED_SITE_REFUSED", False), ("STARTED", False), ("FAILED", False)):
        (tmp_path / "watch-result.json").write_text(json.dumps({"status": status}), encoding="utf-8")
        assert vs.fetch(url, tmp_path, extract=extract) == {"status": "REFUSED_EARLIER", "reason": f"browser run ended {status}"}
    (tmp_path / "watch-result.json").write_text("not json", encoding="utf-8")
    assert vs.fetch(url, tmp_path, extract=extract)["status"] == "REFUSED_EARLIER"


def test_a_refusal_is_recorded_even_when_the_part_file_cannot_be_deleted(tmp_path, fake_collector, monkeypatch):
    info = {"formats": [{"format_id": "1", "vcodec": "avc1", "acodec": "none", "height": 360, "url": "https://cdn.example/v"}]}

    def opener(req, timeout=0):
        raise urllib.error.HTTPError(req.full_url, 412, "no", {}, None)

    def locked(self, missing_ok=False):
        raise PermissionError("in use")
    monkeypatch.setattr(vs.Path, "unlink", locked)
    url = "https://www.bilibili.com/video/BV1xx411c7mD/"
    assert vs.fetch(url, tmp_path, opener=opener, extract=lambda u: info) == {"status": "REFUSED", "reason": "HTTP 412", "part_file_left": True}
    assert json.loads((tmp_path / "refused.json").read_text(encoding="utf-8"))["reason"] == "HTTP 412"
