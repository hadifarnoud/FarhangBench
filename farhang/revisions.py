"""Every version of every item the review server has seen, so admins can tell what an edit changed.

Editing an item changes its content hash, which resets its reviews. ``<state>/revisions.jsonl`` keeps one row per
(item, hash), written the first time the server's index sees that version: ``{item_id, hash, first_seen, item}``.
"""

import json
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

from .validation import UNHASHED_METADATA


class Revisions:
    """Append-only, in memory when there's no state directory. A version already on file is never written again,
    across restarts too."""

    def __init__(self, path=None):
        self.path = Path(path) if path else None
        self._lock = threading.Lock()
        self._rows = {}  # item_id -> {hash: row}, oldest first
        self._cut_off = False  # the file ends mid-line, so the next append has to start a new one
        if self.path and self.path.is_file():
            text = self.path.read_text(encoding="utf-8", errors="replace")
            self._cut_off = bool(text) and not text.endswith("\n")
            for line in text.split("\n"):  # not splitlines(): prompts may hold U+2028, which JSON leaves as is
                try:
                    row = json.loads(line)
                    self._rows.setdefault(row["item_id"], {}).setdefault(row["hash"], row)
                except (ValueError, KeyError, TypeError):
                    continue  # blank, or cut off by a crash mid-write

    def record(self, items, hashes):
        """Add the versions in ``items`` ({id: item}, with ``hashes`` {id: content hash}) not yet on file."""
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self._lock:
            new = [{"item_id": item_id, "hash": hashes[item_id], "first_seen": now,
                    "item": {k: v for k, v in item.items() if k != "_source"}}
                   for item_id, item in items.items() if hashes[item_id] not in self._rows.get(item_id, ())]
            if new and self.path:
                try:
                    self.path.parent.mkdir(parents=True, exist_ok=True)
                    with open(self.path, "a", encoding="utf-8") as fh:
                        fh.write(("\n" if self._cut_off else "")
                                 + "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in new))
                    self._cut_off = False
                except OSError as exc:  # reviewing goes on; the next rebuild tries again
                    print(f"warning: cannot write {self.path}: {exc}", file=sys.stderr, flush=True)
                    return
            for row in new:
                self._rows.setdefault(row["item_id"], {})[row["hash"]] = row

    def of(self, item_id):
        """The rows for one item, in the order the versions were first seen."""
        with self._lock:
            return list(self._rows.get(item_id, {}).values())

    def item(self, item_id, item_hash):
        """The item as it was at ``item_hash``, or None if that version was never recorded."""
        with self._lock:
            row = self._rows.get(item_id, {}).get(item_hash)
        return row["item"] if row else None


def diff(old, new):
    """``[{field, before, after}]`` for what a reviewer judges; metadata is compared key by key."""
    def flat(item):
        out = {k: v for k, v in item.items() if k != "metadata" and not k.startswith("_")}
        out.update((f"metadata.{k}", v) for k, v in item.get("metadata", {}).items() if k not in UNHASHED_METADATA)
        return out

    before, after = flat(old), flat(new)
    return [{"field": key, "before": before.get(key), "after": after.get(key)}
            for key in dict.fromkeys([*before, *after]) if before.get(key) != after.get(key)]
