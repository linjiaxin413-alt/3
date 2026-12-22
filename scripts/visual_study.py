"""VISUAL-STUDY: learn from a video by LOOKING at it, not only by reading its subtitles.

A learning card built from a transcript only knows what was
said. This tool keeps what was SHOWN: it picks the moments where the picture changes, lets a vision model read
each of those screens, and lines the readings up with the transcript on one timeline.

  python scripts/visual_study.py fetch  <bilibili BV url> --out DIR [--height 1080]
  python scripts/visual_study.py frames DIR/video.mp4 --out DIR [--max 48]
  python scripts/visual_study.py read   DIR [--model qwen2.5vl:7b] [--width 1280]
  python scripts/visual_study.py timeline DIR [--transcript asr.json]
  python scripts/visual_study.py all <bilibili BV url> --out DIR      (fetch, frames, read in one go)
  python scripts/visual_study.py watch --out DIR --minutes 13         (no download: look at the screen you are watching)
  node scripts/video_watch_browser.mjs <url> --out DIR, then: visual_study.py shots DIR   (automatic: a browser
                                                          that is not logged in plays the video once)

Rules:
  - fetch is anonymous and read-only (no cookie, one public BV video, the same extractor and headers as
    scripts/collect_video.py); a refusal from the site is recorded and never worked around or retried.
  - the video and its frames stay under .local/ on the machine that fetched them: other people's footage
    never goes into the repo. Only our own notes about it do.
  - watch is started by hand for a video the user is playing. It looks at ONE monitor, chosen when it starts,
    for a fixed number of minutes, keeps only the picked frames and deletes every other screenshot. It refuses
    to run while Path of Exile is running or when that cannot be checked, and it checks again while it looks:
    if the game starts, it stops and throws away everything it took (GGG: a tool may read the game screen once
    per key press, never on a timer).
  - every command refuses an output folder that is not under .local/.
  - the model is told to copy what it can read and to say 看不清 for the rest; its readings are labelled as
    a model's reading, not as fact.
Needs PyAV only (no FFmpeg binary, no Pillow, no numpy): frames are cut and JPEG-encoded by PyAV itself.
"""
from __future__ import annotations

import argparse
import base64
import json
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from fractions import Fraction
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
THUMB = (64, 36)                  # the tiny grey picture two moments are compared with
OLLAMA_CHAT = "http://127.0.0.1:11434/api/chat"
MODEL = "qwen2.5vl:7b"
READ_PROMPT = (
    "这是一个视频里的一帧画面。只写你确实看得到的东西；看不清的字写「看不清」，不要猜，不要补全。"
    "只输出一个 JSON 对象，四个键：\n"
    '"画面"：一句话说这是什么画面（谁的屏幕、什么软件或游戏、有没有人脸小窗）。\n'
    '"屏幕文字"：数组，最多 8 条，照抄画面上最要紧的文字（标题、对话框、代码、报错、字幕），保持原文语言。\n'
    '"在做什么"：画面里的人或程序此刻在做什么，一句话。\n'
    '"AI工具"：画面上出现的 AI 工具或模型的名字；没有就写空字符串。'
)
KEYS = ("画面", "屏幕文字", "在做什么", "AI工具")


def clock(t: float) -> str:
    return f"{int(t) // 60:02d}:{int(t) % 60:02d}"


# ---------- frames ----------

def difference(a: bytes, b: bytes) -> float:
    """How different two thumbnails are: 0 = same picture, 1 = black against white."""
    return sum(abs(x - y) for x, y in zip(a, b)) / (255 * len(a))


def blank(thumb: bytes) -> bool:
    """A flat picture (a black or white flash between shots): nothing on it to read."""
    return max(thumb) - min(thumb) < 12


def pick(samples: list[tuple[float, bytes]], max_frames: int = 48, max_gap: float = 45.0,
         threshold: float = 0.04) -> list[int]:
    """Indexes of the samples worth looking at.

    The video is cut into stretches where the picture stays roughly the same (a new stretch starts when a
    sample differs from the first one of the current stretch by `threshold`, or after `max_gap` seconds of a
    slowly changing screen). One sample is taken about two thirds into each stretch: late enough that what is
    being typed or loaded is on screen, early enough to miss the fade into the next shot. Flat pictures are
    never taken. When there are more stretches than `max_frames`, the ones held longest are kept: what stayed
    on screen is what the viewer was meant to read (desktop smoke test 12-21: raising the threshold instead
    left one black frame out of a 15 s clip)."""
    if not samples:
        return []
    starts = [0]
    for i in range(1, len(samples)):
        t0, thumb0 = samples[starts[-1]]
        t, thumb = samples[i]
        if difference(thumb, thumb0) >= threshold or t - t0 >= max_gap:
            starts.append(i)
    chosen = []                                  # (how long the stretch is, index of its sample)
    for s, e in zip(starts, starts[1:] + [len(samples)]):
        want = s + (2 * (e - s - 1)) // 3
        usable = [i for i in sorted(range(s, e), key=lambda i: abs(i - want)) if not blank(samples[i][1])]
        if usable:
            chosen.append((e - s, usable[0]))
    longest = sorted(chosen, reverse=True)[:max_frames]
    return sorted(i for _, i in longest)


def _thumb(frame) -> bytes:
    small = frame.reformat(width=THUMB[0], height=THUMB[1], format="gray")
    plane = small.planes[0]
    raw, line = bytes(plane), plane.line_size
    return b"".join(raw[r * line:r * line + THUMB[0]] for r in range(THUMB[1]))


def jpeg(frame, width: int | None = None) -> bytes:
    """One video frame as JPEG bytes, encoded by PyAV (no Pillow on the collector environment)."""
    import av
    height = frame.height
    if width and width < frame.width:
        height = max(2, round(frame.height * width / frame.width / 2) * 2)
    else:
        width = frame.width
    pic = frame.reformat(width=width, height=height, format="yuvj420p")
    pic.pts = 0
    ctx = av.CodecContext.create("mjpeg", "w")
    ctx.width, ctx.height, ctx.pix_fmt, ctx.time_base = width, height, "yuvj420p", Fraction(1, 25)
    ctx.options = {"qmin": "2", "qmax": "3"}          # near-lossless: small text has to survive
    return b"".join(bytes(p) for p in ctx.encode(pic) + ctx.encode(None))


def cut_frames(video: Path, out: Path, every: float = 1.0, max_frames: int = 48) -> list[dict]:
    """Two passes: look at one thumbnail per `every` seconds, pick, then seek back and save the picked frames."""
    import av
    frames_dir = out / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    samples: list[tuple[float, bytes]] = []
    with av.open(str(video)) as c:
        nxt = 0.0
        for frame in c.decode(video=0):
            if frame.time is None or frame.time < nxt:
                continue
            samples.append((frame.time, _thumb(frame)))
            nxt = frame.time + every
    chosen = [samples[i][0] for i in pick(samples, max_frames)]
    index = []
    with av.open(str(video)) as c:
        stream = c.streams.video[0]
        for t in chosen:
            c.seek(int(t / stream.time_base), stream=stream, backward=True)
            for frame in c.decode(stream):
                if frame.time is not None and frame.time >= t - 1e-3:
                    name = f"t{int(round(t)):05d}.jpg"
                    (frames_dir / name).write_bytes(jpeg(frame))
                    index.append({"t": round(t, 2), "clock": clock(t), "file": name})
                    break
    (out / "frames.json").write_text(json.dumps(index, ensure_ascii=False, indent=1), encoding="utf-8")
    return index


# ---------- watch ----------

def game_running() -> bool:
    """True when Path of Exile is running, or when that cannot be checked (then we do not look either)."""
    try:
        got = subprocess.run(["tasklist"], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return True
    out = (got.stdout or "").lower()
    if got.returncode != 0 or ".exe" not in out:       # the command failed or listed nothing: we do not know
        return True
    return "pathofexile" in out


def inside_local(path: Path) -> Path:
    """The folder footage is written to, which has to be under a .local/ folder of the repo or of the
    current directory (both are git-ignored): screenshots and video frames never land in a tracked or
    synced place."""
    full = path.resolve()
    for base in (ROOT, Path.cwd()):
        local = (base / ".local").resolve()
        if full != local and local in full.parents:
            return full
    raise SystemExit(f"输出目录必须在 .local/ 下面：{path}")


def _remove_all(folder: Path) -> int:
    """Delete a folder of screenshots and say how many files are still there afterwards (0 = all gone)."""
    shutil.rmtree(folder, ignore_errors=True)
    if not folder.exists():
        return 0
    return max(1, sum(1 for f in folder.rglob("*") if f.is_file()))      # still there: never "all gone"


def screen_grabber():
    """A function that returns (JPEG bytes, thumbnail bytes) of one monitor: the one showing the focused
    window right now. The monitor is fixed here, once, so a later alt-tab to another screen is not followed."""
    import io
    from PIL import ImageGrab                     # system Python on the desktop has Pillow (poe2_buddy uses it)
    import poe2_buddy
    bbox = poe2_buddy.foreground_monitor_bbox()

    def grab():
        img = ImageGrab.grab(bbox=bbox, all_screens=True) if bbox else ImageGrab.grab()
        buf = io.BytesIO()
        img.convert("RGB").save(buf, "JPEG", quality=90)
        return buf.getvalue(), img.convert("L").resize(THUMB).tobytes()
    return grab


def watch(out: Path, minutes: float, every: float = 2.0, max_frames: int = 48, grab=None, sleep=time.sleep,
          now=time.monotonic, playing=game_running) -> dict:
    """Look at the screen for `minutes`, one screenshot every `every` seconds, then keep the picked moments.
    Stops early when a file named STOP appears in `out`. Every screenshot that is not picked is deleted.
    The game check is repeated before EVERY screenshot and once more before anything is kept: when the game
    is seen (or the check stops working) while we are looking, everything taken in this run is thrown away.
    What this cannot see: a game that starts and exits again inside one `every` interval."""
    if playing():
        return {"status": "REFUSED_GAME_RUNNING"}
    out.mkdir(parents=True, exist_ok=True)
    if (out / "frames.json").exists():
        return {"status": "EXISTING"}
    shots = out / "shots"
    if shots.exists():                 # not ours: this run deletes its shots folder when it ends
        return {"status": "REFUSED_SHOTS_FOLDER_EXISTS"}
    grab = grab or screen_grabber()
    shots.mkdir()
    samples: list[tuple[float, bytes]] = []
    index, kept = [], []
    start = now()
    game = False
    try:
        while (t := now() - start) < minutes * 60 and not (out / "STOP").exists():
            if playing():                  # before every look, the first one included
                game = True
                break
            image, thumb = grab()
            (shots / f"{len(samples):05d}.jpg").write_bytes(image)
            samples.append((t, thumb))
            sleep(every)
        if not game and playing():     # it may have started after the last check: those shots go too
            game = True
        if not game:
            (out / "frames").mkdir(exist_ok=True)
            for i in pick(samples, max_frames):
                t = samples[i][0]
                name = f"t{int(round(t)):05d}.jpg"
                shutil.move(str(shots / f"{i:05d}.jpg"), str(out / "frames" / name))
                kept.append(out / "frames" / name)
                index.append({"t": round(t, 2), "clock": clock(t), "file": name})
    finally:
        left = _remove_all(shots)
    if game:
        return {"status": "STOPPED_GAME_STARTED", "looked": len(samples), "kept": 0, "left_behind": left}
    if left:                           # a screenshot we promised to delete is still on disk: not a success
        for f in kept:
            f.unlink(missing_ok=True)
        return {"status": "CLEANUP_FAILED", "looked": len(samples), "left_behind": left, "folder": str(shots)}
    if not index:        # locked screen, sleeping monitor, or a process that cannot see the desktop: say so, keep nothing
        return {"status": "NOTHING_ON_SCREEN", "looked": len(samples)}
    (out / "frames.json").write_text(json.dumps(index, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"status": "DONE", "looked": len(samples), "frames": len(index), "seconds": round(samples[-1][0])}


def jpeg_thumb(jpg: bytes) -> bytes:
    import av, io
    with av.open(io.BytesIO(jpg)) as c:
        return _thumb(next(c.decode(video=0)))


def pick_shots(out: Path, max_frames: int = 48) -> dict:
    """After scripts/video_watch_browser.mjs: keep the stills worth reading, delete every other one.
    A still that cannot be decoded counts as a blank picture (never picked, deleted with the rest)."""
    if (out / "frames.json").exists():
        return {"status": "EXISTING"}
    shots = json.loads((out / "shots.json").read_text(encoding="utf-8"))
    flat = bytes(THUMB[0] * THUMB[1])
    samples, unreadable = [], 0
    for s in shots:
        try:
            thumb = jpeg_thumb((out / "shots" / s["file"]).read_bytes())
        except Exception:              # PyAV raises its own error types for a broken file; a missing one is OSError
            thumb, unreadable = flat, unreadable + 1
        samples.append((float(s["t"]), thumb))
    index = []
    try:
        (out / "frames").mkdir(exist_ok=True)
        for i in pick(samples, max_frames):
            t = samples[i][0]
            name = f"t{int(round(t)):05d}.jpg"
            shutil.move(str(out / "shots" / shots[i]["file"]), str(out / "frames" / name))
            index.append({"t": round(t, 2), "clock": clock(t), "file": name})
    finally:
        left = _remove_all(out / "shots")
    extra = {"unreadable": unreadable} if unreadable else {}
    if left:
        return {"status": "CLEANUP_FAILED", "looked": len(samples), "left_behind": left, **extra}
    if not index:
        return {"status": "NOTHING_ON_SCREEN", "looked": len(samples), **extra}
    (out / "frames.json").write_text(json.dumps(index, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"status": "DONE", "looked": len(samples), "frames": len(index), "clocks": [i["clock"] for i in index], **extra}


# ---------- read ----------

def _json_from(text: str) -> dict:
    m = re.search(r"\{.*\}", text, re.S)
    try:
        got = json.loads(m.group(0)) if m else {}
    except json.JSONDecodeError:              # cut off mid-answer: nothing usable, the caller counts it as a miss
        return {}
    return got if isinstance(got, dict) else {}


def read_frame(image: bytes, model: str = MODEL, opener=urllib.request.urlopen) -> dict:
    """What the local vision model reads on one frame. Only the four known keys are kept."""
    # num_predict: a frame is a few hundred tokens of reading; without a cap the model can get stuck repeating
    # one word until the answer is cut mid-JSON (first real run 12-21: two frames lost, one filled with "TOM")
    payload = {"model": model, "stream": False, "format": "json", "options": {"temperature": 0, "num_predict": 900},
               "messages": [{"role": "user", "content": READ_PROMPT,
                             "images": [base64.b64encode(image).decode()]}]}
    req = urllib.request.Request(OLLAMA_CHAT, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    with opener(req, timeout=300) as r:
        answer = json.loads(r.read().decode("utf-8", "replace"))
    if answer.get("done_reason") == "length":        # the answer hit the cap: whatever parsed is a cut-off reading
        return {}
    got = _json_from(answer.get("message", {}).get("content", ""))
    return tidy({k: got[k] for k in KEYS if k in got})


def stuck(text: str) -> bool:
    """The model looping instead of reading: six or more words of which at most a third are different
    ("TOM TOM TOM TOM TOM TOM", "A A A A A A", "点击按钮 点击确认 点击按钮 点击确认 点击按钮 点击确认").
    Runs without spaces (a ruler of dashes, 哈哈哈哈哈哈 in a bullet comment) and short chants ("GO GO GO") are
    real screen text and are kept."""
    words = [w for w in (re.sub(r"^\W+|\W+$", "", x) for x in text.split()) if w]
    return len(words) >= 6 and len(set(words)) * 3 <= len(words)


def tidy(reading: dict) -> dict:
    """A reading cut down to what can be trusted to be a reading: screen text as a short list of different
    lines (no repeats, at most 12 lines of at most 400 characters), the other fields at most 400 characters,
    looping text dropped. A reading with nothing left in it comes back empty, which the caller counts as a miss."""
    lines = reading.get("屏幕文字")
    if isinstance(lines, str):
        lines = [lines]
    if isinstance(lines, list):
        seen, kept = set(), []
        for line in (str(x).strip() for x in lines):
            if line and line not in seen and not stuck(line):
                seen.add(line)
                kept.append(line[:400])
        reading["屏幕文字"] = kept[:12]
    elif "屏幕文字" in reading:
        reading["屏幕文字"] = []
    for k in ("画面", "在做什么", "AI工具"):
        if k in reading:
            v = reading[k] if isinstance(reading[k], str) else ""
            reading[k] = "" if stuck(v) else v.strip()[:400]
    return reading if any(reading.get(k) for k in ("画面", "屏幕文字", "在做什么")) else {}


def rescale(jpg: bytes, width: int) -> bytes:
    import av, io
    with av.open(io.BytesIO(jpg)) as c:
        frame = next(c.decode(video=0))
    return jpeg(frame, width) if width < frame.width else jpg


def read_all(out: Path, model: str = MODEL, width: int | None = 1280, opener=urllib.request.urlopen,
             shrink=rescale) -> dict:
    """Read every frame not read yet (safe to run again after a stop). Three failures in a row stop the run:
    the model is down, and hammering it will not help."""
    index = json.loads((out / "frames.json").read_text(encoding="utf-8"))
    log = out / "readings.jsonl"
    done = {json.loads(line)["file"] for line in log.read_text(encoding="utf-8").splitlines()} if log.exists() else set()
    read = failed = streak = 0
    for item in index:
        if item["file"] in done:
            continue
        image = (out / "frames" / item["file"]).read_bytes()
        try:
            got = read_frame(shrink(image, width) if width else image, model, opener)
            if not got:
                raise ValueError("no JSON in the answer")
        except (OSError, ValueError, urllib.error.URLError) as e:
            failed, streak = failed + 1, streak + 1
            reason = f"HTTP {e.code}" if isinstance(e, urllib.error.HTTPError) else type(e).__name__
            print(f"{item['clock']} 没读成：{reason}", file=sys.stderr)
            if streak >= 3:
                return {"status": "STOPPED_MODEL_FAILING", "read": read, "failed": failed, "left": len(index) - len(done) - read - failed}
            continue
        streak = 0
        read += 1
        with log.open("a", encoding="utf-8") as f:
            f.write(json.dumps({**item, "model": model, **got}, ensure_ascii=False) + "\n")
    return {"status": "DONE" if not failed else "DONE_WITH_GAPS", "read": read, "failed": failed, "already": len(done)}


# ---------- timeline ----------

def load_segments(path: Path | None) -> list[dict]:
    if not path:
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    segs = data.get("segments", data) if isinstance(data, dict) else data
    return [{"start": float(s["start"]), "text": str(s.get("text", "")).strip()} for s in segs if s.get("text")]


def timeline(out: Path, transcript: Path | None = None, title: str = "") -> str:
    """One page: for each picked moment, what was on screen (the model's reading) and what was said until the
    next picked moment (the transcript)."""
    log = out / "readings.jsonl"
    if not log.exists():
        raise SystemExit("还没有读屏结果（readings.jsonl 不存在）：先跑 read，或者看 read 为什么没读成")
    rows = sorted((json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()), key=lambda r: r["t"])
    segs = load_segments(transcript)
    parts = [f"# 看画面时间线：{title or out.name}\n",
             "画面一栏是视觉模型读出来的，可能读错；说的话一栏是语音转写，可能有错字。\n"]
    for i, r in enumerate(rows):
        until = rows[i + 1]["t"] if i + 1 < len(rows) else float("inf")
        said = "".join(s["text"] for s in segs if r["t"] <= s["start"] < until) if i else \
            "".join(s["text"] for s in segs if s["start"] < until)
        text = r.get("屏幕文字") or []
        parts.append(f"## {r['clock']}\n- 画面：{r.get('画面', '')}\n- 在做什么：{r.get('在做什么', '')}")
        if r.get("AI工具"):
            parts.append(f"- AI 工具：{r['AI工具']}")
        if text:
            parts.append("- 屏幕文字：" + "｜".join(str(x) for x in text))
        if said:
            parts.append(f"- 这段说的话：{said}")
        parts.append("")
    page = "\n".join(parts)
    (out / "timeline.md").write_text(page, encoding="utf-8")
    return page


# ---------- fetch ----------

def choose_track(formats: list[dict], height: int = 1080) -> dict | None:
    """The H.264 video-only track closest to (not above) the wanted height: PyAV decodes it everywhere."""
    video = [f for f in formats if f.get("acodec") in (None, "none") and str(f.get("vcodec", "")).startswith("avc1")
             and isinstance(f.get("height"), int) and f["height"] <= height and isinstance(f.get("url"), str)]
    return max(video, key=lambda f: f["height"]) if video else None


def fetch(url: str, out: Path, height: int = 1080, opener=urllib.request.urlopen, extract=None) -> dict:
    """Download one public Bilibili video track, anonymously. Nothing with a signed media URL is written."""
    import collect_video as cv
    out.mkdir(parents=True, exist_ok=True)
    video_id, canonical, request_url = cv.parse_source(url)
    target = out / "video.mp4"
    if target.exists():
        return {"status": "EXISTING", "video": str(target)}
    said_no = out / "refused.json"               # the site said no in this folder before: not asked a second time
    if said_no.exists():
        return {"status": "REFUSED_EARLIER", **json.loads(said_no.read_text(encoding="utf-8"))}
    browser = out / "watch-result.json"          # ...including to the browser of video_watch_browser.mjs
    if browser.exists():
        try:
            earlier = str(json.loads(browser.read_text(encoding="utf-8")).get("status"))
        except (ValueError, AttributeError):
            earlier = "UNKNOWN"
        if earlier != "DONE":
            return {"status": "REFUSED_EARLIER", "reason": f"browser run ended {earlier}"}

    def refused(reason: str) -> dict:
        said_no.write_text(json.dumps({"reason": reason, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}),
                           encoding="utf-8")
        return {"status": "REFUSED", "reason": reason}
    if extract is None:
        def extract(u):
            with cv.build_downloader() as d:
                return d.extract_info(u, download=False)
    try:
        info = extract(request_url)
    except Exception as e:                       # the site said no (412, login wall...): record, do not retry
        return refused(type(e).__name__)
    track = choose_track(info.get("formats", []), height)
    if track is None:
        return {"status": "NO_H264_TRACK"}
    # the same headers collect_video.py sends for audio: the extractor's own (the media URL was issued to that
    # User-Agent), minus anything that could carry a login, plus the canonical page as Referer
    headers = {k: v for k, v in (info.get("http_headers") or {}).items()
               if str(k).lower() not in {"cookie", "authorization", "proxy-authorization", "range", "referer", "origin"}}
    headers.update({"User-Agent": headers.get("User-Agent") or cv.BILIBILI_BROWSER_UA, "Referer": canonical,
                    "Origin": "https://www.bilibili.com", "Accept": "*/*", "Accept-Encoding": "identity"})
    stage = out / "video.mp4.part"
    try:
        with opener(urllib.request.Request(track["url"], headers=headers), timeout=60) as r, stage.open("wb") as f:
            while chunk := r.read(1024 * 1024):
                f.write(chunk)
    except (urllib.error.URLError, OSError) as e:
        code = getattr(e, "code", None)
        got = refused(f"HTTP {code}" if code else type(e).__name__)      # recorded first, whatever happens next
        try:
            stage.unlink(missing_ok=True)
        except OSError:
            got["part_file_left"] = True
        return got
    stage.replace(target)
    meta = {"id": video_id, "url": canonical, "title": info.get("title"), "uploader": info.get("uploader"),
            "duration": info.get("duration"), "height": track["height"], "format_id": track.get("format_id"),
            "bytes": target.stat().st_size}
    (out / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"status": "DOWNLOADED", **meta}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="看画面学习：抽关键画面 → 视觉模型读屏 → 和转写排成时间线")
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch"); f.add_argument("url"); f.add_argument("--out", type=Path, required=True)
    f.add_argument("--height", type=int, default=1080)
    c = sub.add_parser("frames"); c.add_argument("video", type=Path); c.add_argument("--out", type=Path, required=True)
    c.add_argument("--max", type=int, default=48); c.add_argument("--every", type=float, default=1.0)
    r = sub.add_parser("read"); r.add_argument("dir", type=Path); r.add_argument("--model", default=MODEL)
    r.add_argument("--width", type=int, default=1280, help="发给模型前缩到这个宽度；0 = 原图")
    t = sub.add_parser("timeline"); t.add_argument("dir", type=Path); t.add_argument("--transcript", type=Path)
    t.add_argument("--title", default="")
    a = sub.add_parser("all", help="fetch → frames → read，一步一行状态；哪一步不成就停在那一步")
    a.add_argument("url"); a.add_argument("--out", type=Path, required=True); a.add_argument("--max", type=int, default=48)
    a.add_argument("--height", type=int, default=1080); a.add_argument("--model", default=MODEL)
    a.add_argument("--width", type=int, default=1280)
    sh = sub.add_parser("shots", help="video_watch_browser.mjs 之后：挑出值得读的画面，其余删掉")
    sh.add_argument("dir", type=Path); sh.add_argument("--max", type=int, default=48)
    w = sub.add_parser("watch", help="不下载：看你正在播放视频的那块屏幕，然后读屏、出时间线")
    w.add_argument("--out", type=Path, required=True); w.add_argument("--minutes", type=float, required=True)
    w.add_argument("--every", type=float, default=2.0); w.add_argument("--max", type=int, default=48)
    w.add_argument("--model", default=MODEL); w.add_argument("--width", type=int, default=1280)
    w.add_argument("--title", default="")
    x = ap.parse_args(argv)
    sys.path.insert(0, str(ROOT / "scripts")); sys.path.insert(0, str(ROOT))
    for name in ("out", "dir"):                      # every folder footage is written to or read from
        if getattr(x, name, None) is not None:
            setattr(x, name, inside_local(getattr(x, name)))
    if x.cmd == "shots":
        got = pick_shots(x.dir, x.max)
        print(json.dumps(got, ensure_ascii=False))
        return 0 if got["status"] in ("DONE", "EXISTING") else 2
    if x.cmd == "watch":
        got = watch(x.out, x.minutes, x.every, x.max)
        print(json.dumps({"step": "watch", **got}, ensure_ascii=False), flush=True)
        if got["status"] not in ("DONE", "EXISTING"):
            return 2
        got = read_all(x.out, x.model, x.width or None)
        print(json.dumps({"step": "read", **got}, ensure_ascii=False), flush=True)
        if (x.out / "readings.jsonl").exists():
            timeline(x.out, None, x.title)
            print(x.out / "timeline.md", flush=True)
        return 0 if got["status"] == "DONE" else 3
    if x.cmd == "all":
        got = fetch(x.url, x.out, x.height)
        print(json.dumps({"step": "fetch", **got}, ensure_ascii=False), flush=True)
        if got["status"] not in ("DOWNLOADED", "EXISTING"):
            return 2
        index = cut_frames(x.out / "video.mp4", x.out, max_frames=x.max)
        print(json.dumps({"step": "frames", "frames": len(index), "clocks": [i["clock"] for i in index]}, ensure_ascii=False), flush=True)
        got = read_all(x.out, x.model, x.width or None)
        print(json.dumps({"step": "read", **got}, ensure_ascii=False), flush=True)
        return 0 if got["status"] == "DONE" else 3
    if x.cmd == "fetch":
        got = fetch(x.url, x.out, x.height)
        print(json.dumps(got, ensure_ascii=False))
        return 0 if got["status"] in ("DOWNLOADED", "EXISTING") else 2
    elif x.cmd == "frames":
        index = cut_frames(x.video, x.out, x.every, x.max)
        print(json.dumps({"status": "DONE", "frames": len(index), "clocks": [i["clock"] for i in index]}, ensure_ascii=False))
    elif x.cmd == "read":
        got = read_all(x.dir, x.model, x.width or None)
        print(json.dumps(got, ensure_ascii=False))
        return 0 if got["status"] == "DONE" else 3
    else:
        timeline(x.dir, x.transcript, x.title)
        print(x.dir / "timeline.md")
    return 0


if __name__ == "__main__":
    sys.exit(main())
