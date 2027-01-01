#!/usr/bin/env python3
"""Check the 3× Astra weekly allowance claim using existing Codex logs."""
from __future__ import annotations

import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from itertools import chain
import json
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

try:
    from compression import zstd
except ImportError:
    zstd = None  # Python 3.9–3.13 can use the zstd executable.

VERSION = "0.3.0"
NEW, OLD, SOL = "gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-sol"
PLANS = {"pro100": "prolite", "pro200": "pro", "pro500": "promax",
         "prolite": "prolite", "pro": "pro", "promax": "promax", "plus": "plus"}
DAY = 86400
RESET_DRIFT = 120
TARGET = 3.0
TOLERANCE = 0.10  # Project convention for "about 3x", not an official cutoff.


@dataclass
class Sample:
    ts: float
    plan: str
    model: str
    reset: int = 0
    percent: float = 0
    credits: float = 0
    unknown_speed: bool = False
    reason: str = ""
    boundary: bool = False
    account: str = ""
    effort: str = ""
    completed_turn: bool = False
    task_tokens: tuple = ()


@dataclass
class Run:
    first: Sample
    last: Sample
    credits: float = 0
    unknown_speed: bool = False
    meter: dict = field(default_factory=dict)

    @property
    def span(self):
        return self.last.percent - self.first.percent

    def observe(self, sample):
        if sample.percent not in self.meter:
            self.meter[sample.percent] = (self.credits, self.credits)
        else:
            first, _ = self.meter[sample.percent]
            self.meter[sample.percent] = (first, self.credits)

    def bounds(self):
        """Bound credits per 100 points with an unknown starting meter offset."""
        lower, upper = 0.0, math.inf
        levels = list(self.meter.items())
        for i, (start, (first, last)) in enumerate(levels):
            for end, (before, after) in levels[i:]:
                change = end - start
                # The hidden change lies within one point of the displayed change.
                # Use the outer credit counts for the lower bound and the inner counts for the upper.
                lower = max(lower, (after - first) * 100 / (change + 1))
                if change > 1:
                    upper = min(upper, (before - last) * 100 / (change - 1))
        return lower, upper


@dataclass
class Estimate:
    runs: list

    @property
    def span(self):
        return sum(run.span for run in self.runs)

    @property
    def bounds(self):
        bounds = [run.bounds() for run in self.runs]
        lower = max(low for low, _ in bounds)
        upper = min(high for _, high in bounds)
        if lower > upper and math.isclose(lower, upper):
            upper = lower
        return lower, upper

    @property
    def pool(self):
        low, high = self.bounds
        raw = sum(run.credits for run in self.runs) * 100 / self.span
        return min(max(raw, low), high)


@dataclass
class Diagnostics:
    files: int = 0
    compressed_files: int = 0
    skipped: Counter = field(default_factory=Counter)
    incomplete: bool = False
    sessions: set = field(default_factory=set)
    rollouts: set = field(default_factory=set)
    overlap_intervals: list = field(default_factory=list)
    stale_readings: list = field(default_factory=list)
    exclusions_by_model: dict = field(default_factory=dict)
    completed_readings: Counter = field(default_factory=Counter)
    window_readings: Counter = field(default_factory=Counter)
    reset_windows: dict = field(default_factory=dict)


@dataclass
class OverlapCheck:
    status: str
    windows: list = field(default_factory=list)
    concurrent: list = field(default_factory=list)
    available: bool = False

    def reason(self, start, end):
        for windows, label in ((self.windows, "Missing JSONL overlap"),
                               (self.concurrent, "Concurrent turns")):
            i = bisect_right(windows, (end, math.inf)) - 1
            if i >= 0 and windows[i][1] > start:
                return label
        return ""


def load_overlaps(home, account, cutoff, now, stats):
    history = home / "thread_history_1.sqlite"
    state = home / "state_5.sqlite"
    if not account:
        return OverlapCheck("unavailable (no account ID in scanned JSONL)")
    if not history.is_file() or not state.is_file():
        return OverlapCheck("unavailable (Codex SQLite files missing beside sessions directory)")

    windows = []
    changes = defaultdict(list)
    count = 0
    try:
        with closing(sqlite3.connect(history.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            db.execute("ATTACH DATABASE ? AS state", (state.resolve().as_uri() + "?mode=ro",))
            db.execute("PRAGMA query_only = ON")
            columns = {row[1] for row in db.execute("PRAGMA state.table_info(threads)")}
            source_column = "s.thread_source" if "thread_source" in columns else "NULL"
            rows = db.execute(f"""
                SELECT t.thread_id, s.rollout_path, t.started_at, t.completed_at, {source_column}
                FROM thread_turns AS t
                JOIN state.threads AS s ON s.id = t.thread_id
                WHERE s.creator_account_id = ?
                  AND t.started_at <= ? AND t.completed_at >= ?
                  AND t.completed_at >= t.started_at
                ORDER BY t.started_at
            """, (account, now, math.floor(cutoff)))
            for thread, rollout, start, end, source in rows:
                if source == "guardian_review":
                    continue
                # The database stores turn times as whole seconds.
                end += 1
                changes[start].append((thread, 1))
                changes[end].append((thread, -1))
                name = Path(rollout).name.removesuffix(".zst") if rollout else ""
                if thread in stats.sessions or name in stats.rollouts:
                    continue
                count += 1
                if windows and start <= windows[-1][1]:
                    windows[-1] = (windows[-1][0], max(end, windows[-1][1]))
                else:
                    windows.append((start, end))
    except (OSError, sqlite3.Error):
        return OverlapCheck("unavailable (could not read Codex SQLite turn history)")
    active = Counter()
    concurrent = []
    previous = None
    for stamp, updates in sorted(changes.items()):
        if len(active) > 1:
            if concurrent and concurrent[-1][1] == previous:
                concurrent[-1] = (concurrent[-1][0], stamp)
            else:
                concurrent.append((previous, stamp))
        for thread, change in updates:
            active[thread] += change
            if not active[thread]:
                del active[thread]
        previous = stamp
    unit = "turn" if count == 1 else "turns"
    return OverlapCheck(f"{count} same-account {unit} missing from the JSONL scan"
                        f" | {len(concurrent)} intervals with concurrent turns",
                        windows, concurrent, available=True)


def tokens(usage):
    values = tuple(usage.get(k, 0) for k in ("input_tokens", "cached_input_tokens", "output_tokens"))
    if (not ("input_tokens" in usage or "output_tokens" in usage)
            or any(type(n) is not int or not 0 <= n < 2**63 for n in values)
            or values[1] > values[0]):
        raise ValueError("invalid counters")
    return values


def credits(delta, model):
    # Both Astra versions have identical Standard rates per million tokens.
    inp, cached, out = delta
    weight = (inp - cached) * 200 + cached * 10 + out * 1000
    return weight / (4_000_000 if model == SOL else 1_000_000)


def qualify(sample, limits, speed, delta, task=False):
    if sample.model not in (NEW, OLD, SOL):
        return "other model: " + ascii(sample.model)[:72]
    if limits.get("limit_id") not in (None, "codex"):
        return "other limit"
    if speed not in (None, "", "standard", "default"):
        return "non-Standard or unrecognised speed"
    sample.unknown_speed = speed != "standard"
    if delta is None or delta[1] > delta[0]:
        return "ambiguous token change"
    if task and sample.effort != "persistent":
        sample.task_tokens = delta
    balance = (limits.get("credits") or {}).get("balance")
    if balance is None or isinstance(balance, bool) or float(balance) != 0:
        return "nonzero or unknown credit balance"
    bucket = next((b for b in (limits.get("primary"), limits.get("secondary"))
                   if b and b.get("window_minutes") == 10080), None)
    if not bucket:
        return "missing weekly limit"
    if isinstance(bucket["used_percent"], bool):
        return "invalid weekly snapshot"
    sample.reset = int(bucket["resets_at"])
    sample.percent = float(bucket["used_percent"])
    if not 0 <= sample.percent <= 100 or not 0 < sample.reset - sample.ts <= 7 * DAY + RESET_DRIFT:
        return "invalid weekly snapshot"
    if sample.effort == "persistent":
        return "Persistent effort"
    sample.credits = credits(delta, sample.model)
    return ""


@contextmanager
def open_rollout(path):
    if path.suffix != ".zst":
        with path.open("rb") as stream:
            yield stream
        return
    if zstd is not None:
        try:
            with zstd.open(path, "rb") as stream:
                yield stream
        except (zstd.ZstdError, EOFError) as error:
            raise OSError(f"Could not decompress {path}: {error}") from error
        return

    try:
        process = subprocess.Popen(["zstd", "-dqc", "--", str(path)],
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except FileNotFoundError as error:
        raise OSError("Reading .jsonl.zst requires Python 3.14 or the zstd executable on PATH.") from error
    with process:
        def lines():
            yield from process.stdout
            if process.wait():
                raise OSError(f"Could not decompress {path}.")

        try:
            yield lines()
        finally:
            # A duplicate session can stop the parser before the pipe reaches EOF.
            if process.poll() is None:
                process.terminate()


def read_file(path, cutoff, now, stats, task=False):
    model, speed, previous = "unknown", None, None
    effort = ""
    last_record = None
    turn_id = turn_sample = None
    account, has_meta = "", False
    with open_rollout(path) as stream:
        for line in stream:
            # Avoid decoding large tool responses and conversation text.
            if (b'"turn_context"' not in line and b'"token_count"' not in line
                    and b'"session_meta"' not in line and b'"task_started"' not in line
                    and b'"task_complete"' not in line and b'"turn_aborted"' not in line):
                continue
            try:
                entry = json.loads(line)
                payload = entry["payload"]
                if entry["type"] == "session_meta":
                    # A fork can carry its parent's metadata after its own.
                    if has_meta:
                        continue
                    has_meta = True
                    account = payload.get("creator_account_id") or ""
                    if task and payload.get("forked_from_id"):
                        stats.incomplete = True
                    identifier = payload.get("id")
                    if identifier:
                        if identifier in stats.sessions:
                            stats.skipped["duplicate sessions"] += 1
                            stats.incomplete = True
                            return
                        stats.sessions.add(identifier)
                    continue
                if entry["type"] == "turn_context":
                    if not payload.get("turn_id") or payload["turn_id"] != turn_id:
                        turn_id, turn_sample = payload.get("turn_id"), None
                    model = payload.get("model") or "unknown"
                    if not isinstance(model, str):
                        raise ValueError
                    value = payload.get("effort")
                    effort = value.lower() if isinstance(value, str) else ""
                    speed = payload.get("service_tier") or payload.get("speed")
                    if payload.get("speed") not in (None, "", "standard", "default"):
                        speed = payload["speed"]
                    continue
                if entry["type"] != "event_msg":
                    continue
                kind = payload.get("type")
                if kind == "task_started":
                    turn_id = turn_sample = None
                    continue
                if kind in ("task_complete", "turn_aborted"):
                    if turn_id and turn_id == payload.get("turn_id"):
                        if kind == "task_complete" and turn_sample is not None:
                            # The loader sorts samples after reading the completion markers.
                            turn_sample.completed_turn = True
                        turn_id = turn_sample = None
                    continue
                if kind != "token_count":
                    continue
                ts = datetime.fromisoformat(entry["timestamp"].replace("Z", "+00:00"))
                if ts.tzinfo is None:
                    raise ValueError
                stamp = ts.timestamp()
                if not cutoff <= stamp <= now:
                    previous = turn_sample = None
                    continue
                limits = payload.get("rate_limits") or {}
                plan = str(limits.get("plan_type") or "unknown").lower()
                sample = Sample(stamp, PLANS.get(plan, plan), model, account=account, effort=effort)
                if model == "codex-auto-review":
                    previous = turn_sample = None
                    if not task:
                        sample.reason = "automatic review"
                        yield sample
                    continue
                info = payload.get("info") or {}
                total = tokens(info["total_token_usage"]) if info.get("total_token_usage") else None
                last = tokens(info["last_token_usage"]) if info.get("last_token_usage") else None
                before, previous = previous, total
                record = (stamp, model, total, last, limits)
                repeated = record == last_record
                last_record = record
                if repeated or (total is not None and total == before):
                    stats.skipped["repeated counters"] += 1
                    continue
                if task and before is None and total is not None and total != last:
                    stats.incomplete = True
                delta = last
                if total is not None and before is not None:
                    change = tuple(a - b for a, b in zip(total, before))
                    delta = change if min(change) >= 0 and (last is None or last == change) else None
                elif last is None and total is not None:
                    delta = (0, 0, 0)  # No earlier snapshot in this file.
                    sample.boundary = True
                sample.reason = qualify(sample, limits, speed, delta, task=task)
                turn_sample = sample
                yield sample
            except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
                stats.skipped["malformed usage records"] += 1
                stats.incomplete = True
                model, speed, previous = "unknown", None, None
                effort = ""
                turn_id = turn_sample = None


class Progress:
    def __init__(self, quiet, verbose, stream=None):
        self.stream = sys.stderr if stream is None else stream
        self.quiet = quiet
        self.inline = not quiet and not verbose and self.stream.isatty()
        self.verbose = verbose and not quiet
        self.width = 0

    def show(self, message, update=False):
        if self.inline:
            print("\r" + message.ljust(self.width), end="", file=self.stream, flush=True)
            self.width = len(message)
        elif not self.quiet and (self.verbose or not update):
            print("Progress: " + message, file=self.stream, flush=True)

    def finish(self):
        if self.width:
            print("\r" + " " * self.width + "\r", end="", file=self.stream, flush=True)
            self.width = 0


def load(root, cutoff, now, stats, progress=None):
    events = []

    def fail(error):
        raise error

    archive = root.parent / "archived_sessions"
    roots = (root, archive) if root.name == "sessions" and archive.is_dir() else (root,)
    for folder, dirs, names in chain.from_iterable(os.walk(path, onerror=fail) for path in roots):
        dirs.sort()
        rollouts = {name.removesuffix(".zst") for name in names if name.endswith((".jsonl", ".jsonl.zst"))}
        for name in sorted(rollouts):
            plain = Path(folder) / name
            compressed = plain.with_suffix(".jsonl.zst")
            for path, alternate in ((plain, compressed), (compressed, plain)):
                if path.is_symlink() or not path.is_file():
                    continue
                if progress and stats.files % 25 == 0:
                    progress.show(f"Scanning rollouts ({stats.files:,} read)", update=stats.files > 0)
                try:
                    events.extend(read_file(path, cutoff, now, stats))
                except FileNotFoundError:
                    # Codex can replace the plain file with its compressed sibling during the scan.
                    if alternate.is_symlink() or not alternate.is_file():
                        raise
                    events.extend(read_file(alternate, cutoff, now, stats))
                    path = alternate
                stats.files += 1
                stats.compressed_files += path == compressed
                stats.rollouts.add(name)
                break
    events.sort(key=lambda e: e.ts)
    return events


def measure(events, plan, account, overlap, stats):
    """Fit completed turns and retain all snapshots for diagnostics."""
    runs = {NEW: [], OLD: [], SOL: []}
    diagnostics = {model: [] for model in runs}
    first = current = completed = None
    credits_seen = baseline = 0.0
    unknown_speed = False
    meter_high = {}
    resets = sorted({event.reset for event in events if event.reset and event.account == account
                     and event.plan == plan and event.reason in ("", "Persistent effort")})
    window = 0
    for reset in resets:
        if not window or reset - window > RESET_DRIFT:
            window = reset
        stats.reset_windows[reset] = window

    def save(group, run):
        if run is not None and run.credits > 0 and run.span > 0:
            group[run.first.model].append(run)

    for event in events:
        if event.account != account:
            stats.skipped["different account metadata"] += 1
            continue
        reason = event.reason
        if reason == "automatic review":
            # ChatGPT plan safety reviews do not use the included allowance.
            stats.skipped[reason] += 1
            continue
        window = stats.reset_windows.get(event.reset)
        if event.plan == plan and reason in ("", "Persistent effort"):
            stats.window_readings.setdefault((window, event.model), 0)
            # Persistent can diagnose its own stale readings without affecting other estimates.
            key = (event.model, window, event.effort == "persistent")
            high = meter_high.get(key, event.percent)
            if event.percent < high:
                stats.stale_readings.append((event, high))
                reason = reason or "stale weekly meter"
            else:
                meter_high[key] = event.percent
        if reason or event.plan != plan or event.percent == 100:
            save(diagnostics, current)
            save(runs, completed)
            first = current = completed = None
            reason = reason or ("different plan" if event.plan != plan else "meter at 100%")
            stats.skipped[reason] += 1
            if event.model in runs:
                stats.exclusions_by_model.setdefault((None, event.model), Counter())[reason] += 1
                if window is not None:
                    stats.exclusions_by_model.setdefault((window, event.model), Counter())[reason] += 1
            continue
        if (first is None or event.boundary or event.model != first.model
                or event.effort != first.effort or window != stats.reset_windows.get(first.reset)):
            save(diagnostics, current)
            save(runs, completed)
            first, current, completed = event, None, None
            credits_seen = 0.0
            unknown_speed = False

        if current is None or event.percent < current.last.percent:
            save(diagnostics, current)
            current = Run(event, event)
        else:
            if event.percent > current.last.percent:
                reason = overlap.reason(current.last.ts, event.ts)
                if reason:
                    stats.overlap_intervals.append(("Mid-turn diagnostic", reason, current.last, event))
            current.last = event
            current.credits += event.credits
        current.observe(event)

        credits_seen += event.credits
        unknown_speed |= event.unknown_speed
        if event.completed_turn:
            stats.completed_readings[event.model] += 1
            stats.window_readings[window, event.model] += 1
            blocked = overlap.reason(completed.last.ts, event.ts) if completed else ""
            if blocked:
                stats.overlap_intervals.append(("Completed-turn", blocked, completed.last, event))
            if completed is None or event.percent < completed.last.percent or blocked:
                save(runs, completed)
                completed = Run(event, event, unknown_speed=event.unknown_speed)
                baseline = credits_seen
            else:
                completed.last = event
                completed.credits = credits_seen - baseline
                completed.unknown_speed |= unknown_speed
            completed.observe(event)
            unknown_speed = False

    save(diagnostics, current)
    save(runs, completed)
    return runs, diagnostics


def utc(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat(sep=" ", timespec="seconds")


@dataclass
class TaskUsage:
    model: str
    tokens: tuple
    credits: float
    plan: str
    account: str
    unknown_speed: bool
    weekly_eligible: bool


def task_usage(path, model, now):
    """Count the entire dedicated session, including its first request."""
    stats = Diagnostics()
    path = path.expanduser()
    if not path.is_file():
        raise ValueError(f"Expected a task file: {path}")
    events = list(read_file(path, 0, now, stats, task=True))
    if any(e.effort == "persistent" for e in events):
        raise ValueError(f"Persistent usage is excluded from task comparisons: {path}")
    plans = {e.plan for e in events if e.plan != "unknown"}
    accounts = {e.account for e in events}
    if (stats.incomplete or not events or any(
            not e.task_tokens or e.boundary or e.model != model for e in events)
            or len(plans) > 1 or len(accounts) > 1):
        raise ValueError(f"Expected one complete {model} task with eligible usage: {path}")
    counts = tuple(map(sum, zip(*(e.task_tokens for e in events))))
    equivalent = credits(counts, model)
    if equivalent <= 0:
        raise ValueError(f"No measurable {model} task usage.")
    plan = next(iter(plans), "")
    weekly_eligible = all(not e.reason and e.plan == plan for e in events)
    return TaskUsage(model, counts, equivalent, plan, next(iter(accounts)),
                     any(e.unknown_speed for e in events), weekly_eligible)


def format_task_usage(task):
    inp, cached, out = task.tokens
    return (f"{task.model}: {inp:,} input tokens ({cached:,} cached), {out:,} output tokens,"
            f" {task.credits:.6g} credits at Standard rates")


def desktop_benchmark_usage(path, model, checkout, earliest, effort="high"):
    task = task_usage(path, model, time.time())
    context = set()
    completed = []
    cwd = None
    with open_rollout(path) as stream:
        for line in stream:
            if not any(marker in line[:250] for marker in (b'"session_meta"', b'"turn_context"', b'"task_complete"')):
                continue
            row = json.loads(line)
            payload = row["payload"]
            if row["type"] == "session_meta" and cwd is None:
                cwd = payload.get("cwd", "")
            elif row["type"] == "turn_context" and payload.get("model") != "codex-auto-review":
                context.add((payload.get("model"), payload.get("effort"),
                             payload.get("speed") or payload.get("service_tier")))
            elif row["type"] == "event_msg" and payload.get("type") == "task_complete":
                completed.append(payload)
    if not cwd or Path(cwd).resolve() != checkout.resolve():
        raise ValueError(f"{model}: the Desktop rollout must start in {checkout}")
    if effort not in ("medium", "high"):
        raise ValueError(f"{model}: expected Medium or High reasoning.")
    if not context or any(m != model or e != effort or s not in (None, "", "default", "standard")
                          for m, e, s in context):
        raise ValueError(f"{model}: expected {effort.title()} reasoning and Standard speed.")
    if len(completed) != 1 or (completed[0].get("started_at") or 0) < int(earliest):
        raise ValueError(f"{model}: expected one completed turn started after the before reading.")
    duration = completed[0].get("duration_ms")
    if duration is None:
        end = completed[0].get("completed_at")
        if end is None:
            raise ValueError(f"{model}: the Desktop rollout has no recorded turn duration.")
        duration = (end - completed[0]["started_at"]) * 1000
    return {"model": model, "rollout": str(path), "status": "completed", "seconds": duration / 1000,
            "tokens": task.tokens, "standard_credits": task.credits,
            "logged_speed": "unconfirmed" if any(not s for _, _, s in context) else "standard"}


@dataclass
class Result:
    label: str
    status: str
    code: int
    value: str = ""
    detail: str = ""
    window: int | None = None


def band(low, high, lower, upper, below, within, above):
    if high < lower:
        return below
    if low > upper:
        return above
    if lower <= low and high <= upper:
        return within
    return "INCONCLUSIVE"


def compare(other, estimates, stats, now, minimum, assume_standard, tasks=None,
            window=None, overlap_available=True):
    label = "Task" if tasks else "Equal tokens" if other == SOL else "Astra 3x"
    missing, warnings = [], []
    if not overlap_available:
        warnings.append("Recorded turn overlap could not be checked. See the SQLite overlap check.")
    bounds = {}
    for model in (NEW, other):
        group = estimates[model]
        if group.span < minimum:
            missing.append(f"{model}: {group.span:g} of {minimum:g} required points"
                           f" ({minimum - group.span:g} points short).")
            exclusions = stats.exclusions_by_model.get((window, model))
            if exclusions:
                counts = ", ".join(f"{reason} ({count})" for reason, count in exclusions.most_common())
                missing.append(f"{model}: excluded readings include {counts}.")
            if not group.runs:
                readings = (stats.completed_readings[model] if window is None
                            else stats.window_readings[window, model])
                missing.append(f"{model}: no stretch with usable meter movement from"
                               f" {readings} eligible completed-turn readings.")
        elif group.span < 5:
            warnings.append(f"{model}: {group.span:g} points observed out of 5 needed for a verdict.")
        if not group.runs:
            continue
        low, high = bounds[model] = group.bounds
        if low > high:
            warnings.append(f"{model}: conflicting crossings. The minimum ({low:,.2f} credits/week)"
                            f" exceeds the maximum ({high:,.2f}). See -v for the stretches.")
        elif not math.isfinite(high):
            warnings.append(f"{model}: no upper allowance bound. Need clean readings spanning"
                            " more than one percentage point within a stretch.")
        elif low <= 0:
            warnings.append(f"{model}: no positive lower allowance bound.")
        latest = group.runs[-1].last.ts
        if latest < now - 28 * DAY:
            warnings.append(f"{model}: latest contributing stretch ended {utc(latest)}"
                            " (more than 28 days old).")
        if not assume_standard:
            unknown_count = sum(run.unknown_speed for run in group.runs)
            if unknown_count:
                warnings.append(f"{model}: Standard speed unconfirmed in {unknown_count}"
                                f" of {len(group.runs)} contributing stretches.")
    if stats.incomplete:
        warnings.append("Malformed records or duplicate sessions.")
    if tasks and not assume_standard and any(task.unknown_speed for task in tasks):
        warnings.append("Standard speed unconfirmed in the supplied task logs.")
    if missing:
        return Result(label, "INSUFFICIENT_DATA", 2, detail="\n".join(missing + warnings), window=window)
    new_low, new_high = bounds[NEW]
    ref_low, ref_high = bounds[other]
    if not (0 < new_low <= new_high < math.inf and 0 < ref_low <= ref_high < math.inf):
        return Result(label, "INCONCLUSIVE", 2, detail="\n".join(warnings), window=window)
    new, ref = estimates[NEW], estimates[other]
    pool_ratio = new.pool / ref.pool
    low, high = new_low / ref_high, new_high / ref_low
    if other == SOL:
        cost_ratio = tasks[0].credits / tasks[1].credits if tasks else 4
        low, high = cost_ratio / high, cost_ratio / low
        status = band(low, high, 0.9, 1.1, "ASTRA_USES_LESS", "SIMILAR", "SOL_USES_LESS")
        value = f"{cost_ratio / pool_ratio:.4g}x weekly cost"
        detail = f"Break-even: Astra can use {pool_ratio / 4:.1%} of Sol's weighted tokens."
        if tasks:
            detail += (f" Task shares: Astra {100 * tasks[0].credits / new.pool:.4g}%,"
                       f" Sol {100 * tasks[1].credits / ref.pool:.4g}%.")
    else:
        status = band(low, high, TARGET * (1 - TOLERANCE), TARGET * (1 + TOLERANCE),
                      "BELOW_3X", "NEAR_3X", "ABOVE_3X")
        value = f"{pool_ratio:.4g}x allowance"
        detail = "Reference band: 2.7x to 3.3x."
    value += f" [{low:.4g}x–{high:.4g}x]"
    if status == "INCONCLUSIVE":
        warnings.append("The meter range spans more than one verdict.")
    if warnings:
        return Result(label, "INCONCLUSIVE", 2, value, "\n".join([detail, *warnings]), window)
    return Result(label, status, int(status == "BELOW_3X"), value, detail, window)


def format_bounds(bounds):
    low, high = bounds
    if low > high:
        return "no common allowance fits the observed crossings"
    if not math.isfinite(high):
        return f"at least {low:,.2f} credits/week (upper bound unavailable)"
    return f"{low:,.2f}–{high:,.2f} credits/week"


def effort_summary(estimate):
    groups = {effort: Estimate([r for r in estimate.runs if r.first.effort == effort])
              for effort in ("medium", "high")}
    medium, high = groups.values()
    if min(medium.span, high.span) < 5:
        return groups, "insufficient separate observations"
    medium_low, medium_high = medium.bounds
    high_low, high_high = high.bounds
    if medium_low > medium_high or high_low > high_high:
        return groups, "inconsistent readings within an effort"
    if max(medium_low, high_low) > min(medium_high, high_high):
        return groups, "ranges disagree"
    if not math.isfinite(max(medium_high, high_high)):
        return groups, "ranges too wide to check"
    return groups, "compatible ranges"


def report_stretches(label, runs, verbose):
    if not runs:
        return
    bounds = [run.bounds() for run in runs]
    tightest_low, tightest_high = Estimate(runs).bounds
    conflicts = [tightest_low > tightest_high
                 and (low > tightest_high or high < tightest_low)
                 for low, high in bounds]
    if any(conflicts):
        print(f"  {label} conflicts: {sum(conflicts)} of {len(runs)} stretches.")
    if verbose:
        for run, limits, conflict in zip(runs, bounds, conflicts):
            marker = " [CONFLICT]" if conflict else ""
            print(f"  {label}{marker}: {utc(run.first.ts)} to {utc(run.last.ts)}"
                  f"   {run.first.effort or 'unknown effort'}"
                  f"   {run.credits:,.2f} credits / {run.span:g} pp"
                  f"   {format_bounds(limits)}")


def report_estimate(model, estimate, diagnostics, stats, verbose, window):
    def in_window(event):
        return window is None or stats.reset_windows.get(event.reset) == window

    count = len(estimate.runs)
    unit = "stretch" if count == 1 else "stretches"
    points_unit = "point" if estimate.span == 1 else "points"
    print(f"{model}: {estimate.span:g} {points_unit} across {count} {unit}")
    stale = [(event, high) for event, high in stats.stale_readings if event.model == model and in_window(event)]
    if stale:
        persistent = sum(event.effort == "persistent" for event, _ in stale)
        print(f"  Stale meter readings flagged: {len(stale)} ({persistent} Persistent).")
        if verbose:
            for event, high in stale:
                print(f"  [STALE METER] {utc(event.ts)}: {event.percent:g}% below {high:g}%"
                      f"   {event.effort or 'unknown effort'}   reset {utc(event.reset)}")
    for reason in ("Missing JSONL overlap", "Concurrent turns"):
        intervals = [(label, start, end) for label, why, start, end in stats.overlap_intervals
                     if why == reason and end.model == model and in_window(end)]
        if not intervals:
            continue
        blocked = [end.percent - start.percent for label, start, end in intervals
                   if label == "Completed-turn"]
        raw_crossings = len(intervals) - len(blocked)
        interval_unit = "interval" if len(blocked) == 1 else "intervals"
        crossing_unit = "crossing" if raw_crossings == 1 else "crossings"
        print(f"  {reason}: {len(blocked)} completed-turn {interval_unit} excluded"
              f" ({sum(max(0, points) for points in blocked):g} pp of advances),"
              f" {raw_crossings} diagnostic {crossing_unit} flagged.")
        if verbose:
            for label, start, end in intervals:
                print(f"  {label} [{reason.upper()}]: {utc(start.ts)} to {utc(end.ts)}"
                      f"   {start.percent:g}% to {end.percent:g}%")
    if estimate.runs:
        print(f"  Meter range: {format_bounds(estimate.bounds)}")
        efforts, verdict = effort_summary(estimate)
        print(f"  Medium vs High: {verdict}.")
        if verbose:
            for effort, group in efforts.items():
                if group.runs:
                    print(f"  {effort.title()}: {group.span:g} pp, {format_bounds(group.bounds)}")
    report_stretches("Completed-turn", estimate.runs, verbose)
    report_stretches("Mid-turn diagnostic", [run for run in diagnostics if in_window(run.first)], verbose)


def report(args, stats, plan, overlap, diagnostics, sections, tasks):
    if not args.quiet:
        print("GPT-6.3 Astra vs " + {"sol": "GPT-6.2 Sol", "astra": "GPT-6.2 Astra",
                                    "both": "GPT-6.2 Sol / GPT-6.2 Astra"}[args.compare])
        print(f"Plan: {plan or 'unknown'}   Range: {args.range}   Minimum combined span: {args.min_delta:g} points")
        if not stats.files:
            print("No JSONL files found. Check --sessions-dir.")
        elif not plan:
            print("No recognised current plan. Check --tier and --range.")
        print(f"SQLite overlap check: {overlap.status}.")
    for result, estimates in sections:
        if not args.quiet:
            print()
        line = f"{result.label}: {result.value + ' ' if result.value else ''}{result.status}"
        if result.window is not None:
            line += f" | Reset {utc(result.window)}"
        if not args.no_color and sys.stdout.isatty():
            line = f"\033[{[32, 31, 33][result.code]}m{line}\033[0m"
        task_lines = [format_task_usage(task) for task in tasks] if result.label == "Task" and tasks else []
        if args.quiet and task_lines:
            line += " | " + " | ".join(task_lines)
        print(line)
        if not args.quiet:
            for detail in result.detail.splitlines():
                print("  " + detail)
            for task_line in task_lines:
                print("  " + task_line)
            for model, estimate in estimates.items():
                report_estimate(model, estimate, diagnostics[model], stats, args.verbose, result.window)
    if not args.quiet:
        print(f"Persistent observations excluded: {stats.skipped['Persistent effort']}.")
        print("Local estimates only. Missing activity can skew results. Quality is not measured.")
        if args.assume_standard:
            print("Standard speed assumed for missing metadata.")
        if args.verbose:
            print(f"Sessions: {args.sessions_dir} ({stats.files} JSONL files, {stats.compressed_files} compressed)")
            for label, count in sorted(stats.skipped.items()):
                print(f"  {label}: {count}")
    # Report every reset, and use the latest Astra window for the process status.
    return max([sections[-1][0].code] + [result.code for result, _ in sections if result.label != "Astra 3x"])


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(3, f"{self.prog}: error: {message}\n")


def main():
    if sys.argv[1:2] == ["benchmark"]:
        from benchmark import main as benchmark_main
        return benchmark_main(sys.argv[2:], credits, tokens, Progress, NEW, SOL, desktop_benchmark_usage)
    parser = Parser(description=__doc__, allow_abbrev=False)
    parser.epilog = "Use astra-ratio.py benchmark --help to run an opt-in model benchmark."
    parser.add_argument("--version", action="version", version=f"astra-ratio {VERSION}")
    parser.add_argument("--range", default="28d", help="event age, e.g. 14d or all (default: 28d)")
    parser.add_argument("--sessions-dir", type=Path, default=Path("~/.codex/sessions"), help="session log directory")
    parser.add_argument("--tier", default="auto", choices=["auto", *PLANS], help="plan filter (default: latest)")
    parser.add_argument("--min-delta", type=float, default=10, help="minimum combined percentage points (default: 10)")
    parser.add_argument("--assume-standard", action="store_true", help="confirm Standard for missing speed metadata")
    parser.add_argument("--compare", choices=["both", "sol", "astra"],
                        help="select comparisons (default: astra, or sol with --tasks)")
    parser.add_argument("--tasks", nargs=2, type=Path, metavar=("ASTRA_LOG", "SOL_LOG"),
                        help="show task tokens, Standard-rate credit equivalents and available weekly shares")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("-q", "--quiet", action="store_true", help="print only the result")
    modes.add_argument("-v", "--verbose", action="store_true", help="show completed-turn stretches and mid-turn diagnostics")
    parser.add_argument("--no-color", action="store_true", help="disable terminal colors")
    args = parser.parse_args()
    if args.compare is None:
        args.compare = "sol" if args.tasks else "astra"
    if not math.isfinite(args.min_delta) or not 0 < args.min_delta <= 100:
        parser.error("--min-delta must be greater than 0 and at most 100")
    if args.tasks and args.compare == "astra":
        parser.error("--tasks requires the Sol comparison")
    now = time.time()
    cutoff = 0
    if args.range != "all":
        days = args.range[:-1]
        if not args.range.endswith("d") or not days.isdecimal() or len(days) > 6 or int(days) < 1:
            parser.error("--range must be all or 1d to 999999d")
        cutoff = now - int(days) * DAY
    stats = Diagnostics()
    progress = Progress(args.quiet, args.verbose)
    try:
        args.sessions_dir = args.sessions_dir.expanduser()
        if not args.sessions_dir.is_dir():
            raise OSError(f"Cannot access sessions directory: {args.sessions_dir}")
        events = load(args.sessions_dir, cutoff, now, stats, progress)
    except (OSError, RuntimeError) as error:
        progress.finish()
        print(f"astra-ratio: {error}", file=sys.stderr)
        return 4
    plan = PLANS.get(args.tier)
    latest = next((e for e in reversed(events) if e.reason != "automatic review"), None)
    if args.tier == "auto" and latest:
        plan = PLANS.get(latest.plan)
    account = latest.account if latest else ""
    progress.show(f"Checking meter coverage and estimating from {stats.files:,} rollouts")
    overlap = load_overlaps(args.sessions_dir.resolve().parent, account, cutoff, now, stats)
    completed, diagnostics = measure(events, plan, account, overlap, stats)
    sections = []
    tasks = None
    if args.compare != "astra":
        estimates = {model: Estimate(completed[model]) for model in (NEW, SOL)}
        if args.tasks:
            try:
                tasks = []
                for path, model in zip(args.tasks, (NEW, SOL)):
                    progress.show(f"Reading task usage for {model}")
                    tasks.append(task_usage(path, model, now))
                if tasks[0].account != tasks[1].account or len({t.plan for t in tasks if t.plan}) > 1:
                    raise ValueError("Both task files must match in account and any recorded plan.")
            except (OSError, RuntimeError, ValueError) as error:
                progress.finish()
                print(f"astra-ratio: {error}", file=sys.stderr)
                return 4
        if tasks and not all(t.weekly_eligible and t.plan == plan and t.account == account for t in tasks):
            result = Result("Task", "INSUFFICIENT_DATA", 2,
                            detail="Task files lack eligible weekly usage for the selected plan and account.")
        else:
            result = compare(SOL, estimates, stats, now, args.min_delta, args.assume_standard, tasks)
        sections.append((result, estimates))
    if args.compare != "sol":
        windows = sorted({window for window, model in stats.window_readings if model in (NEW, OLD)})
        for window in windows or [None]:
            estimates = {model: Estimate([run for run in completed[model]
                                          if stats.reset_windows[run.first.reset] == window])
                         for model in (NEW, OLD)}
            result = compare(OLD, estimates, stats, now, args.min_delta, args.assume_standard,
                             window=window, overlap_available=overlap.available)
            sections.append((result, estimates))
    progress.finish()
    return report(args, stats, plan, overlap, diagnostics, sections, tasks)


if __name__ == "__main__":
    raise SystemExit(main())
