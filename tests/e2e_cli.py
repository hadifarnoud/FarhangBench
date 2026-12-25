"""End-to-end check of ``farhang report`` and ``farhang validate``: ``python3 tests/e2e_cli.py``.

- Rendering the two committed runs again has to give the scores and confidence intervals published with them in
  results/*/scores.csv, which an earlier version of the code computed one random draw at a time.
- ``validate`` has to refuse an item broken in each way the schema can express, and accept it unbroken.
"""

import csv
import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BREAKS = [  # (what to change in a valid multiple-choice item, what validate must say)
    ({"prompt": None}, "'prompt' is a required property"), ({"prompt": 5}, "5 is not of type 'string'"),
    ({"prompt": ""}, "'' is too short"), ({"id": "nonsense"}, "'nonsense' does not match"),
    ({"lang": "de"}, "'de' is not one of"), ({"extra": 1}, "Additional properties are not allowed ('extra' was"),
    ({"options": ["a"]}, "['a'] is too short"), ({"options": list("abcdef")}, "is too long"),
    ({"options": ["a", 2]}, "options/1: 2 is not of type 'string'"), ({"answer": {}}, "'index' is a required property"),
    ({"answer": {"index": -1}}, "-1 is less than the minimum of 0"),
    ({"answer": {"index": float("inf")}}, "inf is not of type 'integer'"),
    ({"format": "generation", "rubric": [{"id": "a", "description": "b", "weight": 0}]}, "less than or equal to the minimum"),
    ({"metadata": {"category": "c", "status": "draft", "human_agreement": 2}}, "2 is greater than the maximum of 1"),
]


def farhang(*args):
    return subprocess.run([sys.executable, "-m", "farhang", *map(str, args)], cwd=ROOT, capture_output=True, text=True,
                          encoding="utf-8")


def scores(path):
    with open(path, encoding="utf-8-sig", newline="") as fh:
        return {tuple(row[k] for k in ("scope", "level", "track", "task", "source")):
                tuple(row[k] for k in ("items", "score", "ci_low", "ci_high")) for row in csv.DictReader(fh)}


def main():
    failures = []

    def check(ok, text):
        print(f"  {'ok  ' if ok else 'FAIL'}  {text}")
        failures.extend([] if ok else [text])

    with tempfile.TemporaryDirectory() as tmp:
        for run in sorted((ROOT / "results").iterdir()):
            done = farhang("report", run / "results.jsonl", "--out-dir", Path(tmp) / run.name)
            check(done.returncode == 0, f"report {run.name} {done.stderr[-200:] if done.returncode else ''}")
            published, now = scores(run / "scores.csv"), scores(Path(tmp) / run.name / "scores.csv")
            # Reviews made since move items between scopes, so only rows that still cover as many items can be compared.
            same = [k for k in published if k in now and now[k][0] == published[k][0]]
            wrong = [(k, published[k], now[k]) for k in same if now[k] != published[k]]
            intervals = sum(bool(published[k][2]) for k in same)
            check(intervals >= 10 and not wrong, f"{len(same)} scores and {intervals} intervals as published {wrong or ''}")

        file = Path(tmp) / "data" / "item.jsonl"
        file.parent.mkdir()
        valid = {"id": "L1-0001", "track": "L", "task": "L1_grammar_usage", "format": "mcq", "lang": "fa", "prompt": "؟",
                 "options": ["a", "b"], "answer": {"index": 0}, "metadata": {"category": "c", "status": "draft"}}
        for change, message in [({}, "1 items, 0 errors"), *BREAKS]:
            item = {k: v for k, v in {**valid, **change}.items() if v is not None}
            file.write_text(json.dumps(item) + "\n", encoding="utf-8")
            done = farhang("validate", file.parent)
            check(message in done.stdout and done.returncode == bool(change), f"validate: {message}"
                  + ("" if message in done.stdout else f" not in {done.stdout[-300:]}{done.stderr[-300:]}"))
    print(f"\n{'FAIL' if failures else 'PASS'}: {len(failures)} failed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
