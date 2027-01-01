# astra-ratio

Which model uses less of your weekly Codex allowance for the work you do? This local Python script compares **GPT-6.3 Astra with GPT-6.2 Sol** first. It also checks whether **GPT-6.3 Astra provides about 3× the included usage of GPT-6.2 Astra** on the same plan at Standard speed.

These are separate questions. [OpenAI's published 3× comparison](https://help.openai.com/en/articles/20001275-agentic-tools-in-chatgpt) is between the two Astra versions. A 3× result alone tells you nothing about Sol.

## Quick start

Use Python 3.9 or later. The script uses only the standard library. Open a terminal in the folder containing `astra-ratio.py`.

**macOS or Linux**

```bash
python3 astra-ratio.py
```

**Windows**

```powershell
py -3 astra-ratio.py
```

If necessary, [install Python](https://www.python.org/downloads/). With [uv](https://docs.astral.sh/uv/) you can also run `uv run --python 3.12 astra-ratio.py`. On macOS and Linux, `./astra-ratio.py` works when the file is executable.

The script reads local Codex sessions under `~/.codex/sessions`. It makes no network requests, needs no API key and spends no model quota. Verbose output includes the sessions path. Keep your logs private.

## Reading the results

An illustrative run of `python3 astra-ratio.py -q` with sufficient Standard-speed data prints:

```text
Equal tokens: 1.333x weekly cost SOL_USES_LESS
Astra 3x: 3x allowance NEAR_3X
```

- **Weekly cost** compares fractions of your included weekly allowance, not money. Lower is better for 6.3 Astra. In this example it uses about 33% more than 6.2 Sol for identical input, cached input and output token counts. Astra breaks even if it completes the work with 75% of Sol's weighted tokens.
- **Allowance** compares estimated full weekly pools for 6.3 Astra and 6.2 Astra. Higher is better for 6.3. Here the newer model provides three times the estimated allowance.

Use `--compare sol` or `--compare astra` to see just one comparison. Use `-v` to inspect earlier runs, dates, sample sizes and exclusions.

## Comparing the same task

Identical prompts can produce different amounts of work. To compare actual token consumption, use two existing, dedicated JSONL session files, one per model. Replace the example paths with your files, **Astra first**.

```bash
python3 astra-ratio.py --compare sol --tasks ./astra.jsonl ./sol.jsonl
```

Choose fresh, single-model sessions that started from equivalent context and reached the same acceptance criteria. Include retries and corrections. Check the results yourself for quality. The script compares the entire recorded usage in each file and cannot identify which answer was better. Work in separate subagent files is outside the task totals.

The two task files supply token counts. You still need qualifying usage history for both models to translate those counts into weekly allowance shares. The task files can be outside the history directory. They must match the selected plan and account metadata and contain eligible usage. Forked task files are rejected. Avoid running extra tasks solely to fill the meter.

## If you get no verdict

- **INSUFFICIENT_DATA** means a comparison lacks a qualifying run. The summary shows the largest usable span for a missing model. Look at `-v` for exclusions. Each model normally needs a continuous stretch of at least 10 percentage points of weekly usage. The two stretches can be in different weeks. Use normal work at Standard speed, preferably without simultaneous activity on other devices. A single short prompt rarely supplies enough evidence.
- **INCONCLUSIVE** means an estimate is available but a reliability check failed. The number is diagnostic. If the only issue is missing speed metadata and you know that all relevant work used Standard speed, add `--assume-standard`. It cannot override an explicitly recorded non-Standard speed.
- If the model picker or your history lacks GPT-6.2 Astra, the 3× check cannot be made. The Sol comparison still works independently. Neither `gpt-6-astra` nor `gpt-6-sol` substitutes for a 6.2 model.

## Options

| Option | Default | Effect |
| --- | --- | --- |
| `--compare both/sol/astra` | `both` | Select both results or a single comparison |
| `--tasks ASTRA_LOG SOL_LOG` | Equal tokens | Use two task files for the Sol comparison |
| `--range Nd` or `--range all` | `28d` | Filter history by event timestamp, from 1 to 999999 days or all history |
| `--sessions-dir PATH` | `~/.codex/sessions` | Recursively scan JSONL files here |
| `--tier PLAN` | `auto` | Latest observed plan or an explicit plan listed below |
| `--min-delta N` | `10` | Minimum percentage points per run, greater than 0 and at most 100 |
| `--assume-standard` | Off | Confirm Standard speed where metadata is missing |
| `-q`, `--quiet` | Off | One line per requested comparison |
| `-v`, `--verbose` | Off | Show all qualifying runs and exclusion counts |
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

With both results, the higher exit code wins. For scripts interested only in cost, use `--compare sol -q`. All three cost verdicts return 0. Errors go to stderr. Classification uses unrounded values. The ±10% bands are project conventions, not official thresholds or statistical confidence intervals.

## How it works

<details>
<summary>Measurement rules, formulas and worked example</summary>

### Choose comparable observations

The script reads model and speed information from `turn_context` (only explicit `standard` confirms speed automatically) and token usage from `event_msg` records of type `token_count`. It uses the latest account metadata and the selected plan. When account identifiers are absent, keep different accounts in separate directories. It ignores automatic review events and looks for a Codex or unspecified limit ID with a 10,080-minute primary or secondary bucket. A numeric zero credit balance is required. This is a conservative proxy for included usage, not proof of how a request was billed.

A run consists of consecutive eligible snapshots of one model. Model or plan changes, ineligible events, falling percentages and reset times more than 120 seconds from the run's initial reset start a new measurement or interrupt the current one. The first snapshot establishes the starting percentage. Its own request is excluded from the run's credits. For a dedicated task file the first request counts.

The script skips repeated cumulative counters, checks changes in raw input, cached and output counters against the latest request when both exist, and converts the change at the current model's rates. It can use the latest request alone when totals are absent. An ambiguous change interrupts the run. The latest qualifying run per model supplies the comparison. Earlier runs remain visible in verbose mode.

### Convert tokens to a common unit

These Standard rates in credits per million tokens come from the [OpenAI personal-plan rate card](https://help.openai.com/en/articles/12642688-chatgpt-rate-card-for-plus-pro-and-business). The rates normalise work. The observed percentage changes estimate included allowance.

| Model | Uncached input | Cached input | Output |
| --- | ---: | ---: | ---: |
| `gpt-6.3-astra` | 200 | 10 | 1,000 |
| `gpt-6.2-astra` | 200 | 10 | 1,000 |
| `gpt-6.2-sol` | 50 | 2.5 | 250 |

Subtract cached input from total input. Multiply each category by its rate, sum the products and divide by one million. For equal token counts, Astra costs four times as many Standard credits as Sol. Weighted tokens reflect the different rates of the three categories.

### Estimate weekly consumption

For each model, divide the run's credits by its observed fraction of a week's allowance. For example, a rise from 15% to 25% is 10 percentage points, or 0.10.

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

The script withholds a verdict when speed is unconfirmed, a selected run spans fewer than five points or ends more than 28 days ago, the latest two qualifying pool estimates for either compared model differ by a factor above 1.5, or the scan detects malformed usage records or duplicate session IDs. These checks are heuristics. Lowering `--min-delta` can change which run is selected.

</details>

## Limitations

The weekly meter covers more than one local session. [Shared ChatGPT and Codex activity](https://help.openai.com/en/articles/20001625-understanding-chatgpt-and-codex-shared-usage-limits), remote work, speed changes, delayed meter updates, missing logs and overlapping requests can skew results. A single run per model is enough for an estimate but gives little evidence of consistency. Runs can come from different dates and different workloads. This tool cannot verify a provider-wide policy or determine intent.

## Tests

Run `python3 -m unittest discover -s tests -v` from the project directory. Tests generate synthetic logs in temporary directories.
