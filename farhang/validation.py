"""Human validation: blind reviews of items, and the item statuses derived from them.

A reviewer first answers an item *blind* (without seeing the answer key), then sees the key and gives a verdict on
it: ``correct``, ``wrong`` or ``unsure``, with optional flags and a comment. Each reviewer's reviews live in
their own append-only file, ``validation/<reviewer>.jsonl``, so several people can review in parallel and merge
their files without conflicts. Two record types are appended:

- ``{"type": "blind", ...}`` when the reviewer submits their blind answer. The first blind answer for an item is
  the one that counts, so it cannot be changed after the key has been seen.
- ``{"type": "verdict", ...}`` when they judge the key. The latest verdict counts, so it can be revised.

Every record carries the item's content hash. Editing an item changes its hash, so earlier reviews stop counting
and the item has to be reviewed again.

Status rules (docs/BENCHMARK_DESIGN.md, section 6):

- ``validated``: at least two verdicts, and at least two thirds of them (and at least two) say ``correct``.
- ``disputed``: not validated, and some reviewer says the key is ``wrong``, or two or more verdicts fall short
  of the two-thirds bar. The item needs fixing or retiring.
- ``in_review``: some verdicts, but not enough yet.
- ``unreviewed``: no verdict on the current version of the item.
- ``outdated``: at least two verdicts, and at least half of those reviewers flag the item as no longer true of Iran
  today. Customs change, so these items are dropped like retired ones rather than fixed.
- ``retired``: ``metadata.status`` is ``retired``.

Only reviews by someone other than the item's author count: its ``metadata.author``, or for an imported source the
people listed under ``authors`` in config/sources.json (the dataset's own authors). Their flags are still reported.
"""

import hashlib
import json
import math
import re
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from .data import ROOT

REVIEWS_DIR = ROOT / "validation"
VERDICTS = ("correct", "wrong", "unsure")
FLAGS = {
    "ambiguous": "Ambiguous question",
    "multiple_correct": "More than one acceptable answer",
    "factual_error": "Factual error in the item",
    "unnatural_persian": "Unnatural or translated Persian",
    "outdated": "No longer the norm in Iran today (outdated)",
    "too_easy": "Too easy to be useful",
    "sensitive": "Offensive or sensitive",
}
# Metadata that reviews themselves change, so editing it must not invalidate them.
UNHASHED_METADATA = ("status", "human_agreement", "author")


def content_hash(item):
    """Short hash of everything a reviewer judges: the item minus bookkeeping fields."""
    clean = {k: v for k, v in item.items() if not k.startswith("_")}
    clean["metadata"] = {k: v for k, v in clean.get("metadata", {}).items() if k not in UNHASHED_METADATA}
    blob = json.dumps(clean, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def reviewer_slug(name):
    """A file-system-safe reviewer id (keeps Persian letters)."""
    slug = re.sub(r"[^\w-]+", "-", (name or "").strip().lower()).strip("-_")
    return slug[:40]


def blind_correct(item, answer):
    """Whether a blind answer matches the key: True, False, or None when it cannot be scored (generation)."""
    fmt, key = item["format"], item.get("answer", {})
    if fmt == "generation":
        return None
    if answer is None or answer == "":
        return False  # "I don't know" counts as not matching
    if fmt == "mcq":
        return isinstance(answer, int) and answer == key.get("index")
    if fmt == "judgment":
        return answer == key.get("label")
    from .scoring import score_item
    return score_item(item, str(answer)).get("score", 0) >= 1


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def append_record(reviews_dir, record):
    reviews_dir = Path(reviews_dir)
    reviews_dir.mkdir(parents=True, exist_ok=True)
    record = dict(record, time=record.get("time") or _now())
    append_row(reviews_dir / f"{record['reviewer']}.jsonl", record)
    return record


def append_row(path, row):
    """Add one JSON line, on a line of its own even when a crash cut the last one off."""
    line = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
    with open(path, "a+b") as fh:
        if fh.seek(0, 2):
            fh.seek(-1, 2)
            line = line if fh.read(1) == b"\n" else b"\n" + line
        fh.write(line)


def read_rows(path, whole=lambda row: True):
    """The JSON objects in a file of one per line. A damaged one (a crash, a full disk, a merge conflict), or one that
    isn't ``whole``, is skipped with a warning, so it can't take the others down with it."""
    rows = []
    for number, line in enumerate(Path(path).read_text(encoding="utf-8", errors="replace").split("\n"), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            row = None
        if isinstance(row, dict) and whole(row):
            rows.append(row)
        else:
            print(f"warning: skipped a damaged line: {path}:{number}", file=sys.stderr, flush=True)
    return rows


def _whole_record(row):
    return all(isinstance(row.get(k), str) for k in ("type", "reviewer", "item_id", "item_hash", "time")) \
        and (row["type"] != "verdict" or row.get("verdict") in VERDICTS)


def load_records(reviews_dir=REVIEWS_DIR):
    return [row for file in sorted(Path(reviews_dir).glob("*.jsonl")) for row in read_rows(file, _whole_record)]


def merge_reviews(records):
    """{(item_id, item_hash): {reviewer: review}}, where a review joins the first blind answer and the latest verdict.

    An answer is a ``repeat`` when its reviewer had already seen a key of the item: they answered an earlier version,
    or an admin peeked at one. It is kept, but says nothing about how people do without the key.
    """
    merged, first_answered = defaultdict(dict), {}
    for rec in sorted(records, key=lambda r: r.get("time", "")):
        key = (rec["item_id"], rec["item_hash"])
        review = merged[key].setdefault(rec["reviewer"], {"reviewer": rec["reviewer"]})
        if rec["type"] == "blind" and "blind_answer" not in review:
            review.update(blind_answer=rec.get("answer"), blind_correct=rec.get("correct"), blind_time=rec["time"])
            if first_answered.setdefault((rec["reviewer"], rec["item_id"]), rec["item_hash"]) != rec["item_hash"] \
                    or rec.get("repeat"):
                review["repeat"] = True
        elif rec["type"] == "verdict":
            review.update(verdict=rec["verdict"], flags=rec.get("flags", []), comment=rec.get("comment", ""),
                          suggested_answer=rec.get("suggested_answer", ""), verdict_time=rec["time"])
    return merged


def truly_blind(review):
    """Whether a review's blind answer can be scored as a person's who hadn't seen the key."""
    return review.get("blind_correct") is not None and not review.get("repeat")


def authors_of(item):
    """Reviewer names whose reviews of ``item`` don't count: its author, and its source dataset's authors."""
    from .weights import source_authors
    md = item.get("metadata", {})
    names = set(source_authors().get(md.get("source"), ()))
    if md.get("author"):
        names.add(reviewer_slug(md["author"]))
    return names


def item_status(item, reviews):
    """Status summary for one item given ``{reviewer: review}`` for its current version."""
    if not reviews:
        retired = item.get("metadata", {}).get("status") == "retired"
        return {"status": "retired" if retired else "unreviewed", "verdicts": 0, "agree": 0, "human_accuracy": None,
                "flags": [], "reviewers": []}
    authors = authors_of(item)
    all_flags = {f for r in reviews.values() for f in r.get("flags", [])}
    reviews = {name: r for name, r in reviews.items() if name not in authors}
    names, reviews = sorted(reviews), list(reviews.values())
    verdicts = [r["verdict"] for r in reviews if r.get("verdict")]
    agree = verdicts.count("correct")
    blind = [r["blind_correct"] for r in reviews if truly_blind(r)]
    outdated = sum("outdated" in r.get("flags", []) for r in reviews if r.get("verdict"))
    if item.get("metadata", {}).get("status") == "retired":
        status = "retired"
    elif len(verdicts) >= 2 and 2 * outdated >= len(verdicts):
        status = "outdated"
    elif len(verdicts) >= 2 and agree >= max(2, math.ceil(2 * len(verdicts) / 3)):
        status = "validated"
    elif "wrong" in verdicts or (len(verdicts) >= 2 and agree < math.ceil(2 * len(verdicts) / 3)):
        status = "disputed"
    elif verdicts:
        status = "in_review"
    else:
        status = "unreviewed"
    flags = sorted(all_flags)  # authors' flags included: they may know an item has aged
    return {"status": status, "verdicts": len(verdicts), "agree": agree,
            "human_accuracy": sum(blind) / len(blind) if blind else None, "flags": flags,
            "reviewers": names}


def statuses(items, reviews_dir=REVIEWS_DIR, records=None):
    """{item_id: status summary} for every item, against the reviews of its current content."""
    merged = merge_reviews(load_records(reviews_dir) if records is None else records)
    reviewed = {item_id for item_id, _ in merged}  # only these need the slow content hash
    return {it["id"]: item_status(it, merged.get((it["id"], content_hash(it)), {}) if it["id"] in reviewed else {})
            for it in items}
