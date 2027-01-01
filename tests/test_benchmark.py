from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import benchmark

api = runpy.run_path(str(Path(__file__).resolve().parents[1] / "astra-ratio.py"))

SERVER = """
import json
import pathlib
import sys

models = ['gpt-6.3-astra', 'gpt-6.2-sol']
active = {}
meter_reads = 0

def send(message):
    print(json.dumps(message), flush=True)

for line in sys.stdin:
    request = json.loads(line)
    if 'id' not in request:
        continue
    method = request['method']
    params = request.get('params', {})
    result = {}
    if method == 'account/read':
        result = {'account': {'type': 'chatgpt'}}
    elif method == 'model/list':
        result = {'data': [{'model': model} for model in models]}
    elif method == 'account/rateLimits/read':
        meter_reads += 1
        result = {'rateLimits': {
            'primary': {'windowDurationMins': 300, 'usedPercent': 20 + meter_reads,
                        'resetsAt': 100 if meter_reads < 4 else 200},
            'secondary': {'windowDurationMins': 10080, 'usedPercent': 30, 'resetsAt': 300}}}
    elif method == 'thread/start':
        assert params['model'] in models and params['serviceTier'] == 'default'
        assert params['config']['model_reasoning_effort'] == sys.argv[1]
        ident = str(len(active))
        active[ident] = params
        result = {'thread': {'id': ident}, 'cwd': params['cwd'], 'model': params['model'],
                  'reasoningEffort': sys.argv[1], 'serviceTier': 'default'}
    elif method == 'turn/start':
        thread = params['threadId']
        settings = active[thread]
        assert params['effort'] == sys.argv[1] and params['serviceTier'] == 'default'
        assert params['input'][0]['text'].startswith('Update the fixture.')
        fixture = pathlib.Path(settings['cwd']) / 'fixture.txt'
        assert fixture.read_text() == 'baseline'
        fixture.write_text('done')
        send({'method': 'thread/tokenUsage/updated', 'params': {'threadId': thread, 'turnId': 'turn',
              'tokenUsage': {'total': {'inputTokens': 1000, 'cachedInputTokens': 100, 'outputTokens': 200}}}})
        send({'method': 'turn/completed', 'params': {'threadId': thread,
              'turn': {'id': 'turn', 'status': 'completed', 'durationMs': 1234}}})
        result = {'turn': {'id': 'turn'}}
    send({'id': request['id'], 'result': result})
"""


class Terminal(io.StringIO):
    def isatty(self):
        return True


class BenchmarkTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "source"
        self.repo.mkdir()
        (self.repo / "fixture.txt").write_text("baseline")
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        benchmark.git(self.repo, "add", "fixture.txt")
        benchmark.git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                      "-c", "commit.gpgsign=false", "commit", "-qm", "Fixture")
        self.prompt = self.root / "prompt.txt"
        self.prompt.write_text("Update the fixture.")
        self.args = ["--repo", str(self.repo), "--prompt", str(self.prompt), "-q", "--test",
                     sys.executable, "-c", "from pathlib import Path; assert Path('fixture.txt').read_text() == 'done'"]

    def run_benchmark(self, answer):
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.stdin", io.StringIO(answer)), redirect_stdout(out), redirect_stderr(err):
            code = benchmark.main(self.args, api["credits"], api["tokens"], api["Progress"], api["NEW"], api["SOL"])
        return code, out.getvalue(), err.getvalue()

    def test_decline_starts_no_server(self):
        with patch.object(benchmark, "app_server") as server:
            code, out, err = self.run_benchmark("no\n")
        server.assert_not_called()
        self.assertEqual((code, out), (0, ""))
        self.assertIn("cancelled", err)

    def test_medium_pair_uses_pinned_commit_and_records_meter_changes(self):
        self.args[:0] = ["--effort", "medium"]
        fake = self.root / "server.py"
        fake.write_text(SERVER)
        output = self.root / "results"
        output.mkdir()
        original_server = benchmark.app_server
        with patch.object(benchmark.tempfile, "mkdtemp", return_value=str(output)), \
                patch.object(benchmark, "app_server", side_effect=lambda _, dest, progress:
                             original_server([sys.executable, "-u", str(fake), "medium"], dest, progress)), \
                patch.object(benchmark.time, "sleep"):
            code, out, err = self.run_benchmark("yes\n")
        self.assertEqual(code, 0, out + err)
        self.assertNotIn("Progress:", err)
        self.assertIn("Medium reasoning and Standard speed", err)
        self.assertIn("5-hour: +1 pp (21% -> 22%)", out)
        self.assertIn("5-hour: reset changed", out)
        self.assertIn("weekly: no visible change (30% -> 30%)", out)
        self.assertLess(out.index("gpt-6.2-sol: tests passed"), out.index("Standard-rate credit equivalents"))
        report = json.loads((output / "report.json").read_text())
        self.assertEqual(report["commit"], benchmark.git(self.repo, "rev-parse", "HEAD"))
        self.assertEqual((report["effort"], report["speed"]), ("medium", "standard"))
        self.assertEqual((self.repo / "fixture.txt").read_text(), "baseline")
        self.assertEqual([r["test_exit"] for r in report["trials"]], [0, 0])
        self.assertEqual([r["seconds"] for r in report["trials"]], [1.234, 1.234])
        self.assertEqual([r["tokens"] for r in report["trials"]], [[1000, 100, 200]] * 2)
        self.assertAlmostEqual(report["trials"][0]["standard_credits"], 0.381)

    def test_terminal_progress_modes(self):
        for quiet, verbose, terminal, expected in (
                (False, False, Terminal(), "\rRunning"),
                (False, True, Terminal(), "Progress: Running\n"),
                (False, False, io.StringIO(), "Progress: Running\n"),
                (True, False, Terminal(), "")):
            progress = api["Progress"](quiet, verbose, terminal)
            progress.show("Running")
            self.assertEqual(terminal.getvalue(), expected)

    def test_desktop_rollout_requires_requested_effort(self):
        earliest = int(time.time()) - 10
        model = api["NEW"]
        rows = [
            {"type": "session_meta", "payload": {"cwd": str(self.repo)}},
            {"type": "turn_context", "payload": {"model": model, "effort": "high"}},
            {"type": "event_msg", "timestamp": datetime.fromtimestamp(earliest + 1, timezone.utc).isoformat(),
             "payload": {"type": "token_count", "info": {"last_token_usage": {"output_tokens": 400}}}},
            {"type": "event_msg", "payload": {"type": "task_complete", "started_at": earliest,
                                             "duration_ms": 1500}},
        ]
        path = self.root / "trial.jsonl"
        def verify(*effort):
            path.write_text("".join(json.dumps(row) + "\n" for row in rows))
            return api["desktop_benchmark_usage"](path, model, self.repo, earliest, *effort)
        usage = verify()
        self.assertEqual(usage["seconds"], 1.5)
        self.assertEqual(usage["standard_credits"], 0.4)
        rows[1]["payload"]["effort"] = "medium"
        self.assertEqual(verify("medium")["standard_credits"], 0.4)
        with self.assertRaisesRegex(ValueError, "High reasoning"):
            verify()
        rows[1]["payload"]["effort"] = "persistent"
        with self.assertRaisesRegex(ValueError, "Persistent"):
            verify()
