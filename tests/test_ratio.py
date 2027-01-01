"""Synthetic sessions only. Never read a developer's Codex history."""
from datetime import datetime, timezone
import json
from pathlib import Path
import runpy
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
          balance="0.000", reset=None, bucket="primary"):
    stamp = datetime.fromtimestamp(NOW + second, timezone.utc).isoformat()
    info = {}
    if output is not None:
        info["last_token_usage"] = {"output_tokens": output}
    if total is not None:
        info["total_token_usage"] = {"output_tokens": total}
    limits = {"plan_type": plan, "credits": {"balance": balance},
              bucket: {"window_minutes": 10080, "used_percent": pct,
                       "resets_at": reset or NOW + 10000}}
    return [{"type": "turn_context", "payload": {"model": model, "service_tier": speed}},
            {"timestamp": stamp, "type": "event_msg",
             "payload": {"type": "token_count", "info": info, "rate_limits": limits}}]


def run(model, second, output, **kwargs):
    return event(model, second, 0, 100, **kwargs) + event(model, second + 1, 10, output, **kwargs)


ASTRA = run(NEW, 0, 3600000)
REFERENCE = run(OLD, 10, 1200000)
SOL_DATA = run(SOL, 20, 4800000)
ALL = ASTRA + REFERENCE + SOL_DATA


class RatioTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.logs = self.root / "logs"
        self.logs.mkdir()

    def write(self, records, name="logs/data.jsonl"):
        path = self.root / name
        path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
        return str(path)

    def cli(self, rows, *flags, code=0):
        self.write(rows)
        proc = subprocess.run([sys.executable, str(SCRIPT), "--sessions-dir", str(self.logs), *flags],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, code, proc.stdout + proc.stderr)
        if code < 3:
            self.assertFalse(proc.stderr)
        else:
            self.assertFalse(proc.stdout)
            self.assertNotIn("Traceback", proc.stderr)
        return proc.stdout

    def test_examples(self):
        self.assertEqual(self.cli(ALL, "-q").splitlines(), [
            "Equal tokens: 1.333x weekly cost SOL_USES_LESS", "Astra 3x: 3x allowance NEAR_3X"])
        self.assertIn("75.0%", self.cli(ALL))
        self.assertIn("36,000.00", self.cli(ALL, "-v"))

    def test_rates(self):
        for model in (NEW, OLD, SOL):
            self.assertEqual(api["credits"]((2000000, 1000000, 1000000), model),
                             302.5 if model == SOL else 1210)

    def test_halving(self):
        rows = run(NEW, 0, 1800000) + REFERENCE
        self.assertIn("1.5x allowance BELOW_3X", self.cli(rows, "--compare", "astra", code=1))

    def test_no_substitutes(self):
        for m in (SOL, "gpt-6-astra", "gpt-6-sol"):
            self.assertIn("INSUFFICIENT_DATA", self.cli(ASTRA + run(m, 10, 1200000),
                                                        "--compare", "astra", code=2))

    def test_duplicate_and_jitter(self):
        rows = event(NEW, 0, 1, 300, 300) + event(NEW, 1, 11, 3600000, 3600300, reset=NOW+10003)
        rows += event(NEW, 2, 11, 3600000, 3600300)
        self.assertIn("3x allowance NEAR_3X", self.cli(rows + REFERENCE, "--compare", "astra"))
        self.assertIn("NEAR_3X", self.cli(ALL + SOL_DATA[-2:]))

    def test_cumulative_switch(self):
        rows = event(NEW, 0, 0, None, 100) + event(NEW, 1, 10, None, 3600100)
        rows += event(SOL, 2, 10, None, 3700000) + event(SOL, 3, 20, None, 8500000)
        self.assertIn("1.333x", self.cli(rows, "--compare", "sol"))

    def test_contamination(self):
        for gap in (event("unknown", 1, 5, 1), event(NEW, 1, 5, 1, balance="1"),
                    event(NEW, 1, 5, 1, speed="fast"), event(NEW, 1, 5, 1, balance=None)):
            rows = event(NEW, 0, 0, 1) + gap + event(NEW, 2, 10, 3600000)
            self.assertIn("INSUFFICIENT_DATA", self.cli(rows + REFERENCE, "--compare", "astra", code=2))

    def test_reset(self):
        rows = ASTRA[:2] + event(NEW, 1, 10, 3600000, reset=NOW+15000)
        self.cli(rows + REFERENCE, "--compare", "astra", code=2)

    def test_speed(self):
        rows = run(NEW, 0, 3600000, speed=None) + REFERENCE + SOL_DATA
        self.assertIn("INCONCLUSIVE", self.cli(rows, code=2))
        self.cli(rows, "--assume-standard")
        self.cli(run(NEW, 0, 3600000, speed="fast") + REFERENCE, "--assume-standard", code=2)

    def test_old_events(self):
        offset = -30 * 86400
        rows = run(NEW, offset, 3600000, reset=NOW+offset+10000) + SOL_DATA
        self.assertIn("INSUFFICIENT_DATA", self.cli(rows, "--compare", "sol", code=2))
        self.assertIn("INCONCLUSIVE", self.cli(rows, "--range", "all", "--compare", "sol", code=2))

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
        self.assertIn("0.6667x weekly cost ASTRA_USES_LESS", self.cli(ALL, "--tasks", a, s))
        self.cli(ALL, "--tasks", s, a, code=4)
        self.cli(ALL, "--tasks", s, a, "--compare", "astra", code=3)

    def test_inconsistent_estimates(self):
        rows = ALL + run(NEW, 30, 1800000)
        self.assertIn("1.5x allowance INCONCLUSIVE", self.cli(rows, code=2))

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
        self.assertIn("largest usable span: 4 points", self.cli(rows, "--compare", "sol", code=2))
        self.assertIn("INCONCLUSIVE", self.cli(rows, "--min-delta", "4", "--compare", "sol", code=2))

    def test_unreliable_task(self):
        s = self.write(event(SOL, 10, 10, 1000), "s.jsonl")
        for invalid in [event(NEW, 5, 1, 200, 300), event(NEW, 5, 1, 200, speed="fast"),
                        event(NEW, 5, 1, 200) + event(SOL, 6, 2, 200)]:
            a = self.write(invalid, "a.jsonl")
            self.cli(ALL, "--tasks", a, s, code=4)

    def test_range_and_secondary(self):
        rows = run(NEW, 0, 3600000, bucket="secondary") + REFERENCE
        self.cli(rows, "--range", "1d", "--compare", "astra")

    def test_regression_and_boundaries(self):
        for size, label, code in [(3240000, "NEAR_3X", 0), (3960000, "NEAR_3X", 0),
                                  (3239999, "BELOW_3X", 1), (3960001, "ABOVE_3X", 0)]:
            rows = run(NEW, 0, size) + REFERENCE
            result = self.cli(rows, "--compare", "astra", "-q", code=code)
            self.assertIn(label, result)
            self.assertNotIn("2.7x allowance BELOW", result)
            self.assertNotIn("3.3x allowance ABOVE", result)
        self.assertIn("SIMILAR", self.cli(run(NEW, 0, 4800000) + SOL_DATA, "--compare", "sol"))

    def test_readme(self):
        readme = SCRIPT.with_name("README.md").read_text(encoding="utf-8")
        self.assertIn(self.cli(ALL, "-q").strip(), readme)
        self.assertIn("0.667", readme)
        help_text = self.cli([], "--help")
        for flag in ("--version", "--tier", "--compare", "--min-delta", "--range", "--tasks",
                     "--no-color", "--quiet", "--verbose", "--assume-standard", "--sessions-dir"):
            self.assertIn(flag, help_text)
            self.assertIn(flag, readme)
