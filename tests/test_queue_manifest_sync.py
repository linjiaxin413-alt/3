import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "ops"))
import queue_manifest_sync as sync


def _manifest(tmp_path, text, autopost=True, **entry):
    (tmp_path / "p.txt").write_text(text, encoding="utf-8")
    item = {"id": "p", "file": "p.txt", "sha256": "0" * 64, "chars": 0,
            "publish_on": "2026-12-20", "publish_at_utc": "14:00", "status": "draft", "hold": True}
    item.update(entry)
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps({"week": "t", "autopost": autopost, "items": [item]}), encoding="utf-8")
    return path


def test_stale_hash_is_reported_then_fixed(tmp_path):
    path = _manifest(tmp_path, "hello")
    assert sync.check(path, write=False) == ["manifest.json p: sha256/chars out of date"]
    assert sync.check(path, write=True) == []
    assert json.loads(path.read_text(encoding="utf-8"))["items"][0]["chars"] == 5
    assert sync.check(path, write=False) == []


def test_missing_date_and_overlong_post_are_reported(tmp_path):
    path = _manifest(tmp_path, "x" * 281, publish_on=None)
    problems = sync.check(path, write=True)
    assert any("publish_on" in line for line in problems)
    assert any("281 characters" in line for line in problems)


def test_dates_are_only_required_when_autopost_is_true(tmp_path):
    path = _manifest(tmp_path, "hi", autopost=False, publish_on=None)
    assert all("publish_on" not in line for line in sync.check(path, write=False))


def test_bad_time_missing_file_and_missing_items(tmp_path):
    path = _manifest(tmp_path, "hi", publish_at_utc="25:00", file="nope.txt")
    problems = sync.check(path, write=False)
    assert any("publish_at_utc" in line for line in problems)
    assert any("not found" in line for line in problems)
    empty = tmp_path / "empty.json"
    empty.write_text("{}", encoding="utf-8")
    assert sync.check(empty, write=False) == ["empty.json: no items list"]


def test_write_only_touches_sha256_and_chars(tmp_path):
    path = _manifest(tmp_path, "hi", status="draft", hold=True, publish_on="2026-12-20")
    sync.check(path, write=True)
    item = json.loads(path.read_text(encoding="utf-8"))["items"][0]
    assert (item["status"], item["hold"], item["publish_on"]) == ("draft", True, "2026-12-20")


def test_main_exit_codes(tmp_path):
    path = _manifest(tmp_path, "hi")
    assert sync.main([str(path)]) == 1
    assert sync.main(["--write", str(path)]) == 0
    assert sync.main([str(path)]) == 0


def test_write_refuses_to_rehash_an_approved_live_post_unless_accepted(tmp_path):
    path = _manifest(tmp_path, "edited after approval", status="approved", hold=False)
    problems = sync.check(path, write=True)
    key = f"{tmp_path.name}/p"
    assert problems == [f"manifest.json p: approved post changed after approval; re-review it, then --accept {key}"]
    assert json.loads(path.read_text(encoding="utf-8"))["items"][0]["sha256"] == "0" * 64
    assert sync.check(path, write=True, accept={key}) == []
    assert json.loads(path.read_text(encoding="utf-8"))["items"][0]["chars"] == 21


def test_path_outside_folder_and_non_utf8_are_reported(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("x", encoding="utf-8")
    folder = tmp_path / "q"
    folder.mkdir()
    path = _manifest(folder, "hi", file="../outside.txt")
    assert any("not found inside" in line for line in sync.check(path, write=False))
    (folder / "p.txt").write_bytes(b"\xff\xfe")
    path = _manifest(folder, "hi")
    (folder / "p.txt").write_bytes(b"\xff\xfe")
    assert any("not UTF-8" in line for line in sync.check(path, write=False))


def test_offset_time_missing_hold_and_odd_json(tmp_path):
    path = _manifest(tmp_path, "hi", publish_at_utc="14:00+01:00")
    assert any("publish_at_utc" in line for line in sync.check(path, write=False))
    path = _manifest(tmp_path, "edited", status="approved")
    entry = json.loads(path.read_text(encoding="utf-8"))
    del entry["items"][0]["hold"]
    path.write_text(json.dumps(entry), encoding="utf-8")
    assert any("approved post changed" in line for line in sync.check(path, write=True))
    for text in ("[]", '"x"', '{"items": [1]}', "\xff"):
        path.write_bytes(text.encode("latin-1"))
        assert sync.check(path, write=False)


def test_duplicate_id_week_and_flag_types(tmp_path):
    path = _manifest(tmp_path, "hi")
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["items"].append(dict(manifest["items"][0]))
    manifest["items"][0]["hold"] = 0
    manifest["week"] = ""
    path.write_text(json.dumps(manifest), encoding="utf-8")
    problems = sync.check(path, write=False)
    assert any("duplicate id" in line for line in problems)
    assert any("week must be" in line for line in problems)
    assert any("hold must be true or false" in line for line in problems)


def test_write_is_atomic_and_keeps_the_trailing_newline(tmp_path):
    path = _manifest(tmp_path, "hello")
    path.write_text(path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    sync.check(path, write=True)
    assert path.read_text(encoding="utf-8").endswith("}\n")
    assert not (tmp_path / "manifest.json.tmp").exists()


def test_duplicate_ids_only_count_between_autopost_manifests(tmp_path):
    seen = set()
    first = _manifest(tmp_path, "hi")
    other = tmp_path / "other"
    other.mkdir()
    second = _manifest(other, "hi", autopost=False)
    assert sync.check(first, write=False, seen=seen) == ["manifest.json p: sha256/chars out of date"]
    assert not any("duplicate" in line for line in sync.check(second, write=False, seen=seen))
    third = tmp_path / "third"
    third.mkdir()
    fourth = _manifest(third, "hi")
    assert any("duplicate id" in line for line in sync.check(fourth, write=False, seen=seen))


def test_unmatched_accept_key_is_reported_and_no_tmp_file_is_left(tmp_path):
    path = _manifest(tmp_path, "hello")
    assert sync.main(["--write", "--accept", "nowhere/x", str(path)]) == 1
    assert not (tmp_path / "manifest.json.tmp").exists()


def _with_reply(tmp_path, reply, **entry):
    (tmp_path / "r.txt").write_bytes(reply)
    import hashlib
    path = _manifest(tmp_path, "hello", reply_file="r.txt", reply_sha256=hashlib.sha256(reply).hexdigest(), **entry)
    sync.check(path, write=True)          # fix the post's own sha256/chars
    return path


def test_reply_fields_are_checked(tmp_path):
    path = _with_reply(tmp_path, b"link https://example.com/x")
    assert sync.check(path, write=False) == []
    data = json.loads(path.read_text(encoding="utf-8"))
    del data["items"][0]["reply_sha256"]
    path.write_text(json.dumps(data), encoding="utf-8")
    assert any("go together" in line for line in sync.check(path, write=False))


def test_reply_hash_is_reported_then_fixed_but_not_for_a_live_item(tmp_path):
    path = _with_reply(tmp_path, b"old link")
    (tmp_path / "r.txt").write_bytes(b"new link")
    assert sync.check(path, write=False) == ["manifest.json p: reply_sha256 out of date"]
    assert sync.check(path, write=True) == [] and sync.check(path, write=False) == []
    data = json.loads(path.read_text(encoding="utf-8"))
    data["items"][0].update(status="approved", hold=False)
    path.write_text(json.dumps(data), encoding="utf-8")
    (tmp_path / "r.txt").write_bytes(b"newer link")
    assert any("approved reply changed" in line for line in sync.check(path, write=True))
    assert sync.check(path, write=True, accept={"%s/p" % tmp_path.name}) == []


def test_reply_outside_same_file_too_long_and_not_utf8(tmp_path):
    path = _with_reply(tmp_path, b"x" * 281)
    assert any("281 characters" in line for line in sync.check(path, write=False))
    path = _with_reply(tmp_path, b"\xff\xfe")
    assert any("not UTF-8" in line for line in sync.check(path, write=False))
    for name in ("../r.txt", "p.txt", "missing.txt"):
        data = json.loads(path.read_text(encoding="utf-8"))
        data["items"][0]["reply_file"] = name
        path.write_text(json.dumps(data), encoding="utf-8")
        assert any("another file inside" in line for line in sync.check(path, write=False))
