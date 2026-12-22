#!/usr/bin/env python3
"""Check (and optionally fix) sha256/chars in X queue manifests; fail on dates the queue cannot read or posts over 280 characters.

    python scripts/ops/queue_manifest_sync.py [--write] [--accept FOLDER/ID ...] [MANIFEST ...]

With no MANIFEST: every content/queue/*/manifest.json. Without --write it only reports
(exit 1 when anything is off). --write rewrites sha256/chars only; dates, status and hold are never touched.

The sha256 check exists to refuse a post that changed after it was approved. So --write never re-hashes an item
that is status=approved and hold=false: it reports it instead. After the changed text has been reviewed again,
name the item with --accept FOLDER/ID (for example 2026-W-AI1/ai-3) to allow that one rewrite;
repeat --accept for each item.
An approved item whose hold flag is missing counts as live.

Length is counted with len() on the text, not with X's weighted count (links and CJK characters count differently);
that is enough for plain English posts.

An item may also carry reply_file + reply_sha256 (the first reply): both or neither, a file other
than the post inside the folder, UTF-8, non-empty, at most 280 characters. --write re-hashes reply_sha256 under
the same approved-item protection.
"""
import argparse
import hashlib
import json
import os
import sys
from datetime import date, time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MAX_CHARS = 280


def check(path: Path, write: bool, accept=(), seen=None, used=None):
    seen = set() if seen is None else seen
    used = set() if used is None else used
    try:
        text = path.read_text(encoding="utf-8")
        manifest = json.loads(text)
    except (UnicodeDecodeError, ValueError):
        return [f"{path.name}: not readable as UTF-8 JSON"]
    problems, changed = [], False
    if not isinstance(manifest, dict) or not isinstance(manifest.get("items"), list):
        return [f"{path.name}: no items list"]
    if manifest.get("autopost") is True and not (isinstance(manifest.get("week"), str) and manifest["week"]):
        problems.append(f"{path.name}: week must be a non-empty string")
    for entry in manifest["items"]:
        if not isinstance(entry, dict):
            problems.append(f"{path.name}: an item is not an object")
            continue
        item = entry.get("id", "?")
        if not isinstance(entry.get("id"), str) or not entry["id"]:
            problems.append(f"{path.name} {item}: id must be a non-empty string")
        elif manifest.get("autopost") is True:
            # run_queue only reads autopost manifests, so only they can collide
            if entry["id"] in seen:
                problems.append(f"{path.name} {item}: duplicate id (the whole queue stops with BAD_MANIFEST)")
            seen.add(entry["id"])
        if not isinstance(entry.get("status"), str) or not isinstance(entry.get("hold"), bool):
            problems.append(f"{path.name} {item}: status must be text and hold must be true or false")
        # run_queue skips a manifest whose autopost is not exactly true, so dates only matter then
        for key, parse in ((("publish_on", date.fromisoformat), ("publish_at_utc", time.fromisoformat)) if manifest.get("autopost") is True else ()):
            try:
                value = parse(entry[key])
                if key == "publish_at_utc" and value.tzinfo is not None:
                    raise ValueError("offset")
            except (KeyError, TypeError, ValueError):
                problems.append(f"{path.name} {item}: {key} is missing or not a valid value (the whole queue stops with BAD_MANIFEST)")
        folder = path.parent.resolve()
        post = (folder / str(entry.get("file", ""))).resolve()
        if not post.is_relative_to(folder) or not post.is_file():
            problems.append(f"{path.name} {item}: file {entry.get('file')} not found inside the manifest folder")
            continue
        raw = post.read_bytes()
        try:
            post_text = raw.decode("utf-8")
        except UnicodeDecodeError:
            problems.append(f"{path.name} {item}: file is not UTF-8")
            continue
        digest, chars = hashlib.sha256(raw).hexdigest(), len(post_text)
        if chars > MAX_CHARS:
            problems.append(f"{path.name} {item}: {chars} characters, over {MAX_CHARS}")
        if entry.get("sha256") != digest or entry.get("chars") != chars:
            live = entry.get("status") == "approved" and entry.get("hold") is not True
            key = f"{path.parent.name}/{item}"
            if key in accept:
                used.add(key)
            if write and live and key not in accept:
                problems.append(f"{path.name} {item}: approved post changed after approval; re-review it, then --accept {key}")
            elif write:
                entry["sha256"], entry["chars"], changed = digest, chars, True
            else:
                problems.append(f"{path.name} {item}: sha256/chars out of date")
        reply_problems, reply_changed = _check_reply(path, entry, item, folder, write, accept, used)
        problems += reply_problems
        changed = changed or reply_changed
    if changed:
        out = json.dumps(manifest, ensure_ascii=False, indent=1) + ("\n" if text.endswith("\n") else "")
        tmp = path.with_name(path.name + ".tmp")
        try:
            tmp.write_text(out, encoding="utf-8")
            os.replace(tmp, path)
        finally:
            if tmp.exists():
                tmp.unlink()
    return problems


def _check_reply(path, entry, item, folder, write, accept, used):
    if ("reply_file" in entry) != ("reply_sha256" in entry):
        return [f"{path.name} {item}: reply_file and reply_sha256 go together (the whole queue stops with BAD_MANIFEST)"], False
    if "reply_file" not in entry:
        return [], False
    name = entry["reply_file"]
    reply = (folder / str(name)).resolve()
    if (not isinstance(name, str) or not name or Path(name).is_absolute() or name == entry.get("file")
            or not reply.is_relative_to(folder) or not reply.is_file()):
        return [f"{path.name} {item}: reply_file {name} must be another file inside the manifest folder"], False
    raw = reply.read_bytes()
    try:
        reply_text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return [f"{path.name} {item}: reply file is not UTF-8"], False
    problems = []
    if not reply_text.strip() or len(reply_text) > MAX_CHARS:
        problems.append(f"{path.name} {item}: reply has {len(reply_text)} characters; needs 1 to {MAX_CHARS}")
    digest = hashlib.sha256(raw).hexdigest()
    if entry.get("reply_sha256") == digest:
        return problems, False
    live = entry.get("status") == "approved" and entry.get("hold") is not True
    key = f"{path.parent.name}/{item}"
    if key in accept:
        used.add(key)
    if write and live and key not in accept:
        return problems + [f"{path.name} {item}: approved reply changed after approval; re-review it, then --accept {key}"], False
    if write:
        entry["reply_sha256"] = digest
        return problems, True
    return problems + [f"{path.name} {item}: reply_sha256 out of date"], False


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--accept", action="append", default=[], metavar="FOLDER/ID")
    parser.add_argument("manifests", nargs="*")
    args = parser.parse_args(argv)
    paths = [Path(p) for p in args.manifests] or sorted((ROOT / "content/queue").glob("*/manifest.json"))
    seen, used = set(), set()
    problems = [line for path in paths for line in check(path, args.write, set(args.accept), seen, used)]
    for key in sorted(set(args.accept) - used):
        problems.append(f"--accept {key}: no item with a stale hash has that FOLDER/ID")
    for line in problems:
        print(line)
    print(f"{len(paths)} manifests, {len(problems)} problems")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
