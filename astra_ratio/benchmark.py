"""Run an explicitly approved Codex benchmark against a pinned Git commit."""
import argparse
from contextlib import contextmanager
import json
from pathlib import Path
from queue import Empty, Queue
import shutil
import subprocess
import sys
import tempfile
from threading import Thread
import time


class AppServer:
    def __init__(self, process, progress):
        self.process = process
        self.progress = progress
        self.messages = Queue()
        self.next_id = 0
        Thread(target=self.read, daemon=True).start()

    def read(self):
        for line in self.process.stdout:
            try:
                self.messages.put(json.loads(line))
            except ValueError:
                continue
        self.messages.put(None)

    def send(self, message):
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()

    def receive(self, deadline, stage):
        started = time.monotonic()
        while time.monotonic() < deadline:
            try:
                message = self.messages.get(timeout=min(5, max(0, deadline - time.monotonic())))
            except Empty:
                self.progress.show(f"{stage} ({time.monotonic() - started:.0f}s waiting)", update=True)
                continue
            if message is None:
                raise RuntimeError("The Codex app-server closed. See app-server.log.")
            if "method" in message and "id" in message:
                self.send({"id": message["id"], "error": {"code": -32601, "message": "Interactive request declined"}})
                continue
            return message
        raise RuntimeError(f"Timed out while {stage.lower()}.")

    def request(self, method, params, observe=lambda message: None, timeout=30):
        self.next_id += 1
        identifier = self.next_id
        self.send({"id": identifier, "method": method, "params": params})
        deadline = time.monotonic() + timeout
        while True:
            message = self.receive(deadline, f"Waiting for {method}")
            if message.get("id") != identifier:
                observe(message)
                continue
            if "error" in message:
                raise RuntimeError(f"{method}: {message['error'].get('message', 'Codex request failed')}")
            return message["result"]


@contextmanager
def app_server(command, output, progress):
    executable = shutil.which(command[0])
    if executable is None:
        raise OSError(f"{command[0]} was not found on PATH.")
    command = [executable, *command[1:]]
    with (output / "app-server.log").open("w", encoding="utf-8") as log:
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=log, text=True, encoding="utf-8") as process:
            try:
                server = AppServer(process, progress)
                server.request("initialize", {"clientInfo": {"name": "astra-ratio", "version": "0.1.0"}})
                server.send({"method": "initialized"})
                yield server
            finally:
                if process.poll() is None:
                    process.terminate()


def meters(server, observe=lambda message: None):
    try:
        limits = server.request("account/rateLimits/read", {"excludeResetCreditDetails": True}, observe)
    except RuntimeError as error:
        return {"error": str(error)}
    bucket = (limits.get("rateLimitsByLimitId") or {}).get("codex") or limits.get("rateLimits") or {}
    if bucket.get("limitId") not in (None, "codex"):
        return {}
    readings = {}
    for slot in ("primary", "secondary"):
        reading = bucket.get(slot) or {}
        minutes = reading.get("windowDurationMins")
        percent = reading.get("usedPercent")
        reset = reading.get("resetsAt")
        if minutes in (300, 10080) and type(percent) is int and 0 <= percent <= 100 and type(reset) is int:
            readings[str(minutes)] = {"used_percent": percent, "resets_at": reset}
    return readings


def movement(before, after, window):
    start, end = before.get(window), after.get(window)
    if start is None or end is None:
        return "unavailable"
    if start["resets_at"] != end["resets_at"]:
        return "reset changed"
    delta = end["used_percent"] - start["used_percent"]
    if delta < 0:
        return "meter moved backwards"
    return f"+{delta} pp" if delta else "no visible change"


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True, encoding="utf-8").strip()


def trial(server, model, checkout, prompt, effort, progress, token_counts, credits):
    settings = {"model_reasoning_effort": effort, "web_search": "disabled", "features.multi_agent": False,
                "features.multi_agent_v2": False}
    started = server.request("thread/start", {
        "model": model, "modelProvider": "openai", "serviceTier": "default", "cwd": str(checkout),
        "sandbox": "workspace-write", "approvalPolicy": "never", "config": settings,
    })
    if (started["model"] != model or Path(started["cwd"]).resolve() != checkout.resolve()
            or started.get("reasoningEffort") not in (None, effort)
            or started.get("serviceTier") not in (None, "default", "standard")):
        raise RuntimeError(f"Codex could not confirm the requested settings for {model}.")
    thread_id = started["thread"]["id"]
    latest_usage, completed, rerouted = {}, {}, set()

    def observe(message):
        params = message.get("params") or {}
        if params.get("threadId") != thread_id:
            return
        if message.get("method") == "thread/tokenUsage/updated":
            latest_usage[params["turnId"]] = params["tokenUsage"]["total"]
        elif message.get("method") == "turn/completed":
            completed[params["turn"]["id"]] = params["turn"]
        elif message.get("method") == "model/rerouted" and params.get("toModel") != model:
            rerouted.add(params["turnId"])

    progress.show(f"{model}: reading meters before the turn")
    before = meters(server, observe)
    progress.show(f"{model}: running at {effort.title()} and Standard")
    start = time.monotonic()
    turn_id = server.request("turn/start", {"threadId": thread_id, "model": model, "effort": effort,
                                            "serviceTier": "default",
                                            "input": [{"type": "text", "text": prompt}]}, observe)["turn"]["id"]
    try:
        while turn_id not in completed:
            observe(server.receive(start + 1800, f"{model}: running"))
    except (RuntimeError, KeyboardInterrupt):
        try:
            server.request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id}, timeout=5)
        except (OSError, RuntimeError):
            pass
        raise
    end = time.monotonic()
    turn = completed[turn_id]
    progress.show(f"{model}: reading meters after the turn")
    time.sleep(3)
    after = meters(server, observe)
    if turn_id in rerouted:
        return {"model": model, "thread_id": thread_id, "status": "rerouted",
                "error": "Codex switched to a different model.", "before": before, "after": after}
    usage = latest_usage.get(turn_id)
    counts = None
    if usage is not None:
        counts = token_counts({"input_tokens": usage["inputTokens"], "cached_input_tokens": usage["cachedInputTokens"],
                               "output_tokens": usage["outputTokens"]})
    duration = turn.get("durationMs")
    return {"model": model, "thread_id": thread_id, "status": turn["status"], "error": turn.get("error"),
            "seconds": duration / 1000 if duration is not None else end - start,
            "tokens": counts, "standard_credits": credits(counts, model) if counts is not None else None,
            "before": before, "after": after}


def run_tests(command, checkout, log_path, model, progress):
    with log_path.open("w", encoding="utf-8") as log:
        with subprocess.Popen(command, cwd=checkout, stdout=log, stderr=subprocess.STDOUT) as process:
            try:
                while True:
                    try:
                        return process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        progress.show(f"{model}: tests running", update=True)
            finally:
                if process.poll() is None:
                    process.terminate()


def desktop_trial(server, model, checkout, prompt_path, effort, inspect_usage, progress):
    progress.finish()
    print(f"Prepare a fresh Desktop chat in {checkout} with {model}, {effort.title()}, Standard."
          f"\nUse the exact task in {prompt_path}. Press Enter here before sending it: ",
          end="", file=sys.stderr, flush=True)
    if not sys.stdin.readline():
        raise ValueError("Desktop benchmark cancelled.")
    before = meters(server)
    earliest = time.time()
    print("Send the task now. When it finishes, paste its local rollout path (.jsonl or .jsonl.zst): ",
          end="", file=sys.stderr, flush=True)
    path = sys.stdin.readline().strip()
    if not path:
        raise ValueError("No Desktop rollout supplied.")
    after = meters(server)
    result = inspect_usage(Path(path).expanduser().resolve(), model, checkout, earliest, effort)
    return dict(result, before=before, after=after)


def main(argv, credits, token_counts, progress_type, astra, sol, inspect_usage=None):
    parser = argparse.ArgumentParser(prog=f"{Path(sys.argv[0]).name} benchmark", description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="Git repository (default: current directory)")
    parser.add_argument("--commit", default="HEAD", help="starting Git revision (default: HEAD)")
    parser.add_argument("--prompt", required=True, type=Path, help="task instructions in a local file")
    parser.add_argument("--effort", choices=("medium", "high"), default="high",
                        help="reasoning effort for both models (default: high)")
    parser.add_argument("--test-path", action="append", metavar="PATH",
                        help="repository-relative test or fixture path to keep fixed (default: tests)")
    transport = parser.add_mutually_exclusive_group()
    transport.add_argument("--desktop", action="store_true", help="use a compatible running Codex app-server via its proxy")
    transport.add_argument("--manual-desktop", action="store_true", help="guide Desktop turns and measure their rollouts")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("-q", "--quiet", action="store_true", help="suppress progress")
    modes.add_argument("-v", "--verbose", action="store_true", help="show progress line by line")
    parser.add_argument("--test", required=True, nargs=argparse.REMAINDER, help="test command and arguments, last")
    args = parser.parse_args(argv)
    if not args.test or not args.test[0]:
        parser.error("--test requires a command")
    progress = progress_type(args.quiet, args.verbose)
    try:
        repo = Path(git(args.repo.expanduser().resolve(), "rev-parse", "--show-toplevel"))
        commit = git(repo, "rev-parse", "--verify", "--end-of-options", args.commit + "^{commit}")
        prompt = args.prompt.expanduser().read_text(encoding="utf-8").strip()
        if not prompt:
            raise ValueError("The task prompt is empty.")
        test_paths = args.test_path or ["tests"]
        if any(Path(path).is_absolute() or ".." in Path(path).parts or not path for path in test_paths):
            raise ValueError("--test-path must be a repository-relative path.")
        prompt += ("\n\nWork in the provided checkout. Do not commit or delegate. "
                   f"Keep these shared test paths unchanged: {', '.join(test_paths)}.")
        print(f"Commit {commit}\nModels {astra}, {sol} at {args.effort.title()} reasoning and Standard speed."
              f"\nShared test command {args.test!r}", file=sys.stderr)
        print("Two Codex turns will use your allowance and may use enabled purchased credits."
              "\nType yes to start: ", end="", file=sys.stderr, flush=True)
        if sys.stdin.readline().strip().lower() != "yes":
            print("Benchmark cancelled.", file=sys.stderr)
            return 0
        output = Path(tempfile.mkdtemp(prefix="astra-ratio-benchmark-"))
        print(f"Results: {output}", flush=True)
        prompt_path = output / "task.txt"
        if args.manual_desktop:
            prompt_path.write_text(prompt + "\n", encoding="utf-8")
        command = ["codex", "app-server", "proxy"] if args.desktop else ["codex", "app-server", "--listen", "stdio://"]
        results = []
        report = {"commit": commit, "effort": args.effort, "speed": "standard",
                  "test": args.test, "test_paths": test_paths, "trials": results}
        with app_server(command, output, progress) as server:
            account = server.request("account/read", {"refreshToken": False}).get("account") or {}
            if account.get("type") != "chatgpt":
                raise RuntimeError("Benchmark requires a Codex ChatGPT sign-in.")
            if not args.manual_desktop:
                catalog = server.request("model/list", {"limit": 100}).get("data", [])
                available = {item.get("model") or item.get("id") for item in catalog}
                if not {astra, sol} <= available:
                    raise RuntimeError("The selected app-server does not list both models. For Desktop, use --manual-desktop.")
            for model in (astra, sol):
                progress.show(f"{model}: preparing a clean checkout")
                checkout = output / model
                subprocess.run(["git", "clone", "--quiet", "--no-hardlinks", "--no-checkout", "--",
                                str(repo), str(checkout)], check=True)
                git(checkout, "checkout", "--quiet", "--detach", commit)
                if args.manual_desktop:
                    result = desktop_trial(server, model, checkout, prompt_path, args.effort, inspect_usage, progress)
                else:
                    result = trial(server, model, checkout, prompt, args.effort, progress, token_counts, credits)
                results.append(result)
                report_path = output / "report.json"
                report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
                if result["status"] != "completed":
                    raise RuntimeError(f"{model} turn {result['status']}: {result['error'] or 'see report.json'}")
                if git(checkout, "rev-parse", "HEAD") != commit:
                    raise RuntimeError(f"{model} changed the pinned HEAD.")
                if git(checkout, "--literal-pathspecs", "status", "--porcelain", "--untracked-files=all", "--", *test_paths):
                    result["test_exit"] = None
                    result["test_error"] = "protected test files changed"
                else:
                    progress.show(f"{model}: running the shared tests")
                    result["test_exit"] = run_tests(args.test, checkout, output / f"{model}.tests.log", model, progress)
                report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        progress.finish()
        for result in results:
            test_status = "passed" if result["test_exit"] == 0 else result.get("test_error", "failed")
            print(f"{result['model']}: {test_status if result['test_exit'] is None else 'tests ' + test_status},"
                  f" {result['seconds']:.1f}s")
        for result in results:
            counts = result["tokens"]
            usage = (f"{counts[0]:,} input ({counts[1]:,} cached), {counts[2]:,} output, "
                     f"{result['standard_credits']:.6g} Standard-rate credit equivalents"
                     if counts is not None else "token usage unavailable")
            print(f"{result['model']}: {usage}")
            print("  Observed account quota")
            before, after = result["before"], result["after"]
            for name, window in (("5-hour", "300"), ("weekly", "10080")):
                status = movement(before, after, window)
                if window in before and window in after:
                    status += f" ({before[window]['used_percent']}% -> {after[window]['used_percent']}%)"
                print(f"  {name}: {status}")
        return 2 if any(r["test_exit"] != 0 or r["tokens"] is None for r in results) else 0
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        progress.finish()
        print(f"astra-ratio benchmark: {error}", file=sys.stderr)
        return 4
    except KeyboardInterrupt:
        progress.finish()
        print("Benchmark interrupted.", file=sys.stderr)
        return 130
