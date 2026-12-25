"""Proof that tests/test_bug_properties.py catches what it is for: ``python3 tests/bug_mutants.py``.

For each bug this repository has fixed, puts the bug back into a copy of the code and runs its property, which has
to fail; the first run is every property on the unchanged code, which has to pass. The printed table is the ledger of
fixed bugs. CI runs this on every pull request.
"""

import argparse
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# (fixed in, the bug, property, file under farhang/, code now, code with the bug back)
MUTANTS = [
    ("a67baf0", "**A** followed by an explanation was not parsed", "Scoring.test_option_letter_is_read_through_any_markup",
     "scoring.py", r'[\)\].:*]*(?:\s|$)', r'[\)\].:*]?(?:\s|$)'),
    ("a67baf0", "a dropped connection became an item error", "Adapter.test_transient_failures_are_retried_and_permanent_ones_are_not",
     "models.py", "TimeoutError, ConnectionError, http.client.HTTPException,", "TimeoutError,"),
    ("00fcded", "a stream that failed half way became an item error", "Adapter.test_transient_failures_are_retried_and_permanent_ones_are_not",
     "models.py", "raise StreamError(", "raise RuntimeError("),
    ("8a5abd2", "rate limits and server errors were not retried", "Adapter.test_transient_failures_are_retried_and_permanent_ones_are_not",
     "models.py", "exc.code not in (408, 409, 429) and exc.code < 500", "exc.code < 600"),
    ("00fcded", "answers cut off by the token limit looked like parse failures", "Adapter.test_any_split_of_a_stream_joins_to_the_same_answer",
     "models.py", 'Truncated if finish == "length" else Response', "Response"),
    ("00fcded", "Claude's answers cut off by the token limit too", "Adapter.test_claude_says_how_an_answer_ended",
     "models.py", '"max_tokens": Truncated}', "}"),
    ("14bc1ea", "DigitalOcean cut off long answers that were not streamed", "Adapter.test_any_split_of_a_stream_joins_to_the_same_answer",
     "models.py", "api_key_env=key_env, stream=True", "api_key_env=key_env, stream=False"),
    ("00fcded", "the second DigitalOcean key variable was ignored", "Adapter.test_digitalocean_key_comes_from_whichever_variable_is_set",
     "models.py", 'DO_KEY_ENV_FALLBACKS = ("FARHANGBENCH_DIGITALOCEAN_KEY",)', "DO_KEY_ENV_FALLBACKS = ()"),
    ("ae42fb1", "dropping stream_options used up a retry", "Adapter.test_dropping_stream_options_never_costs_a_retry",
     "models.py", "if ask_usage and exc.code in (400, 422):", "if ask_usage and exc.code in (400, 422) and attempt < self.retries:\n                    attempt += 1"),
    ("ccfd103", "a distorted proverb scored as the real one", "Scoring.test_a_rejected_near_miss_never_scores",
     "scoring.py", "best >= VERSE_THRESHOLD and best > worst", "best >= VERSE_THRESHOLD"),
    ("2b7109e", "inflected short answers were marked wrong", "Scoring.test_inflected_answer_counts_unless_a_reject_is_present",
     "scoring.py", "if line and any(lemma_match(line, a)", "if False and any(lemma_match(line, a)"),
    ("92f6844", "single-pass runs showed the key first", "Scoring.test_single_pass_hides_where_the_key_is_stored",
     "runner.py", "else [seeded_shift(item, seed)]", "else [0]"),
    ("8a8823b", "pilots gave small tasks almost no items", "Scoring.test_a_pilot_gives_every_task_an_equal_budget",
     "cli.py", "round(budget * len(group) / total)", "round(n * len(group) / len(items))"),
    ("c012c36", "imported benchmarks were averaged into the score", "Scoring.test_only_validated_native_items_move_the_score",
     "report.py", "if source_of(record) != NATIVE_SOURCE:", "if False:"),
    ("e7a8f96", "dataset authors validated their own answer keys", "Scoring.test_an_authors_own_reviews_never_count",
     "validation.py", "if name not in authors}", "if True}"),
    ("8a5abd2", "an interrupted run lost its errors to --resume", "Run.test_an_interrupted_run_loses_nothing_and_resumes_without_repeats",
     "cli.py", 'if not r.get("error")]', "]"),
    ("ae42fb1", "--resume mixed token budgets", "Run.test_resume_never_mixes_budgets_or_samples",
     "cli.py", "if budgets - {args.max_tokens}:", "if False:"),
    ("ae42fb1", "--resume mixed samples", "Run.test_resume_never_mixes_budgets_or_samples",
     "cli.py", "if samples - {(args.per_source, args.seed if args.per_source else None)}:", "if False:"),
    ("28a0d56", "--resume misdescribed files older than sample tracking", "Run.test_resume_never_mixes_budgets_or_samples",
     "cli.py", "if samples == {(None, None)}:", "if False:"),
    ("36fd805", "the Khayyam importer expected made-up column names", "Source.test_khayyam_imports_every_row_or_names_the_missing_columns",
     "external.py", 'r["Question Body"]', 'r["QuestionBody"]'),
    ("32a0cbb", "a renamed subject column imported nothing, silently", "Source.test_khayyam_imports_every_row_or_names_the_missing_columns",
     "external.py", "missing = [c for c in KHAYYAM_COLUMNS if", "missing = [c for c in KHAYYAM_COLUMNS[:6] if"),
    ("6435dc7", "a line separator in a prompt broke the version history", "Source.test_one_record_per_line_survives_any_text",
     "revisions.py", 'text.split("\\n")', "text.splitlines()"),
    ("#14", "a line separator in a display name broke the audit log", "Source.test_one_record_per_line_survives_any_text",
     "validation.py", 'errors="replace").split("\\n")', 'errors="replace").splitlines()'),
    ("#14", "a line separator in a prompt made the data browser overwrite another item", "Source.test_one_record_per_line_survives_any_text",
     "browse.py", '.split("\\n") if file.exists()', ".splitlines() if file.exists()"),
    ("615e2ab", "the activity feed showed blind answers before a peek", "Store.test_the_activity_feed_says_nothing_about_items_the_admin_has_not_seen",
     "review.py", "            if reveal:\n                row.update(answer", "            if True:\n                row.update(answer"),
    ("52c50a1", "hidden activity rows still showed the verdict", "Store.test_the_activity_feed_says_nothing_about_items_the_admin_has_not_seen",
     "review.py", "        elif reveal:\n", "        else:\n"),
    ("5604d7b", "/api/progress gave every reviewer their colleagues' comments", "Store.test_the_progress_shows_comments_to_admins_who_have_seen_the_item",
     "review.py", "                elif admin:\n", "                else:\n"),
    ("#15", "it gave admins the suggested answers without a peek", "Store.test_the_progress_shows_comments_to_admins_who_have_seen_the_item",
     "review.py", "if admin and not self._has_seen(", "if False and not self._has_seen("),
    ("fbbda7c", "reviewers saw the key first nearly every time", "Store.test_reviewers_see_the_key_anywhere_and_store_what_they_picked",
     "review.py", "    random.Random(seed).shuffle(order)\n", ""),
    ("7e3b5fa", "an old tab could answer an item it showed only in part", "Store.test_an_answer_to_any_other_version_is_refused",
     "review.py", "if version != item_version(item_id, h):", 'if item["format"] == "mcq" and version != item_version(item_id, h):'),
    ("91b07d3", "a cache that misses an edit (the fix added the cache)", "Store.test_cached_answers_match_a_store_that_just_started",
     "review.py", "self._reviews.signature != signature", "False"),
    ("#14", "a kept view that misses a peek (the kept views are new)", "Store.test_cached_answers_match_a_store_that_just_started",
     "review.py", " or peeks != known_peeks ", " "),
    ("#14", "one person's kept view shown to another (the kept views are new)", "Store.test_cached_answers_match_a_store_that_just_started",
     "review.py", "key = (view.__name__, args, *kwargs.items())", "key = view.__name__"),
    ("4120403", "a mangled FARHANG_ADMINS started a server nobody could use", "SignIn.test_admins_from_the_environment_load_exactly_or_stop_startup",
     "auth.py", "if len(parts) != 4 or", "if False and"),
    ("4120403", "any unreadable users file was ignored", "SignIn.test_only_a_missing_users_file_is_ignored",
     "accounts.py", "except FileNotFoundError:", "except OSError:"),
    ("f6d8987", "sign-in timing told which names exist", "SignIn.test_every_failed_sign_in_does_the_same_work",
     "accounts.py", "        encoded = found[0] if found else _DUMMY_HASH\n", "        if not found:\n            return None\n        encoded = found[0]\n"),
    ("f6d8987", 'must_change: "no" counted as yes', "SignIn.test_must_change_takes_a_boolean_and_nothing_else",
     "accounts.py", "raise AccountError('must_change must be", "override = bool(must_change) or str('must_change must be"),
    ("52c50a1", "the credentials cache grew without limit", "SignIn.test_the_cache_of_checked_credentials_stays_bounded",
     "accounts.py", "if len(self._verified) > 1000:", "if False:"),
    ("47b42d1", "one host could lock an account out for everyone", "SignIn.test_the_sign_in_limits_match_their_definition",
     "review.py", "(self.PER_NAME_IP, self.PER_IP, self.PER_NAME)", "(self.PER_NAME_IP, self.PER_IP, self.PER_NAME_IP)"),
    ("52c50a1", "a real sign-in reset a password sprayer's count", "SignIn.test_the_sign_in_limits_match_their_definition",
     "review.py", "            self._by_name_ip.pop((name, ip), None)\n", "            self._by_name_ip.pop((name, ip), None)\n            self._by_name.pop(name, None)\n"),
    ("04acde1", "every failed sign-in wrote an audit row", "SignIn.test_the_sign_in_limits_match_their_definition",
     "review.py", "AUDIT_AFTER = 60 ", "AUDIT_AFTER = 0 "),
    ("04acde1", "made-up names filled the limiter's memory", "SignIn.test_a_spray_of_names_and_addresses_cannot_fill_memory",
     "review.py", "if len(d) > self.MAX_KEYS:", "if False:"),
    ("04acde1", "clients could forge the address the limiter counts", "SignIn.test_the_client_address_is_the_one_our_proxy_saw",
     "review.py", "return forwarded[-1] if forwarded", "return forwarded[0] if forwarded"),
    ("361d0c8", "a session could be renewed for ever", "Session.test_sessions_last_while_used_and_never_past_thirty_days",
     "sessions.py", "MAX_AGE = timedelta(days=30)", "MAX_AGE = timedelta(days=3000)"),
    ("52c50a1", "frequent visitors were signed out after 14 days", "Session.test_sessions_last_while_used_and_never_past_thirty_days",
     "sessions.py", "slide = min(now + TTL, created + MAX_AGE) - _parse(session[\"expires\"]) > WRITE_AFTER", "slide = now - _parse(session[\"last_seen\"]) > WRITE_AFTER"),
    ("f6d8987", "the browser dropped the cookie of a renewed session", "Server.test_the_cookie_follows_a_renewed_session",
     "review.py", 'if session.get("renewed"):', "if False:"),
    ("bc20414", "HTTP Basic bypassed the sign-in limit", "Server.test_guesses_run_out_whichever_way_they_are_sent",
     "review.py", "            wait = attempts.start(name, self._client_ip())\n", "            wait = 0\n"),
    ("#15", "guesses sent at the same moment all got through", "Server.test_guesses_sent_all_at_once_are_limited_too",
     "review.py", "                    hits.append(now)\n            return wait\n", "                    threading.Timer(1, hits.append, [now]).start()\n            return wait\n"),
    ("#15", "a script's own requests used up its sign-in tries (first version of the fix)", "Server.test_a_script_with_the_right_password_is_never_limited",
     "review.py", "            user = accounts.remembered(header)\n", "            user = None\n"),
    ("#15", "a password typed as the name went into the audit log", "Server.test_a_password_typed_as_the_name_is_not_kept",
     "review.py", "known = name in {u[\"name\"] for u in accounts.list()}", "known = True"),
    ("#15", "a field of the wrong type dropped the connection", "Server.test_any_json_gets_an_answer",
     "review.py", "TypeError, AttributeError, OverflowError) as exc:", "TypeError) as exc:"),
    ("#15", "an answer no browser can parse broke the activity page", "Server.test_any_json_gets_an_answer",
     "review.py", "if not isinstance(answer, (str, int, type(None))):", "if False:"),
    ("#15", "anyone could send a request that filled the memory", "Server.test_a_request_can_neither_fill_memory_nor_hold_a_thread",
     "review.py", "if length > _MAX_BODY:", "if False:"),
    ("#15", "a client that stopped sending held its thread for ever", "Server.test_a_request_can_neither_fill_memory_nor_hold_a_thread",
     "review.py", "        def parse_request(self):\n", "        def setup(self):\n            super().setup()\n            self.connection.settimeout(None)\n\n        def parse_request(self):\n"),
    ("#15", "one damaged line stopped the site and the reports", "Store.test_a_damaged_line_costs_only_itself",
     "validation.py", "            row = None\n", "            raise\n"),
    ("#15", "the record after a cut-off line was lost with it", "Store.test_a_damaged_line_costs_only_itself",
     "validation.py", 'line if fh.read(1) == b"\\n" else b"\\n" + line', "line"),
    ("#15", "imported ids named the answer", "Store.test_nothing_shown_before_the_answer_hints_at_it",
     "review.py", '    if not item_id.startswith("x-"):\n', "    if True:\n"),
    ("#15", "the queue's order gave the answers away", "Store.test_nothing_shown_before_the_answer_hints_at_it",
     "review.py", "len(order)), entry[0][\"id\"]))", "len(order)), entry[1][\"id\"]))"),
    ("#15", "an image's source came before the answer", "Store.test_nothing_shown_before_the_answer_hints_at_it",
     "review.py", '[{"path": image["path"]} for image in item["images"]]', 'item["images"]'),
    ("#15", "an answer after an edit counted as blind", "Store.test_only_a_first_look_counts_as_a_human_answer",
     "validation.py", '                review["repeat"] = True\n', "                pass\n"),
    ("#15", "so did an admin's answer after a peek and an edit", "Store.test_a_peek_at_an_older_version_spoils_the_next_answer",
     "review.py", "self.peeks.has_other(reviewer, item_id, h)", "False"),
    ("361d0c8", "old sessions survived a password change", "Server.test_a_new_password_ends_every_other_session",
     "review.py", 'if session.get("fingerprint") != accounts.password_fingerprint(session["name"]):', "if False:"),
    ("5bc972f", "posts were refused behind a TLS proxy", "Server.test_posts_are_accepted_from_our_own_host_only",
     "review.py", 'urlparse(origin).netloc != self.headers.get("Host")', "origin != f\"http://{self.headers.get('Host')}\""),
    ("ae42fb1", "a failed log write broke the response", "Server.test_a_broken_log_never_breaks_a_response",
     "review.py", "except (OSError, ValueError):\n                pass  # a broken log", "except ZeroDivisionError:\n                pass  # a broken log"),
]

# Fixes no property can state, and what covers them instead.
NOT_PROPERTIES = [
    ("ea87318", "toasts never closed; the queue left out answered items; a stray dot", "page behaviour: tests/e2e_browser.mjs"),
    ("c2acc1e", "an item that failed to load broke the page", "page behaviour: tests/e2e_browser.mjs"),
    ("c2acc1e", "a queue row kept its old state after its item changed", "page behaviour, not tested yet"),
    ("ae42fb1", "a file did not parse on Python 3.10", "CI runs the tests on 3.10"),
    ("e3f03af", "the deploy hook used GET, which Coolify now refuses", "one line of CI, only testable against Coolify"),
    ("1bf2615", "three items tested Arabic grammar", "an editorial decision"),
    ("1d9562d", "a wrong total in the design document", "prose"),
]


def run(mutant, properties=()):
    """(exit status, what it said) of one property with its bug back, or of ``properties`` on the unchanged code."""
    with tempfile.TemporaryDirectory() as tmp:
        for name in ("data", "config", "schema", "tools", "validation"):
            (Path(tmp) / name).symlink_to(ROOT / name)
        for name in ("farhang", "tests"):
            shutil.copytree(ROOT / name, Path(tmp) / name, ignore=shutil.ignore_patterns("__pycache__"))
        if mutant:
            _, _, test, file, now, bug = mutant
            path = Path(tmp) / "farhang" / file
            source = path.read_text(encoding="utf-8")
            if source.count(now) != 1:
                return None, f"farhang/{file} holds {now!r} {source.count(now)} times, not once: update this mutant"
            path.write_text(source.replace(now, bug), encoding="utf-8")
            properties = [test]
        targets = ["tests.test_bug_properties." + p.replace(".", "Properties.", 1) for p in properties]
        done = subprocess.run([sys.executable, "-m", "unittest", *(targets or ["tests.test_bug_properties"])], cwd=tmp,
                              capture_output=True, text=True)
        lines = [x for x in done.stderr.splitlines()
                 if x.startswith(("AssertionError",) if mutant else ("FAIL:", "ERROR:", "AssertionError", "Ran "))]
        return done.returncode, "\n                         ".join(lines[:1] if mutant else lines) or done.stderr[-300:]


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--only", default="", help="run the mutants whose commit, file or property contains this")
    args = parser.parse_args()
    chosen = [m for m in MUTANTS if any(args.only in part for part in m[:4])]
    bad, control = 0, sorted({m[2] for m in chosen}) if args.only else ()
    with ThreadPoolExecutor(args.jobs) as pool:
        for mutant, (status, line) in zip([None, *chosen], pool.map(run, [None, *chosen], [control] * (len(chosen) + 1))):
            ok = status == 0 if mutant is None else status == 1 and line.startswith("AssertionError")
            bad += not ok
            fixed, bug, test = mutant[:3] if mutant else ("-", f"unchanged code, {'these properties' if args.only else 'every property'}", "all")
            print(f"{'ok ' if ok else 'BAD'} {'passes' if status == 0 else 'fails '}  {fixed:<11}  {bug}\n"
                  f"                         {test}" + ("" if ok and mutant else f"\n                         {line}"), flush=True)
    for fixed, bug, why in NOT_PROPERTIES:
        print(f"--  none    {fixed:<11}  {bug}\n                         {why}")
    print(f"\n{len(chosen)} bugs put back, {len(chosen) + 1 - bad} of {len(chosen) + 1} runs as expected; "
          f"{len(NOT_PROPERTIES)} fixes without a property")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
