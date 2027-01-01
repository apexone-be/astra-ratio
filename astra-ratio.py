#!/usr/bin/env python3
"""Compare GPT-6.3 Astra weekly cost against GPT-6.2 Sol and allowance against GPT-6.2 Astra."""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import sys
import time

VERSION = "0.2.0"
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


@dataclass
class Run:
    first: Sample
    last: Sample
    credits: float = 0
    unknown_speed: bool = False

    @property
    def span(self):
        return self.last.percent - self.first.percent

    @property
    def pool(self):
        return self.credits * 100 / self.span


@dataclass
class Diagnostics:
    files: int = 0
    skipped: Counter = field(default_factory=Counter)
    incomplete: bool = False
    sessions: set = field(default_factory=set)
    best_span: Counter = field(default_factory=Counter)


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


def qualify(sample, limits, speed, delta):
    if sample.model not in (NEW, OLD, SOL):
        return "other model: " + ascii(sample.model)[:72]
    if limits.get("limit_id") not in (None, "codex"):
        return "other limit"
    if speed not in (None, "", "standard", "default"):
        return "non-Standard or unrecognised speed"
    sample.unknown_speed = speed != "standard"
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
    if delta is None or delta[1] > delta[0]:
        return "ambiguous token change"
    sample.credits = credits(delta, sample.model)
    return ""


def read_file(path, cutoff, now, stats, task=False):
    model, speed, previous = "unknown", None, None
    last_record = None
    account, has_meta = "", False
    with path.open("rb") as stream:
        for line in stream:
            # Avoid decoding large tool responses and conversation text.
            if (b'"turn_context"' not in line and b'"token_count"' not in line
                    and b'"session_meta"' not in line):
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
                    model = payload.get("model") or "unknown"
                    if not isinstance(model, str):
                        raise ValueError
                    speed = payload.get("service_tier") or payload.get("speed")
                    if payload.get("speed") not in (None, "", "standard", "default"):
                        speed = payload["speed"]
                    continue
                if entry["type"] != "event_msg" or payload.get("type") != "token_count":
                    continue
                ts = datetime.fromisoformat(entry["timestamp"].replace("Z", "+00:00"))
                if ts.tzinfo is None:
                    raise ValueError
                stamp = ts.timestamp()
                if not cutoff <= stamp <= now:
                    previous = None
                    continue
                if model == "codex-auto-review":
                    previous = None
                    continue
                limits = payload.get("rate_limits") or {}
                plan = str(limits.get("plan_type") or "unknown").lower()
                sample = Sample(stamp, PLANS.get(plan, plan), model, account=account)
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
                sample.reason = qualify(sample, limits, speed, delta)
                yield sample
            except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
                stats.skipped["malformed usage records"] += 1
                stats.incomplete = True
                model, speed, previous = "unknown", None, None


def load(root, cutoff, now, stats):
    events = []

    def fail(error):
        raise error

    for folder, dirs, names in os.walk(root, onerror=fail):
        dirs.sort()
        for name in sorted(names):
            path = Path(folder) / name
            if name.endswith(".jsonl") and not path.is_symlink() and path.is_file():
                stats.files += 1
                events.extend(read_file(path, cutoff, now, stats))
    events.sort(key=lambda e: e.ts)
    return events


def measure(events, plan, minimum, stats):
    """Compare consecutive observations only within a single-model run."""
    runs = {NEW: [], OLD: [], SOL: []}
    current = None
    account = events[-1].account if events else ""

    def finish():
        if current is None:
            return
        model = current.first.model
        if current.credits > 0:
            stats.best_span[model] = max(stats.best_span[model], current.span)
        if current.span < minimum or not math.isfinite(current.pool):
            stats.skipped["runs below minimum span"] += 1
        elif current.credits <= 0:
            stats.skipped["runs without positive usage"] += 1
        else:
            runs[current.first.model].append(current)

    for event in events:
        if event.account != account:
            stats.skipped["different account metadata"] += 1
            continue
        if event.reason or event.plan != plan:
            finish()
            current = None
            stats.skipped[event.reason or "different plan"] += 1
            continue
        if (current is None or event.boundary or event.model != current.first.model
                or abs(event.reset - current.first.reset) > RESET_DRIFT
                or event.percent < current.last.percent):
            finish()
            # This snapshot already includes its own request.
            current = Run(event, event, unknown_speed=event.unknown_speed)
        else:
            current.last = event
            current.credits += event.credits
            current.unknown_speed |= event.unknown_speed
    finish()
    return runs


def date(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).date().isoformat()


def task_usage(path, model, plan, now, account):
    """Count the entire dedicated session, including its first request."""
    stats = Diagnostics()
    path = path.expanduser()
    if not path.is_file():
        raise ValueError(f"Expected a task file: {path}")
    events = list(read_file(path, 0, now, stats, task=True))
    if (stats.incomplete or not events or any(
            e.reason or e.boundary or e.account != account or e.plan != plan or e.model != model for e in events)):
        raise ValueError(f"Expected one complete {model} task on {plan} with eligible usage.")
    total = sum(e.credits for e in events)
    if total <= 0:
        raise ValueError(f"No measurable {model} task usage.")
    return total, any(e.unknown_speed for e in events)


@dataclass
class Result:
    label: str
    status: str
    code: int
    value: str = ""
    detail: str = ""


def compare(other, runs, stats, now, assume_standard, tasks=None):
    label = "Task" if tasks else "Equal tokens" if other == SOL else "Astra 3x"
    missing = [m for m in (NEW, other) if not runs[m]]
    if missing:
        return Result(label, "INSUFFICIENT_DATA", 2, detail="No qualifying run for " + " and ".join(missing))
    new, ref = runs[NEW][-1], runs[other][-1]
    pool_ratio = new.pool / ref.pool
    warnings = []
    if min(new.span, ref.span) < 5:
        warnings.append("Less than 5 percentage points observed.")
    if stats.incomplete:
        warnings.append("Malformed records or duplicate sessions.")
    if min(new.last.ts, ref.last.ts) < now - 28 * DAY:
        warnings.append("Measurement older than 28 days.")
    unknown = new.unknown_speed or ref.unknown_speed or (tasks and any(t[1] for t in tasks))
    if unknown and not assume_standard:
        warnings.append("Speed missing. Confirm Standard with --assume-standard only if known.")
    for model in (NEW, other):
        group = runs[model]
        if len(group) > 1:
            previous, latest = group[-2:]
            if max(previous.pool, latest.pool) > 1.5 * min(previous.pool, latest.pool):
                warnings.append(f"Latest two {model} pool estimates differ by over 1.5x.")
    if other == SOL:
        # Cost in weekly percentage points for Astra divided by Sol's cost.
        cost = (tasks[0][0] / tasks[1][0] if tasks else 4) / pool_ratio
        detail = f"Break-even: Astra can use {pool_ratio / 4:.1%} of Sol's weighted tokens."
        if tasks:
            detail += (f" Task shares: Astra {100 * tasks[0][0] / new.pool:.4g}%,"
                       f" Sol {100 * tasks[1][0] / ref.pool:.4g}%.")
        status = "SIMILAR" if 0.9 <= cost <= 1.1 else "SOL_USES_LESS" if cost > 1 else "ASTRA_USES_LESS"
        value = f"{cost:.4g}x weekly cost"
        if status != "SIMILAR" and float(f"{cost:.4g}") in (0.9, 1.1):
            value = f"{cost}x weekly cost"
        code = 0
    else:
        status, code = "NEAR_3X", 0
        if pool_ratio < TARGET * (1 - TOLERANCE):
            status, code = "BELOW_3X", 1
        elif pool_ratio > TARGET * (1 + TOLERANCE):
            status = "ABOVE_3X"
        value = f"{pool_ratio:.4g}x allowance"
        if status != "NEAR_3X" and float(f"{pool_ratio:.4g}") in (2.7, 3.3):
            value = f"{pool_ratio}x allowance"
        detail = "Reference band: 2.7x to 3.3x."
    if warnings:
        return Result(label, "INCONCLUSIVE", 2, value, detail + " " + " ".join(warnings))
    return Result(label, status, code, value, detail)


def report(args, stats, plan, runs, results):
    if not args.quiet:
        print("GPT-6.3 Astra vs " + {"sol": "GPT-6.2 Sol", "astra": "GPT-6.2 Astra",
                                    "both": "GPT-6.2 Sol / GPT-6.2 Astra"}[args.compare])
        print(f"Plan: {plan or 'unknown'}   Range: {args.range}   Minimum span: {args.min_delta:g} points")
        if not stats.files:
            print("No JSONL files found. Check --sessions-dir.")
        elif not plan:
            print("No recognised current plan. Check --tier and --range.")
    for result in results:
        line = f"{result.label}: {result.value + ' ' if result.value else ''}{result.status}"
        if not args.no_color and sys.stdout.isatty():
            line = f"\033[{[32, 31, 33][result.code]}m{line}\033[0m"
        print(line)
        if not args.quiet:
            print("  " + result.detail)
    if not args.quiet:
        print("\nLatest qualifying runs (*) in UTC")
        for model in (NEW, SOL, OLD):
            group = runs[model]
            if model != NEW and args.compare != "both" and (args.compare == "sol") != (model == SOL):
                continue
            info = f"{model}: {len(group)} qualifying runs"
            if not group:
                info += f" (largest usable span: {stats.best_span[model]:g} points)"
            print(info)
            for run in group if args.verbose else group[-1:]:
                marker = "*" if run is group[-1] else " "
                print(f" {marker} {date(run.first.ts)} to {date(run.last.ts)}"
                      f"   {run.credits:,.2f} credits / {run.span:g} points"
                      f"   {run.pool:,.2f} credits/week")
        print("Local estimates only. Missing activity can skew results. Quality is not measured.")
        if args.assume_standard:
            print("Standard speed assumed for missing metadata.")
        if args.verbose:
            print(f"Sessions: {args.sessions_dir} ({stats.files} JSONL files)")
            for label, count in sorted(stats.skipped.items()):
                print(f"  {label}: {count}")
    return max(r.code for r in results)


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(3, f"{self.prog}: error: {message}\n")


def main():
    parser = Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--version", action="version", version=f"astra-ratio {VERSION}")
    parser.add_argument("--range", default="28d", help="event age, e.g. 14d or all (default: 28d)")
    parser.add_argument("--sessions-dir", type=Path, default=Path("~/.codex/sessions"), help="session log directory")
    parser.add_argument("--tier", default="auto", choices=["auto", *PLANS], help="plan filter (default: latest)")
    parser.add_argument("--min-delta", type=float, default=10, help="minimum percentage points per run (default: 10)")
    parser.add_argument("--assume-standard", action="store_true", help="confirm Standard for missing speed metadata")
    parser.add_argument("--compare", choices=["both", "sol", "astra"], default="both", help="select comparisons")
    parser.add_argument("--tasks", nargs=2, type=Path, metavar=("ASTRA_LOG", "SOL_LOG"),
                        help="compare two dedicated JSONL task sessions instead of equal tokens")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("-q", "--quiet", action="store_true", help="print only the result")
    modes.add_argument("-v", "--verbose", action="store_true", help="show earlier runs and exclusion counts")
    parser.add_argument("--no-color", action="store_true", help="disable terminal colors")
    args = parser.parse_args()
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
    try:
        args.sessions_dir = args.sessions_dir.expanduser()
        if not args.sessions_dir.is_dir():
            raise OSError(f"Cannot access sessions directory: {args.sessions_dir}")
        events = load(args.sessions_dir, cutoff, now, stats)
    except (OSError, RuntimeError) as error:
        print(f"astra-ratio: {error}", file=sys.stderr)
        return 4
    plan = PLANS.get(args.tier)
    if args.tier == "auto" and events:
        plan = PLANS.get(events[-1].plan)
    runs = measure(events, plan, args.min_delta, stats)
    results = []
    if args.compare != "astra":
        tasks = None
        if args.tasks and events and plan:
            try:
                tasks = [task_usage(path, model, plan, now, events[-1].account)
                         for path, model in zip(args.tasks, (NEW, SOL))]
            except (OSError, RuntimeError, ValueError) as error:
                print(f"astra-ratio: {error}", file=sys.stderr)
                return 4
        if args.tasks and tasks is None:
            results.append(Result("Task", "INSUFFICIENT_DATA", 2, detail="No reference plan available."))
        else:
            results.append(compare(SOL, runs, stats, now, args.assume_standard, tasks))
    if args.compare != "sol":
        results.append(compare(OLD, runs, stats, now, args.assume_standard))
    return report(args, stats, plan, runs, results)


if __name__ == "__main__":
    raise SystemExit(main())
