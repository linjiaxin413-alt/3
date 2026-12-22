"""Acceptance tests for the near-duplicate check.

X policy: avoid duplicate or near-duplicate posts. Before posting, run_queue
compares the due item against every queue item dated in the previous SIMILARITY_DAYS days
(any manifest, autopost or manual, approved and not held) and against recently posted ids.
Normalization: NFKC, lowercase, URLs removed, whitespace collapsed. Ratio is
difflib.SequenceMatcher(None, a, b, autojunk=False).ratio(); >= SIMILARITY_THRESHOLD refuses.

Refusal: status TOO_SIMILAR, exit 1, "similar_to" = the matching id, poster never called,
no PUBLISH_FAILED marker (the outcome is certain), state unchanged. Dry-run reports it too.
Real queue on main 12-11: the most similar pair of 28 posts scores 0.519, so 0.85 has margin.
"""
from datetime import datetime, timezone

import pytest

from scripts.publish import run_queue as Q
from tests.test_x_run_queue import Poster, dirs, item, make_week, marker, state  # noqa: F401  (dirs is a fixture)

NOW = datetime(2026, 12, 14, 14, 5, tzinfo=timezone.utc)
BASE = ("Gardeners: write down every litre from the first watering to the last one. "
        "A bed needs about 12.5 litres a week, so a 40 day summer comes to 71 litres in all.")


def test_constants():
    assert Q.SIMILARITY_THRESHOLD == 0.85
    assert Q.SIMILARITY_DAYS == 14


@pytest.mark.parametrize("variant", [
    BASE,                                                     # identical
    "  " + BASE.upper().replace(" ", "   ") + "\n",            # case and whitespace
    BASE + " https://example.com/page",                      # only a URL added
    BASE.replace("40 day summer", "45 day summer"),          # one detail changed
])
def test_near_duplicate_of_recent_item_is_refused(dirs, variant):
    root, state_dir = dirs
    make_week(root, "W-old", [item("old-1", BASE, day="2026-12-11")])
    make_week(root, "W-new", [item("new-1", variant)])
    poster = Poster()
    result = Q.run(root, state_dir, NOW, True, poster)
    assert (result["status"], result["exit_code"], result["id"], result["similar_to"]) == \
        ("TOO_SIMILAR", 1, "new-1", "old-1")
    assert poster.sent == []
    assert not marker(state_dir).exists()
    assert state(state_dir) == {"posted": {}}


def test_manual_week_counts_as_reference(dirs):
    """A hand-posted week has no autopost flag; its texts still block repeats."""
    root, state_dir = dirs
    make_week(root, "W1", [item("w1-5", BASE, day="2026-12-08")], autopost=None)
    make_week(root, "W2", [item("r-3", BASE)])
    result = Q.run(root, state_dir, NOW, True, Poster())
    assert (result["status"], result["similar_to"]) == ("TOO_SIMILAR", "w1-5")


def test_dry_run_reports_too_similar(dirs):
    root, state_dir = dirs
    make_week(root, "W-old", [item("old-1", BASE, day="2026-12-13")])
    make_week(root, "W-new", [item("new-1", BASE)])
    result = Q.run(root, state_dir, NOW, False)
    assert (result["status"], result["exit_code"], result["similar_to"]) == ("TOO_SIMILAR", 1, "old-1")


@pytest.mark.parametrize("old", [
    dict(day="2026-11-29"),                     # 15 days back: outside the window
    dict(day="2026-12-13", hold=True),          # held, never went out
    dict(day="2026-12-13", status="pending_owner"),
    dict(day="2026-12-15"),                     # future items are not references
])
def test_items_outside_reference_set_do_not_block(dirs, old):
    root, state_dir = dirs
    make_week(root, "W-old", [item("old-1", BASE, **old)])
    make_week(root, "W-new", [item("new-1", BASE)])
    poster = Poster()
    result = Q.run(root, state_dir, NOW, True, poster)
    assert result["status"] == "POSTED"
    assert poster.sent == [BASE]


def test_distinct_post_goes_out(dirs):
    root, state_dir = dirs
    make_week(root, "W-old", [item("old-1", BASE, day="2026-12-13")])
    other = ("Seeds not up after 20 days? Check the soil first: "
             "'If it is dry two fingers down, give it a little and wait 10 days more.'")
    make_week(root, "W-new", [item("new-1", other)])
    poster = Poster()
    assert Q.run(root, state_dir, NOW, True, poster)["status"] == "POSTED"
    assert poster.sent == [other]


# --- review round 1 ---

def test_broken_unrelated_manual_week_does_not_block_due_post(dirs):
    """A broken history manifest is skipped (and counted), not a reason to stop today's post."""
    root, state_dir = dirs
    broken = root / "W-old"
    broken.mkdir(parents=True)
    (broken / "manifest.json").write_text('{"week": "W-old"}', encoding="utf-8")   # no items
    make_week(root, "W-new", [item("new-1", BASE)])
    poster = Poster()
    result = Q.run(root, state_dir, NOW, True, poster)
    assert result["status"] == "POSTED"
    assert result["references_skipped"] == 1
    assert poster.sent == [BASE]


def test_missing_reference_file_is_skipped_not_fatal(dirs):
    root, state_dir = dirs
    folder = make_week(root, "W-old", [item("old-1", "something else entirely", day="2026-12-12")],
                       autopost=None)
    (folder / "old-1.txt").unlink()
    make_week(root, "W-new", [item("new-1", BASE)])
    result = Q.run(root, state_dir, NOW, True, Poster())
    assert (result["status"], result["references_skipped"]) == ("POSTED", 1)


def test_posted_record_keeps_the_text_that_went_out(dirs):
    root, state_dir = dirs
    make_week(root, "W-a", [item("a-1", BASE, day="2026-12-14")])
    assert Q.run(root, state_dir, NOW, True, Poster())["status"] == "POSTED"
    assert state(state_dir)["posted"]["a-1"]["text"] == BASE


def test_archived_or_edited_draft_still_blocks_a_repeat(dirs):
    """The reference for an already-posted id is the stored text, not the current draft file."""
    root, state_dir = dirs
    import json
    later = NOW.replace(day=16)
    (state_dir / "queue").mkdir(parents=True)
    (state_dir / "queue" / "state.json").write_text(json.dumps({"posted": {"gone-1": {
        "tweet_id": "1", "posted_at_utc": "2026-12-14T14:05:00Z", "sha256": "0" * 64,
        "week": "W-archived", "text": BASE}}}), encoding="utf-8")
    make_week(root, "W-new", [item("new-1", BASE, day="2026-12-16")])
    result = Q.run(root, state_dir, later, True, Poster())
    assert (result["status"], result["similar_to"]) == ("TOO_SIMILAR", "gone-1")


def test_link_only_posts_compare_with_their_links(dirs):
    root, state_dir = dirs
    make_week(root, "W-old", [item("old-1", "https://example.com/a", day="2026-12-13")])
    make_week(root, "W-new", [item("new-1", "https://example.org/completely-different-page")])
    assert Q.run(root, state_dir, NOW, True, Poster())["status"] == "POSTED"


def test_future_dated_posted_record_is_not_a_reference(dirs):
    root, state_dir = dirs
    import json
    (state_dir / "queue").mkdir(parents=True)
    (state_dir / "queue" / "state.json").write_text(json.dumps({"posted": {"future-1": {
        "tweet_id": "1", "posted_at_utc": "2026-12-20T14:05:00Z", "sha256": "0" * 64,
        "week": "W-x", "text": BASE}}}), encoding="utf-8")
    make_week(root, "W-new", [item("new-1", BASE)])
    result = Q.run(root, state_dir, NOW, True, Poster())
    assert result["status"] != "TOO_SIMILAR"


# --- review round 2 ---

LONG = "Water it daily. " * 17          # review round 2 repro: 0.0 with autojunk, 0.996 without


def test_long_near_duplicate_is_caught(dirs):
    """Normalized posts over 200 characters: difflib's autojunk must not hide a repeat."""
    root, state_dir = dirs
    assert len(LONG) > 200
    make_week(root, "W-old", [item("old-1", LONG, day="2026-12-12")])
    make_week(root, "W-new", [item("new-1", "x" + LONG[1:])])
    result = Q.run(root, state_dir, NOW, True, Poster())
    assert (result["status"], result["similar_to"]) == ("TOO_SIMILAR", "old-1")


def test_reference_without_a_string_id_is_skipped_and_others_still_checked(dirs):
    import json
    root, state_dir = dirs
    folder = root / "W-old"
    folder.mkdir(parents=True)
    bad, _ = item("x", BASE, day="2026-12-12")
    bad["id"] = None
    good, _ = item("old-2", BASE, day="2026-12-13")
    (folder / "x.txt").write_bytes(BASE.encode("utf-8"))
    (folder / "old-2.txt").write_bytes(BASE.encode("utf-8"))
    (folder / "manifest.json").write_text(json.dumps({"week": "W-old", "items": [bad, good]}),
                                          encoding="utf-8")
    make_week(root, "W-new", [item("new-1", BASE)])
    result = Q.run(root, state_dir, NOW, True, Poster())
    assert (result["status"], result["similar_to"], result["references_skipped"]) == \
        ("TOO_SIMILAR", "old-2", 1)
