"""One property for every bug this repository has fixed.

A property states what the fix guarantees for *any* input, and runs on many generated ones. Inputs come from a seeded
``random.Random``, so runs are repeatable and need nothing outside the standard library; a failure names its seed.
``python3 tests/bug_mutants.py`` lists the bugs, puts each one back and checks that its property fails.
"""

import base64
import csv
import functools
import http.client
import io
import json
import random
import re
import shutil
import socket
import tempfile
import threading
import unittest
import urllib.error
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from farhang import accounts, auth, browse, cli, external, models, normalize, review, sessions
from farhang.data import load_items
from farhang.prompts import LETTERS, build_prompt, seeded_shift
from farhang.report import headline, split
from farhang.revisions import Revisions
from farhang.runner import run_item
from farhang.scoring import extract_choice, score_item
from farhang.validation import FLAGS, VERDICTS, content_hash, item_status, merge_reviews
from farhang.weights import Weights

WORDS = "باران دریا کوه درخت سنگ آسمان خورشید ستاره پرنده رود دشت جنگل ابر برگ خاک آتش سایه چراغ پنجره دیوار".split()
LINE_BREAKS = "\u2028\u2029\x85\x0b\x0c\r"  # str.splitlines() breaks on all of these; JSON leaves some unescaped


def prop(*fixes, n=40):
    """Run the test ``n`` times, each with its own seeded generator. ``fixes`` are the commits that fixed the bug."""
    def wrap(fn):
        @functools.wraps(fn)
        def run(self):
            for seed in range(n):
                try:
                    fn(self, random.Random(seed))
                except Exception as exc:
                    raise AssertionError(f"seed {seed} (fixed in {', '.join(fixes)}): {type(exc).__name__}: {exc}") from exc
        run.fixes = fixes
        return run
    return wrap


def phrase(rng, k=5):
    return " ".join(rng.sample(WORDS, k))


def make_item(rng, number, fmt=None, source=None, task="L1_grammar_usage"):
    fmt = fmt or rng.choice(["mcq", "judgment", "short_answer"])
    item = {"id": f"x-{source}-{number}" if source else f"{task[:2]}-{number:04d}", "track": task[0], "task": task,
            "format": fmt, "lang": "fa", "prompt": f"{phrase(rng)} {number}؟",
            "metadata": {"category": "c", "status": "imported" if source else "draft"}}
    if source:
        item["metadata"]["source"] = source
    if fmt == "mcq":
        item.update(options=rng.sample(WORDS, 4), answer={"index": rng.randrange(4)})
    elif fmt == "judgment":
        item.update(labels=["درست", "نادرست"], answer={"label": rng.choice(["درست", "نادرست"])})
    else:
        item.update(answer={"accept": [phrase(rng, 2)]})
    return item


def write_jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


class Clock:
    """Stands in for ``time`` and ``datetime`` in one module, moved by hand."""

    def __init__(self, start=1_790_000_000.0):
        self.t = start
        clock = self

        class FakeDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.fromtimestamp(clock.t, tz or timezone.utc)
        self.datetime = FakeDatetime

    def time(self):
        return self.t

    monotonic = time


class TempDirCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)

    def fresh_dir(self):
        return Path(tempfile.mkdtemp(dir=self.tmp))


# ---------------------------------------------------------------- scoring and prompts

class ScoringProperties(unittest.TestCase):
    @prop("a67baf0", n=300)
    def test_option_letter_is_read_through_any_markup(self, rng):
        n = rng.randint(2, 5)
        want = rng.randrange(n)
        closer = "".join(rng.choices(")].:*", k=rng.randint(1, 4)))
        reply = rng.choice(["", "(", "[", "*", "**", "**("]) + LETTERS[want] + closer
        reply += rng.choice(["", "\n\nزیرا درست است", " because it fits", " توضیح کوتاه"])
        self.assertEqual(extract_choice(reply, n), want, reply)

    @prop("ccfd103", n=60)
    def test_a_rejected_near_miss_never_scores(self, rng):
        words = rng.sample(WORDS, 7)
        at = rng.randrange(7)
        near = words[:at] + [words[at] + rng.choice("ابتسم")] + words[at + 1:]
        item = {"format": "verse", "metadata": {}, "answer": {"accept": [" ".join(words)], "reject": [" ".join(near)]}}
        joiner = rng.choice([" ", "\u200c"])
        self.assertEqual(score_item(item, joiner.join(near))["score"], 0.0)
        self.assertEqual(score_item(item, joiner.join(words))["score"], 1.0)

    @prop("2b7109e")
    def test_inflected_answer_counts_unless_a_reject_is_present(self, rng):
        verb, other, *rest = rng.sample(WORDS, 5)
        fake = SimpleNamespace(lemmatize=lambda w: f"{w[:-2]}#{w[:-2]}" if w.endswith("ند") else w)  # hazm's verb form
        item = {"format": "short_answer", "metadata": {}, "answer": {"accept": [verb + "ن"], "reject": [other]}}
        reply = rest + [verb + "ند"]
        rng.shuffle(reply)
        with mock.patch.object(normalize, "_LEMMATIZER", fake):
            self.assertEqual(score_item(item, " ".join(reply))["score"], 1.0)
            self.assertEqual(score_item(item, " ".join(reply + [other]))["score"], 0.0)

    @prop("92f6844", n=10)
    def test_single_pass_hides_where_the_key_is_stored(self, rng):
        seed, stored = rng.randrange(1000), rng.randrange(4)
        shown = Counter()
        for number in range(240):
            item = dict(make_item(rng, number, "mcq"), answer={"index": stored})
            record = run_item(models.OracleModel(), item, seed=seed)
            self.assertEqual(record["score"], 1.0)
            self.assertEqual(record["gold"][3:], item["options"][stored])
            _, gold = build_prompt(item, seeded_shift(item, seed))
            self.assertEqual(record["gold"][0], LETTERS[gold])
            shown[record["gold"][0]] += 1
        self.assertTrue(all(shown[letter] > 30 for letter in "ABCD"), shown)  # 60 expected at each position

    @prop("8a8823b")
    def test_a_pilot_gives_every_task_an_equal_budget(self, rng):
        tasks = rng.sample(sorted(cli.source_of.__globals__["TASKS"]), rng.randint(2, 6))
        items = [make_item(rng, k, "judgment", source=src, task=t) for t in tasks
                 for src in rng.sample("abc", rng.randint(1, 3)) for k in range(rng.choice([30, 300]))]
        budget = rng.randint(6, 20)
        got = Counter(i["task"] for i in cli._stratified_sample(items, budget * len(tasks), seed=0))
        for task in tasks:
            self.assertLessEqual(abs(got[task] - budget), 5, got)  # rounding, and at least two items per source

    @prop("c012c36", "e7a8f96")
    def test_only_validated_native_items_move_the_score(self, rng):
        def record(number, source=None):
            item = make_item(rng, number, "mcq", source=source, task=rng.choice(["L1_grammar_usage", "F3_food_customs"]))
            return dict(item, score=rng.choice([0.0, 0.5, 1.0]))
        native = [record(n) for n in range(20)]
        status = {r["id"]: rng.choice(["validated", "unreviewed", "disputed"]) for r in native}
        status[native[0]["id"]] = "validated"
        imported = [record(n, "percul") for n in range(rng.randint(1, 20))]
        status.update((r["id"], rng.choice(["validated", "unreviewed"])) for r in imported)
        validated = [r for r in native if status[r["id"]] == "validated"]
        core = split(native + imported, status, gated=set())["core"]
        self.assertEqual(headline(core, Weights.equal()), headline(validated, Weights.equal()))

    @prop("e7a8f96", n=200)
    def test_an_authors_own_reviews_never_count(self, rng):
        item = rng.choice([{"id": "L1-0001", "metadata": {"status": "draft", "author": "Hamidreza Saffari"}},
                           {"id": "x-isn-1", "metadata": {"status": "imported", "source": "isn"}}])

        def a_review():
            return {"verdict": rng.choice(VERDICTS), "blind_correct": rng.random() < .5,
                    "flags": rng.sample(sorted(FLAGS), rng.randint(0, 2))}
        others = {f"r{k}": a_review() for k in range(rng.randint(0, 4))}
        own = a_review()
        without, with_own = item_status(item, others), item_status(item, {**others, "hamidreza-saffari": own})
        self.assertEqual(with_own["flags"], sorted({*without["flags"], *own["flags"]}))  # still reported
        self.assertEqual(dict(with_own, flags=None), dict(without, flags=None))


# ---------------------------------------------------------------- model adapters

def http_error(code):
    return urllib.error.HTTPError("http://x", code, "no", {}, io.BytesIO())


def sse(chunks):
    return io.BytesIO("".join(f"data: {json.dumps(c)}\n\n" for c in chunks).encode() + b"data: [DONE]\n\n")


class ServerScript:
    """Replaces ``urlopen``: plays the replies in order (an exception is raised) and keeps the request bodies."""

    def __init__(self, replies):
        self.replies, self.bodies = list(replies), []

    def __call__(self, req, timeout=None):
        self.bodies.append(json.loads(req.data))
        reply = self.replies.pop(0)
        if callable(reply):
            reply = reply(self.bodies[-1])
        if isinstance(reply, Exception):
            raise reply
        return reply


class AdapterProperties(unittest.TestCase):
    def ask(self, model, script):
        with mock.patch("urllib.request.urlopen", script), mock.patch("time.sleep"):
            return model.complete("prompt")

    @prop("a67baf0", "00fcded", "8a5abd2", n=150)
    def test_transient_failures_are_retried_and_permanent_ones_are_not(self, rng):
        failures = [ConnectionResetError, lambda: http.client.RemoteDisconnected("bye"), TimeoutError,
                    lambda: http.client.IncompleteRead(b""), lambda: urllib.error.URLError("dns"),
                    *(functools.partial(http_error, code) for code in (408, 409, 429, 500, 502, 503)),
                    lambda: sse([{"choices": [{"delta": {"content": "half"}}]}, {"error": {"message": "stream failed"}}])]
        retries, broken = rng.randint(0, 3), rng.randint(0, 4)
        good = sse([{"choices": [{"delta": {"content": "B"}}]}])
        script = ServerScript([rng.choice(failures)() for _ in range(broken)] + [good])
        model = models.OpenAICompatibleModel("m", "http://x", stream=True, retries=retries)
        if broken <= retries:
            self.assertEqual(self.ask(model, script), "B")
        else:
            with self.assertRaises(Exception):
                self.ask(model, script)
        self.assertEqual(len(script.bodies), min(broken, retries) + 1)

        script = ServerScript([http_error(rng.choice([401, 403, 404])), good])
        with self.assertRaises(urllib.error.HTTPError):
            self.ask(model, script)
        self.assertEqual(len(script.bodies), 1)

    @prop("14bc1ea", "00fcded", n=100)
    def test_any_split_of_a_stream_joins_to_the_same_answer(self, rng):
        text, finish = phrase(rng, rng.randint(1, 9)), rng.choice(["stop", "length"])
        cuts = sorted(rng.choices(range(len(text) + 1), k=rng.randint(0, 6)))
        chunks = [{"choices": [{"delta": {"content": text[a:b]}}]} for a, b in zip([0, *cuts], [*cuts, len(text)])]
        chunks.insert(rng.randint(0, len(chunks)), {"choices": [{"delta": {"reasoning_content": "hmm"}}]})
        chunks.append({"choices": [{"delta": {}, "finish_reason": finish}]})
        body = b": keep-alive\n\nevent: message\n" + sse(chunks).getvalue()
        with mock.patch.dict("os.environ", {"DO_MODEL_ACCESS_KEY": "k"}, clear=True):
            model = models.make_model("do:m")
        script = ServerScript([io.BytesIO(body)])
        reply = self.ask(model, script)
        self.assertEqual((reply, reply.truncated), (text, finish == "length"))
        self.assertTrue(script.bodies[0]["stream"])  # DigitalOcean cuts other requests off after 300 s

    @prop("00fcded", n=20)
    def test_claude_says_how_an_answer_ended(self, rng):
        text, reason = phrase(rng), rng.choice(["end_turn", "stop_sequence", "max_tokens", "refusal"])
        reply = SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason=reason)
        model = object.__new__(models.AnthropicModel)  # without the SDK
        model.client = SimpleNamespace(messages=SimpleNamespace(create=lambda **kwargs: reply))
        model.model, model.effort, model.max_tokens = "m", None, 100
        answer = model.complete("prompt")
        self.assertEqual((answer, answer.truncated, answer.refused), (text, reason == "max_tokens", reason == "refusal"))

    @prop("00fcded")
    def test_digitalocean_key_comes_from_whichever_variable_is_set(self, rng):
        env = {k: rng.choice(["", "key-" + k]) for k in ("DO_MODEL_ACCESS_KEY", "FARHANGBENCH_DIGITALOCEAN_KEY")}
        want = next((v for v in env.values() if v), None)
        with mock.patch.dict("os.environ", env, clear=True):
            if want:
                self.assertEqual(models.make_model("do:m").api_key, want)
            else:
                self.assertRaises(ValueError, models.make_model, "do:m")

    @prop("ae42fb1", n=60)
    def test_dropping_stream_options_never_costs_a_retry(self, rng):
        retries = rng.randint(0, 3)
        code, broken = rng.choice([400, 422]), rng.randint(0, retries)

        def reject_options(body):
            return http_error(code) if "stream_options" in body else AssertionError("options were not sent")
        script = ServerScript([reject_options] + [http_error(503) for _ in range(broken)]
                              + [sse([{"choices": [{"delta": {"content": x}}]}]) for x in "AB"])
        model = models.OpenAICompatibleModel("m", "http://x", stream=True, retries=retries)
        self.assertEqual([self.ask(model, script), self.ask(model, script)], ["A", "B"])
        self.assertFalse(any("stream_options" in body for body in script.bodies[1:]))


# ---------------------------------------------------------------- long runs

class RunProperties(TempDirCase):
    """Through the command line, with only the report writing (tested elsewhere, and slow) left out."""

    def farhang(self, model, out, *args):
        with mock.patch.object(cli, "make_model", lambda *a, **k: model), mock.patch.object(cli, "summarize"), \
                mock.patch.object(cli, "markdown_report", return_value=""), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            cli.main(["run", "--model", "m", "--data", str(self.data), "--out", str(out), "--workers", "1", *args])

    def records(self, out):
        return [json.loads(line) for line in out.read_text(encoding="utf-8").split("\n") if line]

    def setUp(self):
        super().setUp()
        rng = random.Random(0)
        self.data = self.tmp / "data"
        self.items = [make_item(rng, n, source=rng.choice(["percul", "blend"])) for n in range(24)]
        write_jsonl(self.data / "items.jsonl", self.items)

    @prop("8a5abd2", n=12)
    def test_an_interrupted_run_loses_nothing_and_resumes_without_repeats(self, rng):
        out, stop, flaky = self.fresh_dir() / "r.jsonl", rng.randint(1, 23), set(rng.sample(range(24), 6))
        asked = []

        class Model(models.OracleModel):
            def __init__(self, broken):
                self.broken = broken

            def complete(self, prompt, item):
                if self.broken and len(asked) == stop:
                    raise KeyboardInterrupt
                asked.append(item["id"])
                if self.broken and len(asked) - 1 in flaky:
                    raise RuntimeError("server down")
                return super().complete(prompt, item)

        with self.assertRaises(KeyboardInterrupt):
            self.farhang(Model(broken=True), out)
        self.assertEqual([r["id"] for r in self.records(out)], asked)
        finished = {r["id"] for r in self.records(out) if not r["error"]}
        asked.clear()
        self.farhang(Model(broken=False), out, "--resume")
        self.assertEqual(sorted(r["id"] for r in self.records(out)), sorted(i["id"] for i in self.items))
        self.assertFalse(any(r["error"] for r in self.records(out)))
        self.assertFalse(finished & set(asked))

    @prop("ae42fb1", "28a0d56", n=30)
    def test_resume_never_mixes_budgets_or_samples(self, rng):
        def options():
            return {"--max-tokens": rng.choice(["100", "200"]), "--per-source": rng.choice([None, "5", "7"]),
                    "--seed": rng.choice(["0", "1"])}
        first, second = options(), options()
        if rng.random() < .3:
            second = dict(first)
        out = self.fresh_dir() / "r.jsonl"

        def flags(chosen):
            return [part for key, value in chosen.items() if value for part in (key, value)]
        self.farhang(models.OracleModel(), out, "--circular", *flags(first))
        before = out.read_bytes()
        same = first["--max-tokens"] == second["--max-tokens"] and first["--per-source"] == second["--per-source"] \
            and (first["--seed"] == second["--seed"] or not first["--per-source"])  # else the seed picks nothing here
        if same:
            self.farhang(models.OracleModel(), out, "--circular", "--resume", *flags(second))
            self.assertEqual(out.read_bytes(), before)
            return
        with self.assertRaises(SystemExit) as refused:
            self.farhang(models.OracleModel(), out, "--circular", "--resume", *flags(second))
        self.assertEqual(out.read_bytes(), before)
        if first["--max-tokens"] == second["--max-tokens"] and not first["--per-source"]:
            self.assertIn("predates sample tracking", str(refused.exception))


class SourceProperties(TempDirCase):
    @prop("36fd805", "32a0cbb", n=60)
    def test_khayyam_imports_every_row_or_names_the_missing_columns(self, rng):
        columns = ["ID", *external.KHAYYAM_COLUMNS, "Level"]
        rng.shuffle(columns)
        lost = rng.sample(external.KHAYYAM_COLUMNS, rng.choice([0, 0, 1, 2, 7]))
        rows = [{"ID": n, "Question Body": f"<p>{phrase(rng)}</p>", "Key": f"{rng.randint(1, 4)}.0", "Level": "متوسط",
                 "Course Title": "فارسی 3", "final_category_fa": "ادبیات فارسی",
                 **{f"Choice {k}": w for k, w in enumerate(rng.sample(WORDS, 4), 1)}} for n in range(5)]
        path = self.fresh_dir() / "k.csv"
        with open(path, "w", encoding="utf-8", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow([c + "_old" if c in lost else c for c in columns])
            writer.writerows([row[c] for c in columns] for row in rows)
        listing = json.dumps({"sha": "s", "siblings": [{"rfilename": "k.csv"}]}).encode()
        with mock.patch.dict("os.environ", {"HF_TOKEN": "t"}), mock.patch.object(external, "_hf", lambda *a: path), \
                mock.patch.object(external.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(listing)):
            if not lost:
                items = external.load_khayyam()
                self.assertEqual([i["answer"]["index"] + 1 for i in items], [int(float(r["Key"])) for r in rows])
                return
            with self.assertRaises(RuntimeError) as refused:
                external.load_khayyam()
        for column in lost:
            self.assertIn(column, str(refused.exception))

    @prop("6435dc7", n=40)
    def test_one_record_per_line_survives_any_text(self, rng):
        def text():
            return "".join(rng.choices(LINE_BREAKS + "ab ی\n", k=8))
        folder = self.fresh_dir()
        # Item versions, with the file cut off mid-write by a crash.
        items = {f"L1-{n:04d}": dict(make_item(rng, n), prompt=text()) for n in range(5)}
        hashes = {k: content_hash(v) for k, v in items.items()}
        path = folder / "revisions.jsonl"
        Revisions(path).record(items, hashes)
        path.write_bytes(path.read_bytes()[:-rng.randint(1, 200)])
        Revisions(path).record(items, hashes)
        kept = Revisions(path)
        self.assertEqual({k: kept.item(k, hashes[k]) for k in items}, items)
        # The audit log, whose details hold display names.
        log, names = accounts.AuditLog(folder / "audit.jsonl"), [text() for _ in range(4)]
        for name in names:
            log.record("admin", "rename", "x", name)
        self.assertEqual([r["detail"] for r in log.query()["rows"]], names[::-1])
        # The data browser, which rewrites one line of a file.
        write_jsonl(folder / "data" / "seed" / "track_l_x.jsonl", items.values())
        edited = dict(rng.choice(list(items.values())), prompt="نو")
        self.assertEqual(browse.save_item(folder / "data", edited), [])
        after = {i["id"]: i["prompt"] for i in load_items(folder / "data" / "seed")}
        self.assertEqual(after, {**{k: v["prompt"] for k, v in items.items()}, edited["id"]: "نو"})


# ---------------------------------------------------------------- what reviewers can see and record

class StoreProperties(TempDirCase):
    def store(self, rng, count=6, **kwargs):
        folder = self.fresh_dir()
        items = [make_item(rng, n, **kwargs) for n in range(1, count + 1)]
        write_jsonl(folder / "data" / "seed" / "items.jsonl", items)
        return review.ReviewStore(folder / "data", folder / "validation", peeks=review.Peeks()), items

    def history(self, rng, items):
        """Random reviews by three people, some of an older version of the item."""
        rows = []
        for n in range(30):
            item = rng.choice(items)
            rows.append({"type": rng.choice(["blind", "verdict"]), "reviewer": rng.choice(["ali", "sara", "reza"]),
                         "item_id": item["id"], "time": f"2026-01-01T00:00:{n:02d}Z",
                         "item_hash": rng.choice([content_hash(item)] * 3 + ["0ld"])})
        return rows

    def say(self, rng, rows):
        """Fill in what each person answered, judged and commented."""
        for row in rows:
            row.update({"answer": rng.randrange(4), "correct": rng.random() < .5} if row["type"] == "blind" else
                       {"verdict": rng.choice(VERDICTS), "flags": rng.sample(sorted(FLAGS), rng.randint(0, 2)),
                        "comment": f"secret-{rng.random()}", "suggested_answer": f"secret-{rng.random()}"})
        return rows

    def save(self, store, rows):
        for who in {r["reviewer"] for r in rows}:
            write_jsonl(store.reviews_dir / f"{who}.jsonl", [r for r in rows if r["reviewer"] == who])

    @prop("615e2ab", "52c50a1")
    def test_the_activity_feed_says_nothing_about_items_the_admin_has_not_seen(self, rng):
        """Whatever others said about an unseen item, the admin's feed is the same: not even a verdict shows."""
        store, items = self.store(rng)
        rows = self.say(rng, self.history(rng, items))
        self.save(store, rows)
        current = {i["id"]: content_hash(i) for i in items}
        peeked = rng.choice(items)["id"]
        store.peeks.add("boss", f"{peeked}@{current[peeked]}")
        before = review._activity_rows(store, "boss")
        unseen = [r for r in rows if r["item_hash"] == current[r["item_id"]] and r["item_id"] != peeked]
        self.say(rng, unseen)
        self.save(store, rows)
        self.assertEqual(review._activity_rows(store, "boss"), before)
        self.assertEqual(sum("hidden" in r for r in before), len(unseen))

    @prop("5604d7b", "#15")
    def test_the_progress_shows_comments_to_admins_who_have_seen_the_item(self, rng):
        store, items = self.store(rng)
        rows = self.say(rng, self.history(rng, items))
        self.save(store, rows)
        self.assertNotIn("secret-", json.dumps(store.progress(admin=False, viewer="ali")))
        current = {i["id"]: content_hash(i) for i in items}
        peeked = rng.choice(items)["id"]
        store.peeks.add("boss", f"{peeked}@{current[peeked]}")
        for problem in store.progress(admin=True, viewer="boss")["problems"]:
            self.assertEqual("comments" in problem, problem["id"] == peeked)
            self.assertEqual("secret-" in json.dumps(problem), problem["id"] == peeked and any(
                r["type"] == "verdict" and (r["item_id"], r["item_hash"]) == (peeked, current[peeked]) for r in rows))

    @prop("#15", n=20)
    def test_nothing_shown_before_the_answer_hints_at_it(self, rng):
        """Imported ids can name the answer (x-ffe_hallu-fake-001), and so can their order and an image's source."""
        folder, items = self.fresh_dir(), []
        for number in range(24):
            kind = "fake" if number < 12 else "real"
            items.append(dict(make_item(rng, number, source="quiz"), id=f"x-quiz-{kind}-{number:03d}", images=[
                {"path": "data/images/met/1.jpg", "license": "CC0", "source_url": f"https://museum/{kind}", "credit": kind}]))
        write_jsonl(folder / "data" / "derived" / "items.jsonl", items)
        store = review.ReviewStore(folder / "data", folder / "validation", peeks=review.Peeks())
        self.save(store, self.say(rng, self.history(rng, items)))
        shown = [row["id"] for row in store.listing("boss")]
        everything = [store.listing("boss"), store.progress(True, "boss"), review._item_rows(store, "boss"),
                      review._activity_rows(store, "boss"), [store.item("boss", i) for i in shown]]
        self.assertIsNone(re.search("fake|real|museum", json.dumps(everything)))
        kinds = [store.real_id(i).split("-")[2] for i in shown]
        self.assertNotIn(kinds, (sorted(kinds), sorted(kinds, reverse=True)))
        # The shown id works everywhere, the files keep the real one, and the source appears with the key.
        pick = rng.choice(shown)
        key = store.record_blind("boss", pick, None, store.item("boss", pick)["version"])
        saved, = [r for r in store.reviews().records if r["reviewer"] == "boss"]
        self.assertEqual(saved["item_id"], store.real_id(pick))
        self.assertIn("museum", key["images"][0]["source_url"])

    @prop("#15", n=100)
    def test_only_a_first_look_counts_as_a_human_answer(self, rng):
        """Whoever answered an earlier version has seen a key, so a new answer after an edit is not blind."""
        item = make_item(rng, 1, "mcq")
        now, first, records = content_hash(item), {}, []
        for second in range(rng.randint(1, 12)):
            record = {"type": "blind", "reviewer": rng.choice(["ali", "sara", "reza"]), "item_id": item["id"],
                      "item_hash": rng.choice([now, "0ld"]), "answer": 0, "correct": rng.random() < .5,
                      "time": f"2026-01-01T00:00:{second:02d}Z"}
            records.append(record)
            first.setdefault(record["reviewer"], record)
        blind = [r["correct"] for r in first.values() if r["item_hash"] == now]
        reviews = merge_reviews(records).get((item["id"], now), {})
        self.assertEqual(item_status(item, reviews)["human_accuracy"], sum(blind) / len(blind) if blind else None)

    @prop("#15", n=10)
    def test_a_peek_at_an_older_version_spoils_the_next_answer(self, rng):
        store, items = self.store(rng, fmt="mcq")
        item = rng.choice(items)
        store.peeks.add("boss", f"{item['id']}@{content_hash(item)}")
        write_jsonl(store.data_dir / "seed" / "items.jsonl", [dict(item, prompt="ویرایش")])
        for who in ("boss", "ali"):
            store.record_blind(who, item["id"], 0, store.item(who, item["id"])["version"])
        blind = sum(r["blind_answers"] for r in store.progress()["rows"])
        self.assertEqual(blind, 1)  # ali's

    @prop("#15")
    def test_a_damaged_line_costs_only_itself(self, rng):
        junk = ["<<<<<<< HEAD", "{", "5", "[]", "null", '{"type": "blind"}', '{"type": "verdict", "reviewer": "ali", '
                '"item_id": "x", "item_hash": "y", "time": "z", "verdict": "maybe"}', "\x00\x00"]
        store, items = self.store(rng)
        rows = self.say(rng, [dict(r, reviewer="ali") for r in self.history(rng, items)])
        lines = [json.dumps(r, ensure_ascii=False) for r in rows]
        for _ in range(rng.randint(1, 4)):
            lines.insert(rng.randint(0, len(lines)), rng.choice(junk))
        path = store.reviews_dir / "ali.jsonl"
        path.parent.mkdir()
        path.write_text("\n".join(lines) + "\n" + rng.choice(["", '{"type": "ver']), encoding="utf-8")  # cut off
        log = accounts.AuditLog(store.reviews_dir / "audit")
        log.path.write_text(rng.choice(junk[:5]), encoding="utf-8")
        with redirect_stderr(io.StringIO()) as warnings:
            log.record("admin", "add", "x")
            self.assertEqual([r["action"] for r in log.query()["rows"]], ["add"])
            self.assertEqual(store.reviews().records, rows)
            store._append({"type": "blind", "reviewer": "ali", "item_id": items[0]["id"], "item_hash": "h", "answer": None})
            self.assertEqual(store.reviews().records[:-1], rows)
            self.assertEqual(store.reviews().records[-1]["item_hash"], "h")
        self.assertIn("damaged", warnings.getvalue())

    @prop("fbbda7c", n=10)
    def test_reviewers_see_the_key_anywhere_and_store_what_they_picked(self, rng):
        store, items = self.store(rng, count=2, fmt="mcq")
        stored_at, shown_at = items[0]["answer"]["index"], Counter()
        for number in range(60):
            view = store.item(f"r{number}", items[0]["id"])
            self.assertEqual(sorted(view["options"]), sorted(items[0]["options"]))
            shown_at[view["options"].index(items[0]["options"][stored_at])] += 1
        self.assertTrue(all(shown_at[k] >= 4 for k in range(4)), shown_at)  # 15 expected at each position
        who, item, pick = f"r{rng.randrange(60)}", rng.choice(items), rng.randrange(4)
        view = store.item(who, item["id"])
        key = store.record_blind(who, item["id"], pick, view["version"])
        saved = store.reviews().records[-1]
        self.assertEqual(item["options"][saved["answer"]], view["options"][pick])
        self.assertEqual(saved["correct"], saved["answer"] == item["answer"]["index"])
        self.assertEqual((key["review"]["blind_answer"], view["options"][key["answer"]["index"]]),
                         (pick, item["options"][item["answer"]["index"]]))

    @prop("7e3b5fa", n=60)
    def test_an_answer_to_any_other_version_is_refused(self, rng):
        store, items = self.store(rng)
        item, other = rng.sample(items, 2)
        old = store.item("ali", item["id"])["version"]
        edited = [dict(i, prompt=i["prompt"] + " ویرایش") if i is item else i for i in items]
        write_jsonl(store.data_dir / "seed" / "items.jsonl", edited)
        wrong = rng.choice([None, "", old, store.item("ali", other["id"])["version"], content_hash(item)])
        answer = rng.choice([None, 0, "متن"]) if item["format"] != "mcq" else rng.choice([None, 0])
        with self.assertRaises(review.StaleItem):
            store.record_blind("ali", item["id"], answer, wrong)
        self.assertEqual(store.reviews().records, [])
        store.record_blind("ali", item["id"], answer, store.item("ali", item["id"])["version"])
        self.assertEqual(len(store.reviews().records), 1)

    @prop("91b07d3", n=15)
    def test_cached_answers_match_a_store_that_just_started(self, rng):
        store, items = self.store(rng, count=8)
        path = store.data_dir / "seed" / "items.jsonl"
        for step in range(6):
            who, action = rng.choice(["ali", "sara"]), rng.choice(["edit", "drop", "blind", "verdict", "outside", "peek"])
            item = rng.choice(items)
            if action == "edit":
                items[items.index(item)] = dict(item, prompt=f"{item['prompt']} {step}")
                write_jsonl(path, items)
            elif action == "drop" and len(items) > 3:
                items.remove(item)
                write_jsonl(path, items)
            elif action == "outside":  # someone copies a review file in
                with open(store.reviews_dir / "reza.jsonl" if store.reviews_dir.is_dir() else path, "a", encoding="utf-8") as fh:
                    fh.write("" if fh.name.endswith("items.jsonl") else json.dumps(
                        {"type": "verdict", "reviewer": "reza", "item_id": item["id"], "item_hash": content_hash(item),
                         "verdict": "wrong", "flags": ["ambiguous"], "time": f"2026-01-0{step + 1}T00:00:00Z"}) + "\n")
            elif action == "peek":
                store.peeks.add("reza", f"{item['id']}@{content_hash(item)}")
            elif action in ("blind", "verdict"):
                store.record_blind(who, item["id"], None, store.item(who, item["id"])["version"])
                if action == "verdict":
                    store.record_verdict(who, item["id"], rng.choice(VERDICTS), rng.sample(sorted(FLAGS), 1))
            views = [(review.ReviewStore.progress, admin) for admin in rng.sample([True, False], 2)]
            views += [(view, name) for name in rng.sample(["ali", "sara", "reza"], 3)
                      for view in (review.ReviewStore.listing, review._item_rows, review._activity_rows)]
            for view, who in views:  # a new store for each, so it can't have kept another person's view
                fresh = review.ReviewStore(store.data_dir, store.reviews_dir, peeks=store.peeks)
                self.assertEqual(view(store, who), view(fresh, who), (view.__name__, who))


# ---------------------------------------------------------------- accounts and sign-in

cheap_hash = functools.partial(auth.hash_password, iterations=1)  # real hashes, without the deliberate slowness


class SignInProperties(TempDirCase):
    @prop("4120403", "5c67a3e", n=60)
    def test_admins_from_the_environment_load_exactly_or_stop_startup(self, rng):
        people = {f"user{n}": f"pass-{rng.random()}" for n in range(rng.randint(1, 4))}
        with mock.patch.object(auth, "hash_password", cheap_hash):
            entries = [rng.choice([auth.user_line, auth.env_user_line])(n, p) for n, p in people.items()]
        joined = rng.choice([",", "\n", " , ", ",\n"]).join(entries)
        with mock.patch.dict("os.environ", {"FARHANG_ADMINS": joined}):
            loaded = auth.env_users()
        self.assertEqual(set(loaded), set(people))
        for name, password in people.items():
            self.assertTrue(auth.verify_password(password, loaded[name]))
        # A platform that interpolates variables eats "$" and maybe the word after it.
        with mock.patch.object(auth, "hash_password", cheap_hash):
            raw = auth.user_line("hadi", "pass-hadi-123")
        eaten = {m.start() for m in rng.sample(list(re.finditer(r"\$", raw)), rng.randint(1, 3))}
        pattern = rng.choice([r"\$", r"\$\w*"])
        mangled = re.sub(pattern, lambda m: "" if m.start() in eaten else m.group(), raw)
        with mock.patch.dict("os.environ", {"FARHANG_ADMINS": rng.choice([mangled, joined + "," + mangled])}):
            self.assertRaises(ValueError, auth.env_users)

    @prop("4120403", n=20)
    def test_only_a_missing_users_file_is_ignored(self, rng):
        error = rng.choice([FileNotFoundError, PermissionError, IsADirectoryError, OSError])
        env_admins = rng.random() < .6
        line = "hadi:" + cheap_hash("pass-hadi-123") if env_admins else ""
        people = accounts.Accounts(None, self.tmp / "users")
        with mock.patch.dict("os.environ", {"FARHANG_ADMINS": line}), \
                mock.patch.object(auth.Users, "_load", side_effect=error("users")):
            if env_admins and error is FileNotFoundError:
                people.check_startup()
            else:
                self.assertRaises(accounts.AccountError, people.check_startup)

    @prop("f6d8987", n=60)
    def test_every_failed_sign_in_does_the_same_work(self, rng):
        """An unknown or disabled name must cost one full password check, or timing tells which names exist."""
        people = self.accounts(rng)
        name = rng.choice(["ali", "off", "nobody", "admin", ""])
        checks = []
        with mock.patch.object(accounts, "verify_password", lambda p, encoded: checks.append(encoded)):
            header = "Basic " + base64.b64encode(f"{name}:wrong".encode()).decode()
            failed = rng.choice([lambda: people.verify_credentials(name, "wrong"), lambda: people.authenticate(header)])()
        self.assertIsNone(failed)
        self.assertEqual(len(checks), 1)
        if name in ("off", "nobody", ""):
            self.assertEqual(int(checks[0].split("$")[1]), auth.ITERATIONS)

    def accounts(self, rng):
        folder = self.fresh_dir()
        (folder / "users").write_text("admin:" + cheap_hash("admin-pass-1") + "\n", encoding="utf-8")
        users = {n: {"hash": cheap_hash(f"{n}-pass-123"), "role": "reviewer", "disabled": n == "off"} for n in ("ali", "off")}
        (folder / "accounts.json").write_text(json.dumps({"users": users}), encoding="utf-8")
        return accounts.Accounts(folder / "accounts.json", folder / "users")

    @prop("f6d8987", n=60)
    def test_must_change_takes_a_boolean_and_nothing_else(self, rng):
        value = rng.choice([True, False, "true", "false", None, 0, 1, "", "no", "False", [], {}, [False], 0.0])
        people = self.accounts(rng)
        with mock.patch.object(accounts, "hash_password", cheap_hash):
            if isinstance(value, bool) or value in (None, "true", "false"):
                people.add("new", "reviewer", "admin", password="chosen-pass-1", must_change=value)
                self.assertIs(people.info("new")["must_change"], value not in (False, "false"))
            else:
                self.assertRaises(accounts.AccountError, people.add, "new", "reviewer", "admin",
                                  password="chosen-pass-1", must_change=value)
                self.assertIsNone(people.info("new"))

    @prop("52c50a1", n=2)
    def test_the_cache_of_checked_credentials_stays_bounded(self, rng):
        people, valid = self.accounts(rng), base64.b64encode(b"ali:ali-pass-123").decode()
        for number in range(1500):  # base64 ignores stray characters, so one login has endless spellings
            self.assertTrue(people.authenticate(f"Basic {valid}{'!' * number}"))
            self.assertLessEqual(len(people._verified), 1001)

    @prop("47b42d1", "04acde1", "52c50a1", n=25)
    def test_the_sign_in_limits_match_their_definition(self, rng):
        """Against a plain list of failures: 5 per (name, IP), 30 per IP and 100 per name in 15 minutes, a success
        clears only its own (name, IP), and a name is audited at most once a minute."""
        limiter, clock, failures, audited = review._LoginAttempts(), Clock(), [], {}
        names, ips = ["admin"] * 3 + ["ali"], [f"10.0.0.{n}" for n in range(rng.choice([1, 8, 40]))]
        with mock.patch.object(review, "time", clock):
            for _ in range(260):
                clock.t += rng.choice([0, 1, 5, 5, 200 if rng.random() < .1 else 2])
                name, ip = rng.choice(names), rng.choice(ips)
                recent = [f for f in failures if clock.t - f[0] < 900]
                pair = sum(f[1:3] == (name, ip) and not f[3]["cleared"] for f in recent)
                blocked = pair >= 5 or sum(f[2] == ip for f in recent) >= 30 or sum(f[1] == name for f in recent) >= 100
                self.assertEqual(limiter.start(name, ip) > 0, blocked)
                if blocked:
                    continue
                if rng.random() < .1:
                    limiter.success(name, ip)
                    for f in failures:
                        f[3]["cleared"] |= f[1:3] == (name, ip)
                    continue
                failures.append((clock.t, name, ip, {"cleared": False}))
                due = clock.t - audited.get(name, 0) >= 60
                self.assertEqual(limiter.failure(name), due)
                if due:
                    audited[name] = clock.t

    @prop("04acde1", n=5)
    def test_a_spray_of_names_and_addresses_cannot_fill_memory(self, rng):
        limiter = review._LoginAttempts()
        with mock.patch.object(review._LoginAttempts, "MAX_KEYS", 20):
            for number in range(200):
                name = f"n{rng.random()}"
                limiter.start(name, f"ip{rng.random()}")
                limiter.failure(name)
                sizes = [len(d) for d in (limiter._by_name, limiter._by_ip, limiter._by_name_ip, limiter._audited)]
                self.assertLessEqual(max(sizes), 21)

    @prop("04acde1", n=60)
    def test_the_client_address_is_the_one_our_proxy_saw(self, rng):
        def address():
            return ".".join(str(rng.randrange(256)) for _ in range(4))
        forged, real = [address() for _ in range(rng.randint(0, 3))], address()
        handler = review.make_handler(None)
        header = rng.choice([",", ", "]).join([*forged, real])
        request = SimpleNamespace(headers={"X-Forwarded-For": header}, client_address=("127.0.0.1", 1))
        self.assertEqual(handler._client_ip(request), real)


class SessionProperties(unittest.TestCase):
    @prop("361d0c8", "52c50a1", "f6d8987", n=40)
    def test_sessions_last_while_used_and_never_past_thirty_days(self, rng):
        clock, day = Clock(), 86400
        gap = rng.choice([lambda: rng.uniform(60, 3500), lambda: rng.uniform(0, 5 * day), lambda: rng.uniform(0, 16 * day)])
        with mock.patch.object(sessions, "datetime", clock.datetime):
            store = sessions.Sessions()
            start, token = clock.t, store.create("ali")
            expires, = [s["expires"] for s in store._sessions.values()]
            for _ in range(1200):
                wait = gap()
                clock.t += wait
                session, age = store.get(token), clock.t - start
                if wait >= 14 * day or age >= 30 * day:
                    self.assertIsNone(session, f"{wait / day:.1f} days idle, {age / day:.1f} days old")
                    return
                if wait < 14 * day - 3700:  # renewal may lag by up to an hour
                    self.assertIsNotNone(session, f"{wait / day:.1f} days idle, {age / day:.1f} days old")
                if session is None:
                    return
                left = datetime.strptime(session["expires"], sessions._FMT).replace(tzinfo=timezone.utc).timestamp() - clock.t
                self.assertLessEqual(age + left, 30 * day + 1)
                if session["expires"] == expires:
                    self.assertIsNone(session["renewed"])
                else:  # the browser must be told, or it drops the cookie at the old time
                    self.assertAlmostEqual(session["renewed"], left, delta=2)
                expires = session["expires"]


class ServerProperties(TempDirCase):
    """Over HTTP, on the real handler."""

    def setUp(self):
        super().setUp()
        for target in (mock.patch.object(review, "time", Clock()),  # the limits count minutes, a slow machine too
                       mock.patch.object(accounts, "_DUMMY_HASH", cheap_hash("dummy")),
                       mock.patch.object(accounts, "hash_password", cheap_hash)):
            target.start()
            self.addCleanup(target.stop)
        rng = random.Random(0)
        write_jsonl(self.tmp / "data" / "seed" / "items.jsonl", [make_item(rng, n) for n in range(30)])

    def serve(self, log=None, timeout=None):
        """A server with its own accounts, sessions and limiter; returns ``call(method, path, body, **headers)``."""
        folder = self.fresh_dir()
        self.users = folder / "users"
        self.users.write_text("admin:" + cheap_hash("admin-pass-1") + "\n", encoding="utf-8")
        self.people = accounts.Accounts(folder / "accounts.json", self.users)
        self.audit = accounts.AuditLog()
        self.people.add("ali", "reviewer", "admin", password="ali-pass-123", must_change=False)
        store = review.ReviewStore(self.tmp / "data", folder / "validation")
        self.people.sessions = sessions.Sessions()
        handler = review.make_handler(store, self.people, self.people.sessions, self.audit, request_log=log)
        handler.timeout = timeout or handler.timeout
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = server.server_address[1]
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def call(method, path, body=None, raw=None, **headers):
            connection = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=300)
            headers = {k.replace("_", "-"): v for k, v in headers.items()}
            connection.request(method, path, raw or (json.dumps(body) if method == "POST" else None),
                               {"Content-Type": "application/json", **headers})
            reply = connection.getresponse()
            data = reply.read()
            connection.close()
            return reply.status, json.loads(data), reply.headers
        return call

    @staticmethod
    def basic(name, password):
        return "Basic " + base64.b64encode(f"{name}:{password}".encode()).decode()

    def sign_in(self, call, name, password):
        status, _, headers = call("POST", "/api/login", {"name": name, "password": password})
        self.assertEqual(status, 200)
        return headers["Set-Cookie"].split(";")[0]

    @prop("bc20414", "04acde1", "47b42d1", n=4)
    def test_guesses_run_out_whichever_way_they_are_sent(self, rng):
        call = self.serve()

        def guess(address):
            hops = f"1.2.3.{rng.randrange(256)}, {address}"  # the first hop is the client's own claim
            if rng.random() < .5:
                return call("POST", "/api/login", {"name": "ali", "password": "guess"}, X_Forwarded_For=hops)[0]
            return call("GET", "/api/items", Authorization=self.basic("ali", "guess"), X_Forwarded_For=hops)[0]
        self.assertEqual([guess("9.9.9.9") for _ in range(7)], [401] * 5 + [429] * 2)
        self.assertEqual([r["target"] for r in self.audit.query(action="login_failed")["rows"]], ["ali"])
        # The real person, elsewhere, still gets in.
        good = {"Authorization": self.basic("ali", "ali-pass-123"), "X_Forwarded_For": "8.8.8.8"}
        self.assertEqual(call("GET", "/api/items", **good)[0], 200)

    @prop("#15", n=2)
    def test_guesses_sent_all_at_once_are_limited_too(self, rng):
        call, checked, together = self.serve(), [], threading.Barrier(12)

        def slow_check(password, encoded):
            checked.append(password)
            threading.Event().wait(.2)

        def guess(number):
            together.wait()
            if number % 2:
                return call("POST", "/api/login", {"name": "ali", "password": "guess"})[0]
            return call("GET", "/api/items", Authorization=self.basic("ali", "guess"))[0]
        with mock.patch.object(accounts, "verify_password", slow_check), ThreadPoolExecutor(12) as pool:
            codes = Counter(pool.map(guess, range(12)))
        self.assertEqual((len(checked), codes), (5, {401: 5, 429: 7}))

    @prop("#15", n=2)
    def test_a_script_with_the_right_password_is_never_limited(self, rng):
        call, together = self.serve(), threading.Barrier(12)
        good = {"Authorization": self.basic("ali", "ali-pass-123")}
        self.assertEqual(call("GET", "/api/whoami", **good)[1]["reviewer"], "ali")

        def fetch(_):
            together.wait()
            return call("GET", "/api/me/stats", **good)[0]
        real, slow = self.people._lookup, threading.Event()
        with mock.patch.object(self.people, "_lookup", lambda name: (slow.wait(.05), real(name))[1]), \
                ThreadPoolExecutor(12) as pool:
            self.assertEqual(set(pool.map(fetch, range(12))), {200})

    @prop("#15", n=6)
    def test_a_password_typed_as_the_name_is_not_kept(self, rng):
        call, secret = self.serve(), f"tehran-{rng.randrange(10**6)}"
        name = rng.choice([secret, "ali"])
        if rng.random() < .5:
            call("POST", "/api/login", {"name": name, "password": "x"})
        else:
            call("GET", "/api/items", Authorization=self.basic(name, "x"))
        row, = self.audit.query(action="login_failed")["rows"]
        self.assertEqual((row["actor"], row["target"]), ("ali", "ali") if name == "ali" else ("(unknown)", "(unknown)"))

    @prop("#15", n=6)
    def test_any_json_gets_an_answer(self, rng):
        """Whatever is in the fields, the server replies and stores nothing that breaks a page."""
        call = self.serve()
        cookie = self.sign_in(call, "admin", "admin-pass-1")
        items = call("GET", "/api/items", Cookie=cookie)[1]
        odd = [None, True, 0, -1, 5, 1.5, float("inf"), float("nan"), "", "x", "\ud800", [], ["x"], [[]], {}, {"a": 1}]
        for answer, item in zip(odd, rng.sample(items, len(odd))):  # each on an item nobody has answered
            version = call("GET", f"/api/items/{item['id']}", Cookie=cookie)[1]["version"]
            body = {"item_id": item["id"], "answer": answer, "version": version}
            self.assertIn(call("POST", "/api/blind", body, Cookie=cookie)[0], (200, 400), body)
        for _ in range(25):
            item = rng.choice(items)["id"]
            body = {"item_id": item if rng.random() < .8 else rng.choice(odd), "answer": rng.choice(odd),
                    "verdict": rng.choice(["wrong", *odd]),
                    "flags": rng.choice([["ambiguous"], *odd]), "comment": rng.choice(["fine", *odd]),
                    "suggested_answer": rng.choice(odd), "action": rng.choice(["add", "role", *odd]), "name": rng.choice(odd),
                    "version": call("GET", f"/api/items/{item}", Cookie=cookie)[1]["version"]}
            path = rng.choice(["/api/blind", "/api/blind", "/api/verdict", "/api/users", "/api/password", "/api/login"])
            status = call("POST", path, body if rng.random() < .9 else rng.choice(odd), Cookie=cookie)[0]
            self.assertIn(status, (200, 400, 401, 403, 409, 429), (path, body))
        raw = json.dumps(call("GET", "/api/admin/activity?limit=500", Cookie=cookie)[1])
        self.assertNotRegex(raw, "NaN|Infinity")  # a browser can't parse those

    @prop("#15", n=8)
    def test_a_request_can_neither_fill_memory_nor_hold_a_thread(self, rng):
        call = self.serve(timeout=.4)
        address = ("127.0.0.1", self.port)
        head = "POST /api/login HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
        length, want = rng.choice([("999999999", 413), (str(review._MAX_BODY + 1), 413), ("-1", 400), ("many", 400)])
        with socket.create_connection(address, timeout=20) as sock:  # refused from the header, before any body
            sock.sendall(f"{head}Content-Length: {length}\r\n\r\n".encode())
            self.assertIn(str(want).encode(), sock.recv(100).split(b"\r\n")[0])
        whole = f"{head}Content-Length: 50\r\n\r\n{{}}"
        with socket.create_connection(address, timeout=20) as sock:  # stops half way, anywhere
            sock.sendall(whole[:rng.randint(1, len(whole))].encode())
            self.assertEqual(sock.recv(100), b"")
        nested = call("POST", "/api/login", None, raw="[" * 30_000)[0]
        self.assertEqual(nested, 400)

    @prop("361d0c8", n=4)
    def test_a_new_password_ends_every_other_session(self, rng):
        call = self.serve()
        name = rng.choice(["ali", "admin"])
        cookies = [self.sign_in(call, name, f"{name}-pass-1" + ("23" if name == "ali" else "")) for _ in range(3)]
        mine = rng.choice(cookies)
        if name == "ali":
            body = {"current_password": "ali-pass-123", "new_password": "ali-new-pass-9"}
            self.assertEqual(call("POST", "/api/password", body, Cookie=mine)[0], 200)
        else:  # an admin's password lives in a mounted Secret
            self.users.write_text("admin:" + cheap_hash("rotated-pass-2") + "\n#\n", encoding="utf-8")
            mine = None
        self.assertEqual([call("GET", "/api/whoami", Cookie=c)[1]["signed_in"] for c in cookies],
                         [c == mine for c in cookies])

    @prop("f6d8987", n=4)
    def test_the_cookie_follows_a_renewed_session(self, rng):
        """The browser always knows the date the server will really end the session."""
        clock = Clock()
        with mock.patch.object(sessions, "datetime", clock.datetime):
            call = self.serve()
            cookie, browser = self.sign_in(call, "ali", "ali-pass-123"), clock.t + 14 * 86400
            for _ in range(4):
                clock.t += rng.choice([60, 7200, 9 * 86400])
                status, me, headers = call("GET", "/api/whoami", Cookie=cookie)
                if not me["signed_in"]:
                    break
                moved, = [s["expires"] for s in self.people.sessions._sessions.values()]
                server = datetime.strptime(moved, sessions._FMT).replace(tzinfo=timezone.utc).timestamp()
                sent = re.search(r"Max-Age=(\d+)", headers["Set-Cookie"] or "")
                if sent:
                    browser = clock.t + int(sent.group(1))
                self.assertAlmostEqual(browser, server, delta=2)

    @prop("5bc972f", n=3)
    def test_posts_are_accepted_from_our_own_host_only(self, rng):
        call = self.serve()
        for _ in range(6):
            host = rng.choice(["review.example.org", "localhost:8766", "10.0.0.7"])
            ours = rng.random() < .5
            origin = f"{rng.choice(['http', 'https'])}://" + (host if ours else rng.choice(["evil.example", host + ".evil.example"]))
            status = call("POST", "/api/logout", {}, Host=host, Origin=origin)[0]
            self.assertEqual(status, 200 if ours else 403, (host, origin))

    @prop("ae42fb1", n=4)
    def test_a_broken_log_never_breaks_a_response(self, rng):
        error = rng.choice([BrokenPipeError(), OSError(28, "disk full"), ValueError("I/O operation on closed file")])
        broken = SimpleNamespace(write=mock.Mock(side_effect=rng.choice([None, error])), flush=mock.Mock(side_effect=error))
        call = self.serve(log=broken)
        status, rows, _ = call("GET", "/api/items", Authorization=self.basic("ali", "ali-pass-123"))
        self.assertEqual((status, len(rows)), (200, 30))
        self.assertTrue(broken.write.called)


if __name__ == "__main__":
    unittest.main()
