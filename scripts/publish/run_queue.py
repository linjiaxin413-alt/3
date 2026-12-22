"""Run the opt-in X publishing queue; the CLI defaults to a read-only dry run."""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import re
import tempfile
import unicodedata
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

# X policy: refuse a post that nearly repeats one from the previous SIMILARITY_DAYS days.
SIMILARITY_THRESHOLD = 0.85
SIMILARITY_DAYS = 14
# Posts per UTC day, set per run with --daily-cap. Each run still posts at most one item.
DAILY_CAP_DEFAULT = 1
DAILY_CAP_MAX = 3
_URL = re.compile(r"https?://\S+")
# An item may carry reply_file +
# reply_sha256. Its reply goes out right after the post, as the first reply; it does not count toward the
# daily cap. A failed reply is retried by later runs (never the post), REPLY_TRIES times in all.
REPLY_TRIES = 3
REPLY_MAX_CHARS = 280
# Every create call that went out gets one spend row, an estimate from the
# official pricing page (docs.x.com/x-api/getting-started/pricing): $0.015 a post, $0.200
# with a URL, rounded up to whole cents as the ledger requires. Rows go to a local file next to the
# state, in spend-ledger.tsv's columns; folding them into the repo ledger is a separate, reviewed step
# (the production checkout must stay clean for git pull).
PRICE_POST, PRICE_WITH_URL = "0.02", "0.20"
LEDGER_NAME = "spend-ledger-pending.tsv"


def _result(status, exit_code=0, item_id=None, **extra):
    return {"status": status, "exit_code": exit_code, "id": item_id, **extra}


def _utc(value):
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("A timezone-aware datetime is required")
    return value.astimezone(timezone.utc)


def _stamp(value):
    return _utc(value).isoformat().replace("+00:00", "Z")


def _atomic_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent,
            prefix=path.name + ".", suffix=".tmp", delete=False,
        ) as stream:
            temporary = Path(stream.name)
            json.dump(data, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _posted(path):
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    posted = data["posted"]
    if not isinstance(posted, dict):
        raise ValueError("Invalid posted state")
    for item_id, record in posted.items():
        if not isinstance(item_id, str) or not isinstance(record, dict):
            raise ValueError("Invalid posted record")
        _utc(datetime.fromisoformat(record["posted_at_utc"].replace("Z", "+00:00")))
    return posted


def _posted_today(posted, today):
    """The records posted on this UTC date."""
    return [
        rec for rec in posted.values()
        if _utc(datetime.fromisoformat(rec["posted_at_utc"].replace("Z", "+00:00"))).date() == today
    ]


def _digests(records):
    return {rec.get("sha256") for rec in records}


def _candidates(queue_root, now, posted):
    candidates = []
    seen = set()
    for manifest_path in sorted(queue_root.glob("*/manifest.json")):
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict):
            raise ValueError("Invalid manifest")
        if manifest.get("autopost") is not True:
            continue
        week = manifest["week"]
        if not isinstance(week, str) or not week:
            raise ValueError("Invalid week")
        items = manifest["items"]
        if not isinstance(items, list):
            raise ValueError("Invalid items")
        folder = manifest_path.parent.resolve()
        for entry in items:
            if not isinstance(entry, dict):
                raise ValueError("Invalid item")
            item_id = entry["id"]
            if not isinstance(item_id, str) or not item_id or item_id in seen:
                raise ValueError("Invalid or duplicate id")
            seen.add(item_id)
            if not isinstance(entry["status"], str) or type(entry["hold"]) is not bool:
                raise ValueError("Invalid approval fields")
            day = date.fromisoformat(entry["publish_on"])
            at = time.fromisoformat(entry["publish_at_utc"])
            if at.tzinfo is not None:
                raise ValueError("Publish time must be UTC without an offset")
            digest = entry["sha256"]
            if (not isinstance(digest, str) or len(digest) != 64
                    or any(char not in "0123456789abcdef" for char in digest)):
                raise ValueError("Invalid sha256")
            filename = entry["file"]
            if not isinstance(filename, str) or not filename or Path(filename).is_absolute():
                raise ValueError("Invalid file")
            path = (folder / filename).resolve()
            if not path.is_relative_to(folder) or not path.is_file():
                raise ValueError("File must exist inside its week directory")
            reply = _reply_of(entry, folder)
            if (entry["status"] == "approved" and entry["hold"] is False
                    and day == now.date() and at <= now.time() and item_id not in posted):
                candidates.append((at, item_id, week, path, digest, reply))
    return sorted(candidates, key=lambda candidate: candidate[:2])


def _reply_of(entry, folder):
    """(path, sha256, file name) of the item's reply, or None. Both fields or neither."""
    if ("reply_file" in entry) != ("reply_sha256" in entry):
        raise ValueError("reply_file and reply_sha256 go together")
    if "reply_file" not in entry:
        return None
    digest, filename = entry["reply_sha256"], entry["reply_file"]
    if (not isinstance(digest, str) or len(digest) != 64
            or any(char not in "0123456789abcdef" for char in digest)):
        raise ValueError("Invalid reply_sha256")
    if not isinstance(filename, str) or not filename or Path(filename).is_absolute():
        raise ValueError("Invalid reply_file")
    path = (folder / filename).resolve()
    if not path.is_relative_to(folder) or not path.is_file() or filename == entry["file"]:
        raise ValueError("reply_file must be another file inside its week directory")
    return path, digest, filename


def _reply_text(reply):
    """The checked reply text, or None if its bytes, hash or length are not right."""
    path, digest, _ = reply
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if not text.strip() or len(text) > REPLY_MAX_CHARS:
        return None
    return text


def _pending_reply(posted):
    """(item id, record) of a reply still owed, oldest post first, or None."""
    owed = []
    for item_id, record in posted.items():
        reply = record.get("reply")
        if reply is None:
            continue
        if (not isinstance(reply, dict) or reply.get("status") not in ("pending", "posted", "failed")
                or type(reply.get("attempts")) is not int or not isinstance(reply.get("text"), str)):
            raise ValueError("Invalid reply record")
        if reply["status"] == "pending":
            owed.append((record["posted_at_utc"], item_id))
    return min(owed)[1] if owed else None


def _normalize(text, keep_urls=False):
    text = unicodedata.normalize("NFKC", text).lower()
    if not keep_urls:
        text = _URL.sub(" ", text)
    return " ".join(text.split())


_SKIPPABLE = (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError)


def _references(queue_root, today, posted, due_id):
    """Texts the due item must not repeat: recent queue items from every manifest, plus recent posts.

    Manual weeks (no autopost flag) count too: those posts went out by hand. History that cannot be
    read is skipped and counted, never a reason to stop today's post. Returns (references, skipped).
    """
    start = today - timedelta(days=SIMILARITY_DAYS)
    references, skipped = [], 0
    need_draft = set()  # recent posts recorded before the state file kept the text
    for item_id, record in posted.items():
        if item_id == due_id:
            continue
        when = _utc(datetime.fromisoformat(record["posted_at_utc"].replace("Z", "+00:00"))).date()
        if not start <= when <= today:
            continue
        if isinstance(record.get("text"), str):
            # What actually went out; the draft may have been edited or archived since.
            references.append((item_id, record["text"]))
        else:
            need_draft.add(item_id)
    stored = {item_id for item_id, _ in references}
    for manifest_path in sorted(queue_root.glob("*/manifest.json")):
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            items = manifest["items"]
            if not isinstance(items, list):
                raise ValueError("Invalid items")
        except _SKIPPABLE:
            skipped += 1
            continue
        folder = manifest_path.parent.resolve()
        for entry in items:
            try:
                item_id = entry["id"]
                if not isinstance(item_id, str) or not item_id:
                    raise ValueError("Invalid id")   # skipped and counted below; a falsy id would read as "no match"
                if item_id == due_id or item_id in stored:
                    continue
                queued = (entry["status"] == "approved" and entry["hold"] is False
                          and start <= date.fromisoformat(entry["publish_on"]) < today)
                if not queued and item_id not in need_draft:
                    continue
                filename = entry["file"]
                if not isinstance(filename, str) or not filename or Path(filename).is_absolute():
                    raise ValueError("Invalid file")
                path = (folder / filename).resolve()
                if not path.is_relative_to(folder):
                    raise ValueError("File must be inside its week directory")
                references.append((item_id, path.read_bytes().decode("utf-8")))
                need_draft.discard(item_id)
            except _SKIPPABLE:
                skipped += 1
    return references, skipped + len(need_draft)


def _similar_to(text, references):
    wanted, wanted_with_urls = _normalize(text), _normalize(text, keep_urls=True)
    for item_id, other_text in references:
        mine, other = wanted, _normalize(other_text)
        if not mine or not other:
            # Link-only posts: without their URLs both are empty and would always match.
            mine, other = wanted_with_urls, _normalize(other_text, keep_urls=True)
        # autojunk off: at 200+ characters difflib would drop common letters as "junk" and
        # score near-identical posts as unrelated (review round 2 measured 0.0 vs 0.996).
        if difflib.SequenceMatcher(None, mine, other, autojunk=False).ratio() >= SIMILARITY_THRESHOLD:
            return item_id
    return None


def run(queue_root: Path, state_dir: Path, now: datetime, send: bool, poster=None,
        daily_cap: int = DAILY_CAP_DEFAULT, clock=None) -> dict:
    """Post at most one due item. daily_cap (1..3) is how many posts one UTC day may hold in all.
    clock() gives the time again right after the reservation: a run that started before UTC midnight
    and got that far after it must not post against the old day's count. Without a clock it is `now`."""
    if type(daily_cap) is not int or not 1 <= daily_cap <= DAILY_CAP_MAX:
        raise ValueError(f"daily_cap must be an integer from 1 to {DAILY_CAP_MAX}")
    now = _utc(now)
    if clock is None:
        clock = lambda: now  # noqa: E731
    counters = {"references_skipped": 0, "posted_today": 0, "daily_cap": daily_cap}
    result = _run(Path(queue_root), Path(state_dir), now, send, poster, counters, clock)
    return {**result, **counters}


_BAD_STATE = (OSError, ValueError, KeyError, TypeError, AttributeError)


def _run(queue_root, state_dir, now, send, poster, counters, clock):
    state_path = state_dir / "queue" / "state.json"
    marker = state_path.parent / "PUBLISH_FAILED"
    daily_cap = counters["daily_cap"]
    if send and marker.exists():
        try:    # the count is only reported here; the marker blocks whatever the state says
            counters["posted_today"] = len(_posted_today(_posted(state_path), now.date()))
        except _BAD_STATE:
            pass
        return _result("BLOCKED_BY_MARKER", 1)
    try:
        posted = _posted(state_path)
        today = _posted_today(posted, now.date())
    except _BAD_STATE:
        return _result("BAD_STATE", 2)
    counters["posted_today"] = len(today)
    try:
        owed = _pending_reply(posted)
    except _BAD_STATE:
        return _result("BAD_STATE", 2)
    failed = [i for i, r in posted.items() if isinstance(r.get("reply"), dict) and r["reply"]["status"] == "failed"]
    if owed is not None or failed:
        # Half-done pairs show in every run's output, so the daily report sees them.
        counters["reply_pending"] = owed
        counters["replies_failed"] = sorted(failed)
    if owed is not None:
        if not send:
            return _result("DRY_RUN_REPLY_OWED", 0, owed)
        return _retry_reply(state_path, marker, now, poster, state_dir, owed)
    if len(today) >= daily_cap:
        return _result("ALREADY_POSTED_TODAY")
    try:
        # The same post never goes out twice on one day, even queued again under another id.
        sent_today = _digests(today)
        candidates = [c for c in _candidates(queue_root, now, posted) if c[4] not in sent_today]
        if not candidates:
            return _result("NOTHING_DUE")
        _, item_id, week, path, digest, reply = candidates[0]
        raw = path.read_bytes()
        reply_text = _reply_text(reply) if reply is not None else None
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
        return _result("BAD_MANIFEST", 2)

    def failure(stage, kind):
        return {"time_utc": _stamp(now), "id": item_id, "stage": stage, "kind": kind}

    matches = hashlib.sha256(raw).hexdigest() == digest
    if matches:
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return _result("BAD_MANIFEST", 2, item_id)
        references, counters["references_skipped"] = _references(queue_root, now.date(), posted, item_id)
        similar = _similar_to(text, references)
        if similar is not None:
            # Certain outcome, nothing was sent: no marker, state untouched.
            return _result("TOO_SIMILAR", 1, item_id, similar_to=similar)
    if reply is not None:
        # A bad reply stops the pair: the post does not go out without it. Nothing sent, no marker.
        if reply_text is None:
            return _result("BAD_REPLY", 2, item_id)
        if matches:
            similar = _similar_to(reply_text, references)
            if similar is not None:
                return _result("TOO_SIMILAR", 1, item_id, similar_to=similar, part="reply")
    if not send:
        extra = {"plan": f"将发主帖 {item_id}，随后回复 {reply[2]}"} if reply is not None and matches else {}
        return _result("DRY_RUN" if matches else "HASH_MISMATCH", 0 if matches else 1, item_id, **extra)

    # Exclusive reservation also blocks overlapping invocations and uncertain outcomes.
    marker.parent.mkdir(parents=True, exist_ok=True)
    try:
        with marker.open("x", encoding="utf-8") as stream:
            json.dump(failure("post", "pending"), stream)
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError:
        return _result("BLOCKED_BY_MARKER", 1)
    stage = "state"
    try:
        # Recheck after reservation: the day may have turned, and another invocation may just have finished.
        if _utc(clock()).date() != now.date():
            marker.unlink()
            return _result("DAY_CHANGED", 0, item_id)
        posted = _posted(state_path)
        today = _posted_today(posted, now.date())
        if len(today) >= daily_cap:
            marker.unlink()
            return _result("ALREADY_POSTED_TODAY")
        if item_id in posted or digest in _digests(today):
            marker.unlink()
            return _result("NOTHING_DUE")
        if not matches:
            _atomic_json(marker, failure("hash", "mismatch"))
            return _result("HASH_MISMATCH", 1, item_id)
        # A near-repeat (other id, other sha256) may have gone out since the first check.
        references, counters["references_skipped"] = _references(queue_root, now.date(), posted, item_id)
        similar = _similar_to(text, references)
        if similar is None and reply_text is not None:
            similar = _similar_to(reply_text, references)
        if similar is not None:
            marker.unlink()
            return _result("TOO_SIMILAR", 1, item_id, similar_to=similar)
        stage = "post"
        poster = poster or _default_poster(state_dir)
        tweet_id = poster(text)
        stage = "state"
        posted[item_id] = {
            "tweet_id": tweet_id, "posted_at_utc": _stamp(now),
            "sha256": digest, "week": week, "text": text,
        }
        if reply is not None:
            posted[item_id]["reply"] = {"file": reply[2], "sha256": reply[1], "text": reply_text,
                                        "status": "pending", "attempts": 0}
        _atomic_json(state_path, {"posted": posted})
        ledgered = _ledger(state_dir, now, item_id, tweet_id, text, "")
        if reply is None:
            marker.unlink()
    except Exception:
        # Never serialize exception messages or attributes: they may contain secrets.
        try:
            _atomic_json(marker, failure(stage, "error"))
        except Exception:
            # "from None": the poster's exception (it may hold the post or a token) stays out of the traceback.
            raise RuntimeError("could not write the failure marker") from None
        return _result("PUBLISH_FAILED", 1, item_id)
    if reply is None:
        return _result("POSTED", item_id=item_id, tweet_id=tweet_id, **({} if ledgered else {"ledger": "not_written"}))
    # The post is recorded; the marker is still held for the reply.
    out = _send_reply(state_path, marker, now, poster, posted, item_id)
    return out if ledgered else {**out, "ledger": "not_written"}


def _ledger(state_dir, now, item_id, tweet_id, text, part):
    """Append one spend row; never raises (the post is already recorded). Returns True when written."""
    with_url = bool(_URL.search(text))
    price = PRICE_WITH_URL if with_url else PRICE_POST
    label = "带链接" if with_url else "无链接"
    exact = "$0.200" if with_url else "$0.015"
    fields = [
        _utc(now).date().isoformat(),
        f"X API 发帖：{item_id}{part}（{label}，按官方定价页 {exact} 估，向上取整到分；以 Developer Console 账单为准，未对账）",
        price, "budget", "run_queue（自动）", "owner", "X 队列自动发帖", f"tweet id {tweet_id}；自动记账",
    ]
    if any("\t" in f or "\n" in f for f in fields):
        return False
    try:
        path = state_dir / LEDGER_NAME
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="\n") as stream:
            if stream.tell() == 0:   # same header as spend-ledger.tsv, so spend_report.py --check --file reads it
                stream.write("date\titem\tamount_usd\tbudget\tspent_by\tapproved_by\tgoal\tsource\n")
            stream.write("\t".join(fields) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        return True
    except Exception:   # noqa: BLE001  never let the ledger turn a post that went out into a failure
        return False


def _default_poster(state_dir):
    if __package__:
        from . import x_post
    else:
        import x_post
    return x_post.XClient(x_post.KeyringStore(), state_dir).post


def _retry_reply(state_path, marker, now, poster, state_dir, item_id):
    """A later run: send the reply still owed, never the post again. One action per run."""
    marker.parent.mkdir(parents=True, exist_ok=True)
    try:
        with marker.open("x", encoding="utf-8") as stream:
            json.dump({"time_utc": _stamp(now), "id": item_id, "stage": "reply", "kind": "pending"}, stream)
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError:
        return _result("BLOCKED_BY_MARKER", 1)
    try:
        posted = _posted(state_path)
        if _pending_reply(posted) != item_id:
            marker.unlink()
            return _result("NOTHING_DUE")
    except _BAD_STATE:
        return _result("BAD_STATE", 2)          # marker stays: a person looks
    return _send_reply(state_path, marker, now, poster or _default_poster(state_dir), posted, item_id)


def _send_reply(state_path, marker, now, poster, posted, item_id):
    """Send the owed reply under the held marker, record the outcome, release the marker."""
    record = posted[item_id]
    reply = record["reply"]
    reply["attempts"] += 1
    try:
        reply_id = poster(reply["text"], reply_to=record["tweet_id"])
    except Exception:
        reply_id = None          # never keep the exception: it may hold the text or a token
    ledgered = True
    if reply_id:
        reply.update(status="posted", tweet_id=reply_id, posted_at_utc=_stamp(now))
        ledgered = _ledger(state_path.parent.parent, now, item_id, reply_id, reply["text"], " 的回复")
    elif reply["attempts"] >= REPLY_TRIES:
        reply["status"] = "failed"
    try:
        _atomic_json(state_path, {"posted": posted})
    except Exception:
        try:
            _atomic_json(marker, {"time_utc": _stamp(now), "id": item_id, "stage": "reply_state", "kind": "error"})
        except Exception:
            raise RuntimeError("could not write the failure marker") from None
        return _result("PUBLISH_FAILED", 1, item_id)
    marker.unlink()
    if reply_id:
        return _result("POSTED", item_id=item_id, tweet_id=record["tweet_id"], reply_tweet_id=reply_id,
                       **({} if ledgered else {"ledger": "not_written"}))
    if reply["status"] == "failed":
        return _result("REPLY_FAILED", 1, item_id, tweet_id=record["tweet_id"], attempts=reply["attempts"])
    return _result("REPLY_PENDING", 1, item_id, tweet_id=record["tweet_id"], attempts=reply["attempts"])


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queue-root", type=Path, default=Path("content/queue"))
    parser.add_argument("--state-dir", type=Path, default=Path(".local/x-publish"))
    parser.add_argument("--now", help="Timezone-aware ISO8601 timestamp, normally ending in Z")
    parser.add_argument("--send", action="store_true")
    parser.add_argument("--daily-cap", type=int, choices=range(1, DAILY_CAP_MAX + 1), default=DAILY_CAP_DEFAULT,
                        help="posts allowed per UTC day (each run still posts at most one)")
    args = parser.parse_args(argv)
    try:
        now = _utc(datetime.fromisoformat(args.now.replace("Z", "+00:00"))) if args.now else datetime.now(timezone.utc)
    except ValueError:
        parser.error("--now requires a timezone-aware ISO8601 timestamp")
    clock = (lambda: now) if args.now else (lambda: datetime.now(timezone.utc))
    result = run(args.queue_root, args.state_dir, now, args.send, daily_cap=args.daily_cap, clock=clock)
    print(json.dumps(result, ensure_ascii=False))
    return result["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
