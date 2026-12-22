"""发帖队列验收测试。

被测：scripts/publish/run_queue.py（只用标准库；发帖只经 scripts/publish/x_post.py）。
接口：
  run(queue_root: Path, state_dir: Path, now: datetime, send: bool, poster=None) -> dict
      poster(text: str) -> tweet_id；send=True 且 poster=None 时用 x_post.XClient(x_post.KeyringStore(), state_dir).post
      返回 {"status": ..., "exit_code": int, "id": 条目 id 或 None, "tweet_id": 仅 POSTED 时有}
  main(argv) -> int    # --queue-root（默认 content/queue）--state-dir（默认 .local/x-publish）
                       # --now ISO8601Z（默认当前 UTC）--send（不带＝dry-run）；stdout 打一行 JSON（不含帖子正文）
规则：
  1. 只看 <queue_root>/<周>/manifest.json 里 **"autopost": true** 的 manifest（没有这个键＝不归自动发，整份跳过——
     第 1 周是人手动排的，不许重发）。
  2. 候选条目：status == "approved"、hold 为 false、publish_on == now 的 UTC 日期、now 的 UTC 时间 ≥ publish_at_utc、
     该 id 不在已发状态里。多个候选取 (publish_at_utc, id) 最小的一个。
  3. 每个 UTC 日最多发 1 条（看状态文件里当天是否已有成功记录，跨 manifest 也算）→ 已发过则 ALREADY_POSTED_TODAY，exit 0。
  4. 发前对 file 的原始字节算 sha256，须等于条目的 sha256；不等 → 不发，写标记，status HASH_MISMATCH，exit 1。
     发出的正文＝文件字节按 UTF-8 解码，原样不改。
  5. dry-run（send=False）：不调用 poster、不写状态、不写标记；status DRY_RUN，exit 0。
  6. 成功：状态文件 <state_dir>/queue/state.json 原子写入 {"posted": {id: {"tweet_id","posted_at_utc","sha256","week"}}}；
     清掉标记；status POSTED，exit 0。
  7. poster 抛任何异常：不重试；写标记 <state_dir>/queue/PUBLISH_FAILED（JSON：time_utc、id、stage、kind；不含正文与令牌）；
     状态不记为已发；status PUBLISH_FAILED，exit 1。
  8. 标记存在时不再发任何东西（发没发出去不确定，等人看过删掉标记）：status BLOCKED_BY_MARKER，exit 1；dry-run 不受此限。
  9. 没有候选：status NOTHING_DUE，exit 0。manifest 读不了/格式不对：status BAD_MANIFEST，exit 2，不发。
  10. file 必须在该周目录之内（防 ../ 逃逸），否则按 BAD_MANIFEST。
"""
import hashlib
import json
from datetime import datetime, timezone

import pytest

from scripts.publish import run_queue as Q

NOW = datetime(2026, 12, 14, 14, 5, tzinfo=timezone.utc)


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def item(i, text, *, day="2026-12-14", at="14:00", status="approved", hold=False, digest=None):
    return {"id": i, "status": status, "publish_on": day, "publish_at_utc": at, "file": f"{i}.txt",
            "sha256": digest or sha(text), "chars": len(text), "hold": hold, "hold_reason": None}, text


def make_week(root, week, pairs, *, autopost=True):
    folder = root / week
    folder.mkdir(parents=True)
    manifest = {"week": week, "items": [p[0] for p in pairs]}
    if autopost is not None:
        manifest["autopost"] = autopost
    (folder / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    for meta, text in pairs:
        (folder / meta["file"]).write_bytes(text.encode("utf-8"))
    return folder


class Poster:
    def __init__(self, fail=None):
        self.sent, self.fail = [], fail

    def __call__(self, text):
        if self.fail:
            raise self.fail
        self.sent.append(text)
        return f"19{len(self.sent):017d}"


@pytest.fixture()
def dirs(tmp_path):
    return tmp_path / "queue", tmp_path / "state"


def state(state_dir):
    path = state_dir / "queue" / "state.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"posted": {}}


def marker(state_dir):
    return state_dir / "queue" / "PUBLISH_FAILED"


def test_posts_todays_item_once_and_records_it(dirs):
    root, sd = dirs
    make_week(root, "2026-W2", [item("w2-1", "今天这条 – exact bytes\n第二行"), item("w2-2", "明天", day="2026-12-15")])
    poster = Poster()
    out = Q.run(root, sd, NOW, True, poster)
    assert out["status"] == "POSTED" and out["exit_code"] == 0 and out["id"] == "w2-1"
    assert poster.sent == ["今天这条 – exact bytes\n第二行"]
    rec = state(sd)["posted"]["w2-1"]
    assert rec["tweet_id"] == out["tweet_id"] and rec["week"] == "2026-W2" and rec["sha256"] == sha(poster.sent[0])
    assert rec["posted_at_utc"].startswith("2026-12-14T14:05")
    again = Q.run(root, sd, NOW.replace(hour=20), True, poster)
    assert again["status"] == "ALREADY_POSTED_TODAY" and again["exit_code"] == 0 and len(poster.sent) == 1


def test_manifest_without_autopost_flag_is_never_sent(dirs):
    root, sd = dirs
    make_week(root, "2026-W1", [item("w1-1", "手动排过的")], autopost=None)
    make_week(root, "2026-W1b", [item("w1b-1", "显式关掉的")], autopost=False)
    poster = Poster()
    out = Q.run(root, sd, NOW, True, poster)
    assert out["status"] == "NOTHING_DUE" and out["exit_code"] == 0 and poster.sent == []


@pytest.mark.parametrize("kwargs", [
    dict(status="draft"), dict(hold=True), dict(day="2026-12-13"), dict(day="2026-12-15"), dict(at="14:06"),
])
def test_ineligible_items_are_skipped(dirs, kwargs):
    root, sd = dirs
    make_week(root, "2026-W2", [item("w2-1", "x", **kwargs)])
    poster = Poster()
    out = Q.run(root, sd, NOW, True, poster)
    assert out["status"] == "NOTHING_DUE" and poster.sent == []


def test_one_per_utc_day_across_manifests_earliest_first(dirs):
    root, sd = dirs
    make_week(root, "2026-W2", [item("w2-b", "later", at="13:00"), item("w2-a", "also 13", at="13:00")])
    make_week(root, "2026-W3", [item("w3-1", "earliest", at="09:30")])
    poster = Poster()
    assert Q.run(root, sd, NOW, True, poster)["id"] == "w3-1"
    assert Q.run(root, sd, NOW, True, poster)["status"] == "ALREADY_POSTED_TODAY"
    assert poster.sent == ["earliest"]
    nxt = Q.run(root, sd, NOW.replace(day=15), True, poster)
    assert nxt["status"] == "NOTHING_DUE"  # 昨天没轮到的不补发


def test_hash_mismatch_blocks_and_leaves_marker(dirs):
    root, sd = dirs
    folder = make_week(root, "2026-W2", [item("w2-1", "定稿")])
    (folder / "w2-1.txt").write_bytes("被改过".encode("utf-8"))
    poster = Poster()
    out = Q.run(root, sd, NOW, True, poster)
    assert out["status"] == "HASH_MISMATCH" and out["exit_code"] == 1 and poster.sent == []
    info = json.loads(marker(sd).read_text(encoding="utf-8"))
    assert info["id"] == "w2-1" and info["stage"] == "hash" and "被改过" not in json.dumps(info, ensure_ascii=False)
    assert state(sd)["posted"] == {}


def test_dry_run_touches_nothing(dirs):
    root, sd = dirs
    make_week(root, "2026-W2", [item("w2-1", "定稿")])
    poster = Poster()
    out = Q.run(root, sd, NOW, False, poster)
    assert out["status"] == "DRY_RUN" and out["exit_code"] == 0 and out["id"] == "w2-1"
    assert poster.sent == [] and not (sd / "queue").exists()


def test_poster_failure_marks_and_then_blocks_until_marker_removed(dirs):
    root, sd = dirs
    make_week(root, "2026-W2", [item("w2-1", "定稿")])
    bad = Poster(fail=RuntimeError("post:http:503 Bearer SECRET-TOKEN-zzz"))
    out = Q.run(root, sd, NOW, True, bad)
    assert out["status"] == "PUBLISH_FAILED" and out["exit_code"] == 1
    raw = marker(sd).read_text(encoding="utf-8")
    assert "SECRET-TOKEN-zzz" not in raw and "定稿" not in raw and json.loads(raw)["id"] == "w2-1"
    assert "SECRET-TOKEN-zzz" not in json.dumps(out)
    assert state(sd)["posted"] == {}

    good = Poster()
    blocked = Q.run(root, sd, NOW, True, good)
    assert blocked["status"] == "BLOCKED_BY_MARKER" and blocked["exit_code"] == 1 and good.sent == []
    assert Q.run(root, sd, NOW, False, good)["status"] == "DRY_RUN"

    marker(sd).unlink()
    ok = Q.run(root, sd, NOW, True, good)
    assert ok["status"] == "POSTED" and good.sent == ["定稿"] and not marker(sd).exists()


@pytest.mark.parametrize("breaker", ["garbage", "no_items", "escape", "missing_file"])
def test_bad_manifest_never_posts(dirs, breaker):
    root, sd = dirs
    folder = make_week(root, "2026-W2", [item("w2-1", "定稿")])
    path = folder / "manifest.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    if breaker == "garbage":
        path.write_text("{not json", encoding="utf-8")
    elif breaker == "no_items":
        data.pop("items"); path.write_text(json.dumps(data), encoding="utf-8")
    elif breaker == "escape":
        (root / "outside.txt").write_bytes("定稿".encode("utf-8"))
        data["items"][0]["file"] = "../outside.txt"; path.write_text(json.dumps(data), encoding="utf-8")
    else:
        (folder / "w2-1.txt").unlink()
    poster = Poster()
    out = Q.run(root, sd, NOW, True, poster)
    assert out["status"] == "BAD_MANIFEST" and out["exit_code"] == 2 and poster.sent == []


def test_main_defaults_to_dry_run_and_prints_one_json_line_without_body(dirs, capsys):
    root, sd = dirs
    make_week(root, "2026-W2", [item("w2-1", "正文不该出现在输出里")])
    code = Q.main(["--queue-root", str(root), "--state-dir", str(sd), "--now", "2026-12-14T14:05:00Z"])
    printed = capsys.readouterr().out.strip()
    assert code == 0 and "\n" not in printed
    data = json.loads(printed)
    assert data["status"] == "DRY_RUN" and data["id"] == "w2-1" and "正文不该出现在输出里" not in printed
    assert not (sd / "queue").exists()
