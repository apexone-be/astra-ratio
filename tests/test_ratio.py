"""Synthetic sessions only. Never read a developer's Codex history."""
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import runpy
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "astra-ratio.py"
api = runpy.run_path(str(SCRIPT))
NEW, OLD, SOL = "gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-sol"
NOW = int(time.time()) - 1000


def event(model, second, pct, output, total=None, speed="standard", plan="prolite",
          balance="0.000", reset=None, bucket="primary", effort=None, turn=None, complete=True):
    stamp = datetime.fromtimestamp(NOW + second, timezone.utc).isoformat()
    info = {}
    if output is not None:
        info["last_token_usage"] = {"output_tokens": output}
    if total is not None:
        info["total_token_usage"] = {"output_tokens": total}
    limits = {"plan_type": plan, "credits": {"balance": balance},
              bucket: {"window_minutes": 10080, "used_percent": pct,
                       "resets_at": reset or NOW + 10000}}
    turn = turn or str(second)
    rows = [{"type": "turn_context", "payload": {"model": model, "service_tier": speed,
                                                "effort": effort, "turn_id": turn}},
            {"timestamp": stamp, "type": "event_msg",
             "payload": {"type": "token_count", "info": info, "rate_limits": limits}}]
    if complete:
        rows.append({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": turn}})
    return rows


def run(model, second, output, points=10, **kwargs):
    return event(model, second, 0, 100, **kwargs) + event(model, second + 1, points, output, **kwargs)


def crossings(model, second, effort, tokens_per_point, reset=None):
    rows = event(model, second, 0, 100, effort=effort, reset=reset)
    for point in range(1, 7):
        rows += event(model, second + 2 * point - 1, point - 1, tokens_per_point * 8 // 10,
                      effort=effort, reset=reset)
        rows += event(model, second + 2 * point, point, tokens_per_point * 2 // 10,
                      effort=effort, reset=reset)
    return rows


ASTRA = run(NEW, 0, 14400000, points=40)
REFERENCE = run(OLD, 10, 4800000, points=40)
SOL_DATA = run(SOL, 20, 19200000, points=40)
ALL = ASTRA + REFERENCE + SOL_DATA


class RatioTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.logs = self.root / "logs"
        self.logs.mkdir()
        self.write_turn_history([], [])

    def write(self, records, name="logs/data.jsonl"):
        path = self.root / name
        path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
        return str(path)

    def write_compressed(self, records, name):
        data = "".join(json.dumps(r) + "\n" for r in records).encode()
        if api["zstd"] is not None:
            data = api["zstd"].compress(data)
        elif shutil.which("zstd"):
            data = subprocess.run(["zstd", "-qc"], input=data, capture_output=True, check=True).stdout
        else:
            self.skipTest("Test requires Python 3.14 or zstd")
        path = self.root / name
        path.write_bytes(data)
        return str(path)

    def write_turn_history(self, threads, turns):
        state = self.root / "state_5.sqlite"
        history = self.root / "thread_history_1.sqlite"
        with closing(sqlite3.connect(state)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS threads (id TEXT, rollout_path TEXT, creator_account_id TEXT,"
                       " thread_source TEXT)")
            db.execute("DELETE FROM threads")
            db.executemany("INSERT INTO threads VALUES (?, ?, ?, ?)",
                           [(*thread, "user") if len(thread) == 3 else thread for thread in threads])
        with closing(sqlite3.connect(history)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS thread_turns (thread_id TEXT, started_at INTEGER, completed_at INTEGER)")
            db.execute("DELETE FROM thread_turns")
            db.executemany("INSERT INTO thread_turns VALUES (?, ?, ?)", turns)
        return state, history

    def cli(self, rows, *flags, code=0):
        comparison = "sol" if "--tasks" in flags else "astra"
        if "--compare" in flags:
            comparison = flags[flags.index("--compare") + 1]
        if comparison in ("astra", "both"):
            if not any(row and row.get("type") == "session_meta" for row in rows):
                rows = [{"type": "session_meta", "payload": {"creator_account_id": "me"}}] + rows
        self.write(rows)
        proc = subprocess.run([sys.executable, str(SCRIPT), "--sessions-dir", str(self.logs), *flags],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, code, proc.stdout + proc.stderr)
        if code < 3:
            if "-q" in flags or "--quiet" in flags:
                self.assertFalse(proc.stderr)
            else:
                self.assertTrue(all(line.startswith("Progress: ") for line in proc.stderr.splitlines()), proc.stderr)
        else:
            self.assertFalse(proc.stdout)
            self.assertNotIn("Traceback", proc.stderr)
        return proc.stdout

    def test_examples(self):
        summary = f"Astra 3x: 3x allowance [2.854x–3.154x] NEAR_3X | Reset {api['utc'](NOW + 10000)}"
        self.assertEqual(self.cli(ALL, "-q").strip(), summary)
        self.assertEqual(self.cli(ALL, "--compare", "both", "-q").splitlines(), [
            "Equal tokens: 1.333x weekly cost [1.268x–1.402x] SOL_USES_LESS",
            summary])
        sol = self.cli(ALL, "--compare", "sol")
        self.assertIn("75.0%", sol)
        self.assertNotIn("Astra 3x", sol)
        self.assertIn("35,121.95–36,923.08", self.cli(ALL, "-v"))

    def test_astra_evidence_shortfall_names_model_and_exclusions(self):
        reference = run(OLD, 10, 480000, points=4) + event(OLD, 12, 5, 100, effort="persistent")
        result = self.cli(ASTRA + reference, code=2)
        self.assertIn("gpt-6.2-astra: 4 of 10 required points (6 points short).", result)
        self.assertIn("gpt-6.2-astra: excluded readings include Persistent effort (1).", result)
        self.assertNotIn("gpt-6.3-astra: 40 of", result)

    def test_astra_evidence_distinguishes_conflicting_and_unbounded_ranges(self):
        short = []
        for i in range(10):
            effort = "high" if i % 2 else "medium"
            short += event(OLD, 20 + i * 2, i, 100, effort=effort)
            short += event(OLD, 21 + i * 2, i + 1, 120000, effort=effort)
        other = event(NEW, 10, 40, 100, effort="high") + event(NEW, 11, 50, 1800000, effort="high")
        result = self.cli(ASTRA + other + short, code=2)
        self.assertIn("gpt-6.3-astra: conflicting crossings. The minimum", result)
        self.assertIn("exceeds the maximum", result)
        self.assertIn("gpt-6.2-astra: no upper allowance bound.", result)

    def test_astra_requires_both_models_in_same_reset_window(self):
        separate = run(OLD, 30, 4800000, points=40, reset=NOW + 20000)
        result = self.cli(ASTRA + separate, "-q", code=2)
        self.assertEqual(result.count("Astra 3x: INSUFFICIENT_DATA | Reset"), 2)
        self.assertNotIn("NEAR_3X", result)
        history = self.cli(ASTRA + REFERENCE + separate, "-q", code=2).splitlines()
        self.assertIn("NEAR_3X", history[0])
        self.assertIn("INSUFFICIENT_DATA", history[1])

    def test_astra_withholds_verdict_without_overlap_check(self):
        (self.root / "thread_history_1.sqlite").unlink()
        result = self.cli(ASTRA + REFERENCE, code=2)
        self.assertIn("Recorded turn overlap could not be checked.", result)
        self.assertNotIn("NEAR_3X", result)

    def test_astra_excludes_concurrent_logged_turns_but_joins_free_reviews(self):
        def meta(thread):
            return {"type": "session_meta", "payload": {"id": thread, "creator_account_id": "me"}}
        self.write([meta("child")], "logs/child.jsonl")
        rows = [meta("parent")] + event(NEW, 0, 0, 100) + event(NEW, 5, 40, 14400000) + REFERENCE
        turns = [("parent", NOW, NOW+5), ("child", NOW+2, NOW+3)]
        for source in ("subagent", "guardian_review"):
            self.write_turn_history([("parent", "data.jsonl", "me"),
                                     ("child", "child.jsonl", "me", source)], turns)
            if source == "subagent":
                result = self.cli(rows, "-v", code=2)
                self.assertIn("0 same-account turns missing", result)
                self.assertIn("Completed-turn [CONCURRENT TURNS]", result)
                self.assertIn("gpt-6.3-astra: 0 of 10 required points", result)
            else:
                self.assertIn("NEAR_3X", self.cli(rows))

    def test_rates(self):
        for model in (NEW, OLD, SOL):
            self.assertEqual(api["credits"]((2000000, 1000000, 1000000), model),
                             302.5 if model == SOL else 1210)

    def test_halving(self):
        rows = run(NEW, 0, 1800000) + REFERENCE
        self.assertIn("1.5x allowance [1.33x–1.708x] BELOW_3X", self.cli(rows, "--compare", "astra", code=1))

    def test_no_substitutes(self):
        for m in (SOL, "gpt-6-astra", "gpt-6-sol"):
            self.assertIn("INSUFFICIENT_DATA", self.cli(ASTRA + run(m, 10, 1200000),
                                                        "--compare", "astra", code=2))

    def test_duplicate_and_jitter(self):
        rows = event(NEW, 0, 1, 300, 300) + event(NEW, 1, 11, 3600000, 3600300, reset=NOW+10003)
        rows += event(NEW, 2, 11, 3600000, 3600300)
        self.assertIn("3x allowance", self.cli(rows + REFERENCE, "--compare", "astra", code=2))
        self.assertIn("NEAR_3X", self.cli(ALL + SOL_DATA[-3:]))

    def test_cumulative_switch(self):
        rows = event(NEW, 0, 0, None, 100) + event(NEW, 1, 10, None, 3600100)
        rows += event(SOL, 2, 10, None, 3700000) + event(SOL, 3, 20, None, 8500000)
        self.assertIn("1.333x", self.cli(rows, "--compare", "sol", code=2))

    def test_contamination(self):
        for gap in (event("unknown", 1, 5, 1), event(NEW, 1, 5, 1, balance="1"),
                    event(NEW, 1, 5, 1, speed="fast"), event(NEW, 1, 5, 1, balance=None)):
            rows = event(NEW, 0, 0, 1) + gap + event(NEW, 2, 10, 3600000)
            self.assertIn("INSUFFICIENT_DATA", self.cli(rows + REFERENCE, "--compare", "astra", code=2))

    def test_free_automatic_review_does_not_break_stretch(self):
        rows = ASTRA + event(SOL, 20, 0, 100)
        rows += event("codex-auto-review", 21, 90, 99999999, plan="unknown")
        rows += event(SOL, 22, 40, 19200000)
        result = self.cli(rows, "--compare", "sol", "-v")
        self.assertIn("[1.268x–1.402x] SOL_USES_LESS", result)
        self.assertIn("gpt-6.2-sol: 40 points across 1 stretch", result)
        self.assertIn("automatic review: 1", result)

    def test_review_join_requires_known_token_delta(self):
        rows = ASTRA + event(SOL, 20, 0, 100, total=100)
        rows += event("codex-auto-review", 21, 0, 99999999)
        rows += event(SOL, 22, 40, None, total=19200100)
        result = self.cli(rows, "--compare", "sol", code=2)
        self.assertIn("gpt-6.2-sol: 0 points across 0 stretches", result)

    def test_reset(self):
        rows = ASTRA[:3] + event(NEW, 1, 10, 3600000, reset=NOW+15000)
        self.cli(rows + REFERENCE, "--compare", "astra", code=2)

    def test_speed(self):
        rows = run(NEW, 0, 14400000, points=40, speed=None) + REFERENCE + SOL_DATA
        self.assertIn("gpt-6.3-astra: Standard speed unconfirmed in 1 of 1 contributing stretches.",
                      self.cli(rows, code=2))
        self.cli(rows, "--assume-standard")
        self.cli(run(NEW, 0, 3600000, speed="fast") + REFERENCE, "--assume-standard", code=2)

    def test_old_events(self):
        offset = -30 * 86400
        rows = run(NEW, offset, 3600000, reset=NOW+offset+10000) + SOL_DATA
        self.assertIn("INSUFFICIENT_DATA", self.cli(rows, "--compare", "sol", code=2))
        self.assertIn("gpt-6.3-astra: latest contributing stretch ended",
                      self.cli(rows, "--range", "all", "--compare", "sol", code=2))

    def test_tier(self):
        rows = ALL + event(OLD, 30, 30, 100, plan="unknown")
        self.cli(rows, code=2)
        self.cli(rows, "--tier", "pro100")
        self.cli(rows, "--tier", "plus", code=2)

    def test_malformed(self):
        rows = ALL + [None, {"type": "turn_context", "payload": []}]
        self.assertIn("INCONCLUSIVE", self.cli(rows, code=2))
        self.cli(ALL + event(NEW, 100, "bad", 10), code=2)

    def test_cli_errors(self):
        for args in [("-q", "-v"), ("--min-delta", "nan"), ("--min-delta", "inf"),
                     ("--min-delta", "0"), ("--range", "0d"), ("--tier", "wrong")]:
            self.cli([], *args, code=3)
        self.cli([], "--sessions-dir", str(self.root / "missing"), code=4)

    def test_paired_tasks(self):
        a = self.write(event(NEW, 5, 0, 5000), "astra.jsonl")
        s = self.write(event(SOL, 6, 0, 10000), "sol.jsonl")
        result = self.cli(ALL, "--tasks", a, s)
        self.assertIn("0.6667x weekly cost [0.6341x–0.7009x] ASTRA_USES_LESS", result)
        self.assertNotIn("Astra 3x", result)
        self.cli(ALL, "--tasks", s, a, code=4)
        self.cli(ALL, "--tasks", s, a, "--compare", "astra", code=3)

    def test_task_counts_and_equivalents_when_weekly_estimate_conflicts(self):
        astra_first = {"input_tokens": 1000, "cached_input_tokens": 250, "output_tokens": 500}
        astra_last = {"input_tokens": 200, "cached_input_tokens": 100, "output_tokens": 100}
        astra_total = {"input_tokens": 1200, "cached_input_tokens": 350, "output_tokens": 600}
        astra = event(NEW, 5, 0, 500)
        astra[1]["payload"]["info"] = {"last_token_usage": astra_first, "total_token_usage": astra_first}
        second = event(NEW, 6, 0, 100)
        second[1]["payload"]["info"] = {"last_token_usage": astra_last, "total_token_usage": astra_total}
        sol = event(SOL, 7, 0, 300)
        sol[1]["payload"]["info"]["last_token_usage"].update(input_tokens=2000, cached_input_tokens=1000)
        a = self.write(astra + second, "astra.jsonl")
        s = self.write(sol, "sol.jsonl")
        history = ALL + run(NEW, 30, 1800000, reset=NOW+20000)
        result = self.cli(history, "--compare", "sol", "--tasks", a, s, code=2)
        self.assertIn("Task: INCONCLUSIVE", result)
        self.assertIn("gpt-6.3-astra: 1,200 input tokens (350 cached), 600 output tokens,"
                      " 0.7735 credits at Standard rates", result)
        self.assertIn("gpt-6.2-sol: 2,000 input tokens (1,000 cached), 300 output tokens,"
                      " 0.1275 credits at Standard rates", result)
        self.assertNotIn("Task shares:", result)

    def test_task_counts_without_weekly_meter_or_history(self):
        astra = event(NEW, 5, 0, 5000)
        sol = event(SOL, 6, 0, 10000)
        for rows in (astra, sol):
            del rows[1]["payload"]["rate_limits"]
        a = self.write(astra, "astra.jsonl")
        s = self.write(sol, "sol.jsonl")
        result = self.cli([], "--compare", "sol", "--tasks", a, s, "-q", code=2)
        self.assertEqual(len(result.splitlines()), 1)
        self.assertIn("Task: INSUFFICIENT_DATA", result)
        self.assertIn("5,000 output tokens, 5 credits at Standard rates", result)
        self.assertIn("10,000 output tokens, 2.5 credits at Standard rates", result)

    def test_persistent_task_is_rejected_without_weekly_meter(self):
        astra = event(NEW, 5, 0, 5000, effort="persistent")
        del astra[1]["payload"]["rate_limits"]
        a = self.write(astra, "astra.jsonl")
        s = self.write(event(SOL, 6, 0, 10000), "sol.jsonl")
        self.cli([], "--compare", "sol", "--tasks", a, s, code=4)

    def test_inconsistent_estimates(self):
        rows = ALL + event(NEW, 30, 40, 100, effort="high") + event(NEW, 31, 50, 1800000, effort="high")
        result = self.cli(rows, "-v", code=2)
        self.assertIn("no common allowance fits the observed crossings", result)
        self.assertIn("Completed-turn conflicts: 2 of 2 stretches.", result)
        self.assertEqual(result.count("Completed-turn [CONFLICT]"), 2)

    def test_mid_turn_crossing_is_only_diagnostic(self):
        rows = ASTRA + event(SOL, 20, 0, 100)
        rows += event(SOL, 21, 39, 1000, turn="sol", complete=False)
        rows += event(SOL, 22, 40, 19199000, turn="sol")
        result = self.cli(rows, "--compare", "sol", "-v")
        self.assertIn("[1.268x–1.402x] SOL_USES_LESS", result)
        self.assertIn("Mid-turn diagnostic [CONFLICT]", result)
        self.assertNotIn("Completed-turn [CONFLICT]", result)

    def test_unmatched_and_aborted_turns_are_only_diagnostic(self):
        rows = ASTRA + event(SOL, 20, 0, 100)
        rows += event(SOL, 21, 39, 1000, turn="sol", complete=False)
        for kind, turn in (("task_complete", "different"), ("turn_aborted", "sol"),
                           ("task_complete", "sol")):
            rows.append({"type": "event_msg", "payload": {"type": kind, "turn_id": turn}})
        result = self.cli(rows, "--compare", "sol", "-v", code=2)
        self.assertIn("0 points across 0 stretches", result)
        self.assertIn("Mid-turn diagnostic:", result)

    def test_sqlite_overlap_excludes_only_affected_interval(self):
        databases = self.write_turn_history(
            [("visible", "different-location.jsonl", "me"),
             ("missing", "missing.jsonl", "me"),
             ("foreign", "foreign.jsonl", "other")],
            [("visible", NOW+20, NOW+21),
             ("missing", NOW+22, NOW+23),
             ("foreign", NOW+24, NOW+25)])
        before = [path.read_bytes() for path in databases]
        meta = {"type": "session_meta", "payload": {"id": "visible", "creator_account_id": "me"}}
        rows = [meta] + ASTRA + event(SOL, 20, 0, 100)
        rows += event(SOL, 21, 20, 9600000)
        rows += event(SOL, 24, 60, 20000000)
        rows += event(SOL, 25, 80, 9600000)
        result = self.cli(rows, "--compare", "sol", "-v")
        self.assertIn("1 same-account turn missing", result)
        self.assertIn("gpt-6.2-sol: 40 points across 2 stretches", result)
        self.assertIn("1 completed-turn interval excluded (40 pp of advances)", result)
        self.assertIn("Completed-turn [MISSING JSONL OVERLAP]", result)
        self.assertIn("Mid-turn diagnostic [MISSING JSONL OVERLAP]", result)
        self.assertIn("60%", result)
        self.assertEqual([path.read_bytes() for path in databases], before)

    def test_sqlite_overlap_blocks_an_interval_without_meter_change(self):
        self.write_turn_history([("missing", "missing.jsonl", "me")],
                                [("missing", NOW+21, NOW+21)])
        meta = {"type": "session_meta", "payload": {"id": "visible", "creator_account_id": "me"}}
        rows = [meta] + ASTRA + event(SOL, 20, 0, 100)
        rows += event(SOL, 21, 0, 100) + event(SOL, 22, 40, 19200000)
        result = self.cli(rows, "--compare", "sol", code=2)
        self.assertIn("2 completed-turn intervals excluded (40 pp of advances)", result)
        self.assertIn("gpt-6.2-sol: 0 points across 0 stretches", result)

    def test_compressed_rollout_and_plain_sibling(self):
        meta = {"type": "session_meta", "payload": {"creator_account_id": "me"}}
        self.write_compressed([meta] + SOL_DATA, "logs/sol.jsonl.zst")
        (self.logs / "data.jsonl.zst").write_bytes(b"should use the plain sibling")
        self.write_turn_history([("sol", "old/location/sol.jsonl", "me")],
                                [("sol", NOW+20, NOW+21)])
        result = self.cli([meta] + ASTRA, "--compare", "sol", "-v")
        self.assertIn("SOL_USES_LESS", result)
        self.assertIn("0 same-account turns missing", result)
        self.assertIn("(2 JSONL files, 1 compressed)", result)

    def test_compressed_task_and_corrupt_rollout(self):
        a = self.write_compressed(event(NEW, 5, 0, 5000), "astra.jsonl.zst")
        s = self.write(event(SOL, 6, 0, 10000), "sol.jsonl")
        self.assertIn("ASTRA_USES_LESS", self.cli(ALL, "--compare", "sol", "--tasks", a, s))
        (self.logs / "corrupt.jsonl.zst").write_bytes(b"invalid zstd stream")
        self.cli(ALL, code=4)

    def test_sessions_scan_includes_compressed_archive(self):
        sessions = self.root / "sessions"
        sessions.mkdir()
        (self.root / "archived_sessions").mkdir()
        self.write(ASTRA, "sessions/astra.jsonl")
        self.write_compressed(SOL_DATA, "archived_sessions/sol.jsonl.zst")
        stats = api["Diagnostics"]()
        events = api["load"](sessions, 0, time.time(), stats)
        self.assertEqual([event.model for event in events], [NEW, NEW, SOL, SOL])
        self.assertEqual((stats.files, stats.compressed_files), (2, 1))

    def test_duplicate_sessions(self):
        meta = {"type": "session_meta", "payload": {"id": "test"}}
        self.write([meta] + ALL, "logs/copy.jsonl")
        self.assertIn("duplicate sessions", self.cli([meta] + ALL, "-v", code=2))

    def test_isolated_account_and_fork(self):
        def meta(identifier, account, **flags):
            return {"type": "session_meta", "payload": dict(id=identifier, creator_account_id=account, **flags)}
        self.write([meta("parent", "me")] + REFERENCE, "logs/ref.jsonl")
        rows = [meta("fork", "me", forked_from_id="parent"), meta("parent", "me")] + ASTRA
        self.cli(rows, "--compare", "astra")
        self.cli([meta("foreign", "other")] + ASTRA, "--compare", "astra", code=2)

    def test_small_sample(self):
        rows = ASTRA + event(SOL, 10, 0, 100) + event(SOL, 11, 4, 1920000)
        self.assertIn("4 points across 1 stretch", self.cli(rows, "--compare", "sol", code=2))
        self.assertIn("INCONCLUSIVE", self.cli(rows, "--min-delta", "4", "--compare", "sol", code=2))

    def test_unreliable_task(self):
        s = self.write(event(SOL, 10, 10, 1000), "s.jsonl")
        for invalid in [event(NEW, 5, 1, 200, 300), event(NEW, 5, 1, 200, speed="fast"),
                        event(NEW, 5, 1, 200) + event(SOL, 6, 2, 200)]:
            a = self.write(invalid, "a.jsonl")
            self.cli(ALL, "--tasks", a, s, code=4)

    def test_range_and_secondary(self):
        rows = run(NEW, 0, 14400000, points=40, bucket="secondary") + REFERENCE
        self.cli(rows, "--range", "1d", "--compare", "astra")

    def test_range_spanning_verdicts(self):
        rows = run(NEW, 0, 3600000) + run(OLD, 10, 1200000)
        self.assertIn("3x allowance [2.455x–3.667x] INCONCLUSIVE",
                      self.cli(rows, "--compare", "astra", "-q", code=2))
        self.assertIn("SIMILAR", self.cli(run(NEW, 0, 19200000, points=40) + SOL_DATA, "--compare", "sol"))

    def test_crossings_combine_and_check_effort(self):
        medium = crossings(SOL, 20, "medium", 480000)
        high = crossings(SOL, 40, "high", 480000, reset=NOW+20000)
        persistent = run(SOL, 35, 10000000, points=60, effort="persistent")
        result = self.cli(ASTRA + medium + persistent + high, "--compare", "sol", "-v")
        self.assertIn("SOL_USES_LESS", result)
        self.assertIn("12 points across 2 stretches", result)
        self.assertIn("11,600.00–12,480.00 credits/week", result)
        self.assertIn("Medium vs High: compatible ranges.", result)
        self.assertIn("Persistent observations excluded: 2.", result)
        high = crossings(SOL, 40, "high", 960000, reset=NOW+20000)
        result = self.cli(ASTRA + medium + persistent + high, "--compare", "sol", code=2)
        self.assertIn("Medium vs High: ranges disagree.", result)

    def test_effort_switch_does_not_bridge_meter_change(self):
        rows = ASTRA + event(SOL, 20, 1, 100, effort="medium")
        rows += event(SOL, 21, 20, 9000000, effort="high")
        self.assertIn("0 points across 0 stretches", self.cli(rows, "--compare", "sol", code=2))

    def test_pooling_across_weekly_resets(self):
        rows = ASTRA + crossings(SOL, 20, "medium", 480000)
        rows += crossings(SOL, 40, "medium", 480000, reset=NOW+20000)
        self.assertIn("12 points across 2 stretches", self.cli(rows, "--compare", "sol"))

    def test_persistent_does_not_bridge_stretches(self):
        rows = ASTRA + event(SOL, 20, 1, 100, effort="medium")
        rows += event(SOL, 21, 2, 200, effort="persistent")
        rows += event(SOL, 22, 30, 9000000, effort="medium")
        result = self.cli(rows, "--compare", "sol", code=2)
        self.assertIn("0 points across 0 stretches", result)
        self.assertIn("Persistent observations excluded: 1.", result)

    def test_stale_rebound_does_not_count_and_new_reset_starts_fresh(self):
        rows = ASTRA + event(SOL, 20, 18, 100, effort="medium")
        rows += event(SOL, 21, 16, 100, effort="high")
        rows += event(SOL, 22, 18, 100, effort="high")
        rows += event(SOL, 23, 38, 9600000, effort="high")
        rows += run(SOL, 30, 9600000, points=20, effort="high", reset=NOW+20000)
        result = self.cli(rows, "--compare", "sol", "-v")
        self.assertIn("gpt-6.2-sol: 40 points across 2 stretches", result)
        self.assertIn("Stale meter readings flagged: 1 (0 Persistent).", result)
        self.assertIn("16% below 18%", result)

    def test_persistent_tracks_stale_readings_separately(self):
        rows = event(NEW, -5, 80, 100, effort="persistent")
        rows += event(NEW, -4, 16, 100, effort="persistent")
        rows += event(NEW, -3, 80, 100, effort="persistent")
        result = self.cli(rows + ASTRA + SOL_DATA, "--compare", "sol", "-v")
        self.assertIn("Stale meter readings flagged: 1 (1 Persistent).", result)
        self.assertIn("16% below 80%", result)
        self.assertIn("gpt-6.3-astra: 40 points across 1 stretch", result)
        self.assertIn("Persistent observations excluded: 3.", result)

    def test_readme(self):
        readme = SCRIPT.with_name("README.md").read_text(encoding="utf-8")
        self.assertIn(self.cli(ALL, "-q").split(" | Reset ")[0], readme)
        self.assertIn("0.667", readme)
        help_text = self.cli([], "--help")
        for flag in ("--version", "--tier", "--compare", "--min-delta", "--range", "--tasks",
                     "--no-color", "--quiet", "--verbose", "--assume-standard", "--sessions-dir"):
            self.assertIn(flag, help_text)
            self.assertIn(flag, readme)
