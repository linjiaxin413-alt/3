"""Daily cap: the owner wants more
exposure, so the queue must be able to post more than once per UTC day, from several scheduled-task triggers.

Contract (scripts/publish/run_queue.py), on top of tests/test_x_run_queue.py (whose rules all still hold at
the default cap of 1):
  run(queue_root, state_dir, now, send, poster=None, daily_cap=1) -> dict
      daily_cap: int 1..3; anything else (0, 4, bool, str) -> ValueError before anything is read or sent.
  main(argv): new option --daily-cap N (default 1). Not an integer 1..3 -> argparse usage error (exit 2).
  1. Count the state file's records whose posted_at_utc falls on now's UTC date. count >= daily_cap ->
     status ALREADY_POSTED_TODAY, exit 0, with "posted_today": count. The same check is repeated after the
     marker reservation (overlapping runs).
  2. Each run posts at most ONE item, the earliest due candidate, as before. Several triggers a day each
     post the next due item until the cap is reached.
  3. The same post never goes out twice on one UTC day: a candidate whose sha256 equals the sha256 of a record
     already posted today is not a candidate (it is skipped, and the next candidate is used). Ids already in
     the state file are never candidates (as before, any day).
  4. Every result dict carries "posted_today": the count from rule 1 at the start of the run (0 when the
     state file does not exist yet), and "daily_cap".
"""
import hashlib
import json
from datetime import datetime, timezone

import pytest

from scripts.publish import run_queue as Q


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def item(i, text, *, day="2026-12-14", at="14:00"):
    return {"id": i, "status": "approved", "publish_on": day, "publish_at_utc": at, "file": f"{i}.txt",
            "sha256": sha(text), "chars": len(text), "hold": False, "hold_reason": None}, text


def make_week(root, week, pairs):
    folder = root / week
    folder.mkdir(parents=True)
    manifest = {"week": week, "autopost": True, "items": [p[0] for p in pairs]}
    (folder / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    for meta, text in pairs:
        (folder / meta["file"]).write_bytes(text.encode("utf-8"))


class Poster:
    def __init__(self):
        self.sent = []

    def __call__(self, text):
        self.sent.append(text)
        return f"19{len(self.sent):017d}"


def at(hh, mm=5):
    return datetime(2026, 12, 14, hh, mm, tzinfo=timezone.utc)


TEXTS = {
    "a1": "Rule one: the author never grades their own work; a second reader checks it.",
    "a2": "Every number gets a source and a date, or it is written as UNKNOWN.",
    "a3": "Bad news first, on the same page as the good news, every time.",
    "a4": "Stuck after three retries? Stop and report instead of trying a fourth.",
}


@pytest.fixture()
def dirs(tmp_path):
    q, s = tmp_path / "queue", tmp_path / "state"
    make_week(q, "W-AI1", [item("a1", TEXTS["a1"], at="14:00"), item("a2", TEXTS["a2"], at="18:00"),
                           item("a3", TEXTS["a3"], at="21:00"), item("a4", TEXTS["a4"], at="22:00")])
    return q, s


def test_default_cap_is_one(dirs):
    q, s = dirs
    p = Poster()
    assert Q.run(q, s, at(14), True, p)["status"] == "POSTED"
    r = Q.run(q, s, at(18), True, p)
    assert (r["status"], r["exit_code"], r["posted_today"], r["daily_cap"]) == ("ALREADY_POSTED_TODAY", 0, 1, 1)
    assert p.sent == [TEXTS["a1"]]


def test_cap_three_posts_one_per_trigger_in_order(dirs):
    q, s = dirs
    p = Poster()
    results = [Q.run(q, s, at(h), True, p, daily_cap=3) for h in (14, 18, 21, 22)]
    assert [r["status"] for r in results] == ["POSTED", "POSTED", "POSTED", "ALREADY_POSTED_TODAY"]
    assert [r["posted_today"] for r in results] == [0, 1, 2, 3]
    assert p.sent == [TEXTS["a1"], TEXTS["a2"], TEXTS["a3"]]


def test_a_late_run_still_posts_only_one(dirs):
    q, s = dirs
    p = Poster()
    r = Q.run(q, s, at(22, 30), True, p, daily_cap=3)
    assert (r["status"], r["id"]) == ("POSTED", "a1")
    assert len(p.sent) == 1


def test_cap_two_stops_at_two(dirs):
    q, s = dirs
    p = Poster()
    statuses = [Q.run(q, s, at(h), True, p, daily_cap=2)["status"] for h in (14, 18, 21)]
    assert statuses == ["POSTED", "POSTED", "ALREADY_POSTED_TODAY"]


def test_same_text_never_twice_on_one_day(tmp_path):
    q, s = tmp_path / "queue", tmp_path / "state"
    same = "Same words, queued twice by mistake under two ids."
    make_week(q, "W-AI1", [item("x1", same, at="14:00"), item("x2", same, at="18:00"),
                           item("x3", TEXTS["a3"], at="18:00")])
    p = Poster()
    assert Q.run(q, s, at(14), True, p, daily_cap=3)["id"] == "x1"
    r = Q.run(q, s, at(18), True, p, daily_cap=3)
    assert (r["status"], r["id"]) == ("POSTED", "x3")
    assert p.sent == [same, TEXTS["a3"]]


def test_yesterdays_posts_do_not_count(dirs):
    q, s = dirs
    (s / "queue").mkdir(parents=True)
    (s / "queue" / "state.json").write_text(json.dumps({"posted": {
        "old1": {"tweet_id": "1", "posted_at_utc": "2026-12-13T14:00:00Z", "sha256": sha("x"), "week": "W", "text": "x"},
        "old2": {"tweet_id": "2", "posted_at_utc": "2026-12-13T18:00:00Z", "sha256": sha("y"), "week": "W", "text": "y"},
    }}), encoding="utf-8")
    r = Q.run(q, s, at(14), True, Poster(), daily_cap=2)
    assert (r["status"], r["posted_today"]) == ("POSTED", 0)


def test_dry_run_reports_counts(dirs):
    q, s = dirs
    r = Q.run(q, s, at(14), False, None, daily_cap=2)
    assert (r["status"], r["posted_today"], r["daily_cap"]) == ("DRY_RUN", 0, 2)


@pytest.mark.parametrize("bad", [0, 4, -1, True, "2", 2.0])
def test_bad_cap_is_refused_before_anything(dirs, bad):
    q, s = dirs
    p = Poster()
    with pytest.raises(ValueError):
        Q.run(q, s, at(14), True, p, daily_cap=bad)
    assert p.sent == [] and not (s / "queue").exists()


@pytest.mark.parametrize("bad", ["0", "4", "x", "1.5"])
def test_main_rejects_bad_cap(dirs, bad, capsys):
    q, s = dirs
    with pytest.raises(SystemExit) as exc:
        Q.main(["--queue-root", str(q), "--state-dir", str(s), "--now", "2026-12-14T14:05:00Z", "--daily-cap", bad])
    assert exc.value.code == 2


def test_main_passes_cap(dirs, capsys):
    q, s = dirs
    code = Q.main(["--queue-root", str(q), "--state-dir", str(s), "--now", "2026-12-14T14:05:00Z", "--daily-cap", "3"])
    out = json.loads(capsys.readouterr().out.strip())
    assert (code, out["status"], out["daily_cap"]) == (0, "DRY_RUN", 3)


# --- review round 2 ------------------------------------------------------------------
# Contract additions:
#   5. After the marker reservation, the similarity check is repeated against the freshly read state
#      (overlapping runs): a near-repeat of a post that went out meanwhile -> marker removed, TOO_SIMILAR,
#      exit 1, nothing sent.
#   6. run(..., clock=None): clock() -> aware datetime, read again right after the reservation. If its UTC
#      date differs from now's -> marker removed, status DAY_CHANGED, exit 0, nothing sent. clock=None means
#      the real UTC clock when main() was not given --now; main() with --now passes clock=lambda: now.
#      Direct run() callers that pass no clock get clock = lambda: now (tests stay deterministic).
#   7. When writing the PUBLISH_FAILED marker itself fails, run raises RuntimeError("could not write the
#      failure marker") with no chained exception (__cause__ None and __suppress_context__ True), so the
#      poster's exception text (which may hold the post or a token) never reaches a traceback.
from datetime import timedelta  # noqa: E402


def test_overlapping_run_near_repeat_is_refused_after_reservation(dirs, monkeypatch):
    q, s = dirs
    near = TEXTS["a1"] + "  "
    make_week(q, "W-AI2", [item("b1", near, at="13:00")])
    p = Poster()
    real = Q._posted
    calls = {"n": 0}

    def racing(path):
        calls["n"] += 1
        posted = real(path)
        if calls["n"] == 2:   # the re-read after the reservation: another run posted a1 meanwhile
            posted = dict(posted, a1={"tweet_id": "9", "posted_at_utc": "2026-12-14T14:04:00Z",
                                      "sha256": sha(TEXTS["a1"]), "week": "W-AI1", "text": TEXTS["a1"]})
        return posted
    monkeypatch.setattr(Q, "_posted", racing)
    r = Q.run(q, s, at(14), True, p, daily_cap=3)
    assert (r["status"], r["exit_code"]) == ("TOO_SIMILAR", 1)
    assert p.sent == [] and not (s / "queue" / "PUBLISH_FAILED").exists()


def test_day_changed_after_reservation(dirs):
    q, s = dirs
    p = Poster()
    r = Q.run(q, s, at(14), True, p, daily_cap=3, clock=lambda: at(14) + timedelta(days=1))
    assert (r["status"], r["exit_code"]) == ("DAY_CHANGED", 0)
    assert p.sent == [] and not (s / "queue" / "PUBLISH_FAILED").exists()


def test_same_day_clock_posts(dirs):
    q, s = dirs
    p = Poster()
    r = Q.run(q, s, at(14), True, p, daily_cap=3, clock=lambda: at(14, 6))
    assert r["status"] == "POSTED"


def test_marker_write_failure_hides_the_poster_error(dirs, monkeypatch):
    q, s = dirs

    def bad_poster(text):
        raise RuntimeError("SECRET-TOKEN-and-the-post-text")
    real = Q._atomic_json

    def failing(path, data):
        if path.name == "PUBLISH_FAILED":
            raise OSError("disk full")
        return real(path, data)
    monkeypatch.setattr(Q, "_atomic_json", failing)
    with pytest.raises(RuntimeError) as exc:
        Q.run(q, s, at(14), True, bad_poster, daily_cap=1)
    assert str(exc.value) == "could not write the failure marker"
    assert exc.value.__cause__ is None and exc.value.__suppress_context__ is True
