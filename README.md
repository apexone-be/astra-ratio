# astra-ratio

astra-ratio checks whether **GPT-6.3 Astra provides about 3× the included usage of GPT-6.2 Astra** on the same plan at Standard speed. It reads your existing Codex logs, so you can check the claim without running benchmark turns. Use `--compare sol` for the separate Astra–Sol comparison.

## Quick start

Clone the repository with Git, or download it from GitHub.

```bash
git clone https://github.com/apexone-be/astra-ratio.git
cd astra-ratio
```

Use Python 3.9 or later. Python 3.14 and later can read compressed Codex sessions using the standard library. On Python 3.9–3.13, install the `zstd` executable if your session directory contains `.jsonl.zst` files. Open a terminal in the downloaded or cloned folder.

**macOS or Linux**

```bash
python3 astra-ratio.py
```

**Windows**

```powershell
py -3 astra-ratio.py
```

To run the checkout with [uvx](https://docs.astral.sh/uv/guides/tools/), use `uvx --from . astra-ratio`. To install the command in an active Python virtual environment, run `python -m pip install .`, then use `astra-ratio`. Both examples run from the project directory. On macOS and Linux, `./astra-ratio.py` also works when the file is executable.

The script streams plain `.jsonl` and compressed `.jsonl.zst` sessions from `~/.codex/sessions` and its sibling `archived_sessions` directory. If both forms of the same file are present in one directory, it uses the plain file. It makes no network requests, needs no API key and spends no model quota. Verbose output includes the sessions path. Keep your logs private.

## Reading the results

An illustrative run of `python3 astra-ratio.py -q` with sufficient Standard-speed data prints:

```text
Astra 3x: 3x allowance [2.854x–3.154x] NEAR_3X | Reset 2027-01-05 06:06:06+00:00
```

The report lists each observed Astra reset window, identified by its scheduled reset time in UTC. The brackets show the range supported by completed-turn meter readings from that window. Both Astra models need enough usable movement within the same window for a verdict. Use `-v` for individual stretches, ranges by effort and excluded readings. Use `--compare both` to request both comparisons explicitly.

If you rarely use one of the Astra models, expect `INSUFFICIENT_DATA`. The report shows each model’s progress toward the minimum. You can rerun the check after ordinary work adds more evidence.

## Comparing Astra with Sol

Run `python3 astra-ratio.py --compare sol` to compare weekly quota shares for identical input, cached input and output token counts. The report includes the token usage at which Astra would break even with Sol.

Identical prompts can produce different amounts of work. To compare actual token consumption, use two existing, dedicated `.jsonl` or `.jsonl.zst` session files, one per model. Replace the example paths with your files, **Astra first**.

```bash
python3 astra-ratio.py --compare sol --tasks ./astra.jsonl ./sol.jsonl
```

Choose fresh, single-model sessions that started from equivalent context and reached the same acceptance criteria. Include retries and corrections. Check the results yourself for quality. The script compares the entire recorded usage in each file and cannot identify which answer was better. Work in separate subagent files is outside the task totals.

For each task, the report shows total input tokens, how many were cached, output tokens and the equivalent credits at Standard rates. These figures are available without qualifying weekly history. The report adds weekly shares only when the task files and a reliable allowance estimate match the selected plan and account. A missing or inconclusive weekly estimate still returns exit code 2.

The task files can be outside the history directory. Use matching account and plan metadata where available. Forked tasks, Persistent tasks and explicitly non-Standard tasks are excluded. Avoid running extra tasks solely to fill the meter.

## Running a paired coding benchmark

The opt-in runner requires Git and a Codex app-server that exposes both models with your ChatGPT sign-in. Run it from the repository you want to test. Write the task in a local file, pass its path to `--prompt`, and put the shared test command last. The example uses a Python project and the current Git commit, which is the default.

```bash
python3 /path/to/astra-ratio/astra-ratio.py benchmark --prompt ./my-task.md --test python3 -m unittest discover -s tests
```

The runner previews the commit and settings and waits for you to type `yes`. It runs Astra and Sol sequentially in separate clean checkouts of that commit at Standard speed. Reasoning defaults to High. Use `--effort medium` before `--test` to run both at Medium. It runs the same test command in each checkout and saves the changes, test logs, wall-clock time, token counts, and Standard-rate credit equivalents in the printed results directory. It checks that `tests` remains unchanged before running the suite. Supply `--test-path PATH` before `--test` for a different test layout, repeating it for fixtures or test configuration as needed. The regular log analysis and `--tasks` remain offline.

The report shows the five-hour and weekly account meters separately from Standard-rate credits. It records the displayed percentages before and shortly after each model turn, ahead of the local test command. Keep other account activity paused if you want to attribute meter movement to the trial. A missing bucket, changed reset, or backwards reading is reported separately. An unchanged display means no visible change at the meter's precision. A displayed change is account-wide and may include other activity or delayed updates.

Use `--desktop` before `--test` to connect through `codex app-server proxy` if your installation exposes a compatible running local server. The runner checks the account and model catalog before starting a turn. Inference depends on model access on that host.

If the models are available only in the Desktop UI, use `--manual-desktop` before `--test`. The runner gives you each checkout and a shared prompt file. Start a fresh Desktop chat in that checkout, select the requested model and effort at Standard speed, and follow the terminal prompts to capture the meters and supply the completed turn's local rollout. Use the same ChatGPT account as your CLI sign-in. The runner checks the checkout, model, effort, timing and any recorded speed before running the shared tests.

Both CLI modes show progress on stderr. The default updates one line in a terminal and emits stage lines when redirected. Use `--verbose` for line-by-line detail or `--quiet` to suppress progress. Benchmark consent is still required in quiet mode.

## If you get no verdict

- **INSUFFICIENT_DATA** means at least one model has too little combined meter movement between completed turns. By default, each model needs 10 percentage points across its usable stretches. For the Astra check, those points must come from the same reset window for both models.
- **INCONCLUSIVE** means the crossings could not bound an allowance, the range spans more than one verdict, or a reliability check failed. The report names the affected model and gives the bounds that conflict, the date of stale evidence or the number of stretches with unconfirmed speed, where applicable. If you know all relevant work used Standard speed, `--assume-standard` can confirm missing speed metadata. It cannot override an explicitly recorded non-Standard speed.
- If the model picker or your history lacks GPT-6.2 Astra, the 3× check cannot be made. The Sol comparison still works independently. Neither `gpt-6-astra` nor `gpt-6-sol` substitutes for a 6.2 model.

## Options

| Option | Default | Effect |
| --- | --- | --- |
| `--compare both/sol/astra` | `astra` (`sol` with `--tasks`) | Select both results or a single comparison |
| `--tasks ASTRA_LOG SOL_LOG` | Off | Show both tasks' token counts and Standard-rate credit equivalents, and weekly shares when supported |
| `--range Nd` or `--range all` | `28d` | Filter history by event timestamp, from 1 to 999999 days or all history |
| `--sessions-dir PATH` | `~/.codex/sessions` | Recursively scan plain and compressed JSONL. A directory named `sessions` also includes its sibling `archived_sessions` |
| `--tier PLAN` | `auto` | Latest observed plan or an explicit plan listed below |
| `--min-delta N` | `10` | Minimum combined percentage points per model, greater than 0 and at most 100 |
| `--assume-standard` | Off | Confirm Standard speed where metadata is missing |
| `-q`, `--quiet` | Off | One line per Astra reset window or Sol comparison |
| `-v`, `--verbose` | Off | Show completed-turn stretches, effort ranges, mid-turn diagnostics and exclusion counts |
| `--no-color` | Off | Disable terminal colours. Redirected output is always plain |
| `-h`, `--help` | | Show help |
| `--version` | | Print the version |

Supported plans are `plus`, `prolite` (`pro100`), `pro` (`pro200`) and `promax` (`pro500`). Unknown plans do not fall back to Pro 100. Quiet and verbose modes are mutually exclusive. The former `--baseline` and `--min-sol-cr` options no longer apply.

## Status and exit codes

| Code | Status | Meaning |
| ---: | --- | --- |
| 0 | `ASTRA_USES_LESS`, `SIMILAR`, `SOL_USES_LESS` | Astra weekly cost below 0.9×, from 0.9× through 1.1×, or above 1.1× Sol's |
| 0 | `NEAR_3X`, `ABOVE_3X` | Astra allowance ratio from 2.7× through 3.3×, or above 3.3× |
| 1 | `BELOW_3X` | Astra allowance ratio below 2.7× |
| 2 | `INSUFFICIENT_DATA`, `INCONCLUSIVE` | No reliable verdict for at least one requested comparison |
| 3 | Argument error | Check syntax and numeric ranges |
| 4 | Input error | Check directory access, file paths and task eligibility |

The latest observed Astra window determines the Astra exit code. With `--compare both`, the higher of the Sol and latest Astra exit codes wins. For scripts interested only in cost, use `--compare sol -q`. All three cost verdicts return 0. Errors go to stderr. Classification uses unrounded values. The ±10% bands are project conventions, not official thresholds or statistical confidence intervals.

## How it works

<details>
<summary>Measurement rules, formulas and worked example</summary>

### Choose comparable observations

The script reads model, effort and speed information from `turn_context` (only explicit `standard` confirms speed automatically) and token usage from `event_msg` records of type `token_count`. It uses the latest account metadata and the selected plan. When account identifiers are absent, keep different accounts in separate directories. It ignores automatic review events and looks for a Codex or unspecified limit ID with a 10,080-minute primary or secondary bucket. A numeric zero credit balance is required. This is a conservative proxy for included usage, not proof of how a request was billed.

A stretch consists of consecutive eligible snapshots of one model and reasoning effort. A model, effort or plan change starts a new stretch. Ineligible events and weekly resets also break it. The estimator takes the last usage snapshot before a matching turn completion marker. The first completed turn sets the baseline and the estimate counts eligible usage between subsequent completed-turn readings. A fall between those readings starts a new stretch. Aborted turns and logs without matching completion markers provide no completed-turn readings. For a dedicated task file the first request counts.

The script checks token deltas against request totals when both are available. Ambiguous changes break the stretch. A stretch can continue across a `codex-auto-review` safety check when its surrounding usage snapshots remain eligible. These reviews are free with a ChatGPT sign-in. Readings at 100% break the stretch because the meter can stop rising at its cap. Turns that record `effort: persistent` are excluded from both the allowance and task calculations. The exclusion depends on that marker being present in the logs. [Using Codex with your ChatGPT plan](https://help.openai.com/en/articles/11369540-using-codex-with-your-chatgpt-plan)

For each model on the selected account and plan, the script remembers the highest eligible reading at each weekly reset timestamp. A reading below that mark breaks the stretch. When the meter catches up, the next reading establishes a fresh baseline, so a rebound does not count as usage. Verbose output labels these readings `[STALE METER]`. Persistent readings have a separate high-water mark for diagnostics and do not affect the allowance estimate.

### Convert tokens to a common unit

These Standard rates in credits per million tokens come from the [OpenAI personal-plan rate card](https://help.openai.com/en/articles/12642688-chatgpt-rate-card-for-plus-pro-and-business). The rates normalise work. The observed percentage changes estimate included allowance.

| Model | Uncached input | Cached input | Output |
| --- | ---: | ---: | ---: |
| `gpt-6.3-astra` | 200 | 10 | 1,000 |
| `gpt-6.2-astra` | 200 | 10 | 1,000 |
| `gpt-6.2-sol` | 50 | 2.5 | 250 |

Subtract cached input from total input. Multiply each category by its rate, sum the products and divide by one million. For equal token counts, Astra costs four times as many Standard credits as Sol. Weighted tokens reflect the different rates of the three categories.

### Estimate weekly consumption

The script treats each displayed percentage as a band one percentage point wide. For example, if the meter still reads 8% after 410 credits and first reads 9% after 450 credits, the crossing lies between those observations under the meter model. The earliest and latest completed-turn credit totals at each displayed level constrain how much one percentage point costs. Each stretch gets its own starting offset, so the script can combine constraints across separate stretches without counting any usage between them. The diagnostic calculation also checks mid-turn readings and flags stretches with conflicting ranges. Those diagnostics do not affect the completed-turn estimate.

The point estimate starts with total credits divided by total displayed movement, expressed in credits per week. It stays within the common range allowed by the crossings. The examples below show the point calculation for 10 displayed points per model.

| Model | Credits over 10 points | Estimated weekly pool |
| --- | ---: | ---: |
| 6.3 Astra | 3,600 | 36,000 |
| 6.2 Sol | 1,200 | 12,000 |
| 6.2 Astra | 1,200 | 12,000 |

- **Equal tokens:** 4 × 12,000 ÷ 36,000 = **1.333×** the weekly cost for Astra versus Sol.
- **Break-even:** 36,000 ÷ (4 × 12,000) = **75%** of Sol's weighted tokens.
- **Paired tasks:** Divide each task's credits by its model's weekly pool. Divide Astra's share by Sol's. For example, 5 Astra credits versus 2.5 Sol credits gives (5 ÷ 36,000) ÷ (2.5 ÷ 12,000) ≈ **0.667×**. In this example Astra finishes with less allowance because it uses half the weighted tokens.
- **Astra 3× check:** 36,000 ÷ 12,000 = **3×**. Both numbers here come from Astra runs. No fixed baseline or Sol measurement enters this check.

### Reliability checks

The script checks whether the Medium and High meter ranges overlap once each has at least five observed points. It reports when there is too little evidence, when a range is unbounded, or when the readings disagree. The Astra check intersects ranges only within each reset window. The Sol comparison can still use stretches across windows. With `-v`, conflicting stretches are marked `[CONFLICT]`.

When `thread_history_1.sqlite` and `state_5.sqlite` are available beside the sessions directory, the script reads them in read-only mode. It excludes intervals that overlap a same-account turn with missing JSONL or that include recorded turns running concurrently in separate threads, including subagents. Identified free safety reviews are skipped. The estimate restarts at the next reading, and verbose output labels the exclusions `[MISSING JSONL OVERLAP]` or `[CONCURRENT TURNS]`. The Astra check withholds a verdict when the SQLite check is unavailable. The Sol comparison can still use JSONL alone. SQLite coverage is limited to turns with recorded start and end times.

The script withholds a verdict when the comparison range spans multiple verdicts, speed is unconfirmed, either model has fewer than five combined points or its latest contributing stretch ends more than 28 days ago, or the logs contain malformed usage records or duplicate session IDs. The reported range reflects meter resolution and observed timing under the model. It is not a statistical confidence interval.

</details>

## Limitations

The weekly meter covers more than one local session. [Shared ChatGPT and Codex activity](https://help.openai.com/en/articles/20001625-understanding-chatgpt-and-codex-shared-usage-limits), remote work, speed changes, delayed meter updates, missing logs and overlapping requests can skew results. A single run per model is enough for an estimate but gives little evidence of consistency. Runs can come from different dates and different workloads. This tool cannot verify a provider-wide policy or determine intent.

## Tests

Run `python3 -m unittest discover -s tests -v` from the project directory. Tests generate synthetic logs in temporary directories.
