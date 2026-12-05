# Evals

Small, committed evaluation harnesses for Kokoro Studio. They exist
so that "it works better now" can be checked against numbers in git
history instead of impressions. There are two harnesses:

| Harness | Command | Measures |
|---|---|---|
| Text normalisation | `python -m evals.run_evals` | The deterministic TTS-prep stage (below) |
| Story Forge pipeline | `python -m evals.story_evals` | The LLM story pipeline end to end (further below) |

## Story Forge pipeline eval (`story_evals.py`)

Runs `StoryForgePipeline.run_full_pipeline` end to end on fixed cases
and checks the pipeline's own output contract: every expected stage
completes, a final script exists, `word_count` agrees with the
script, the word count sits inside the pipeline's duration envelope,
`estimated_duration` is consistent, a cold-open hook is selected, the
publish pack has titles, and the script came from the generation path
rather than the undersized-draft safety fallback.

**Modes — read before quoting any number from `STORY_RESULTS.md`:**

- **STUB mode** (default, no `GEMINI_API_KEY`): the LLM is a
  deterministic stub returning schema-valid canned payloads and a
  fixed story of the requested length. Results measure *pipeline
  contract compliance only* — never model story quality. The
  pipeline-reported `quality_score` in this mode is the stub's canned
  value and is labelled as such in the output. Stub mode also checks
  determinism (two runs, byte-identical scripts).
- **LIVE mode** (`GEMINI_API_KEY` set in the environment or
  `backend/.env`): the real Gemini client runs the same checks
  against genuine model output — a smoke test, not a quality
  benchmark; determinism is skipped.

The theme tracker is neutralised during runs, so the harness is
re-runnable and never marks themes as used. Results land in
`evals/STORY_RESULTS.md`; the command exits non-zero on any failed
check.

## Text normalisation eval (`run_evals.py`)

The deterministic TTS-prep stage — `app.services.kokoro_service._normalize_numbers`,
which turns digits into spoken words before synthesis:

- **Correctness** — exact match of the normalised output against
  hand-written gold expectations (`gold.json`) over 10 fixed narration
  samples (`samples.json`): years spoken as years in year contexts
  ("in 2024" → "in twenty twenty four") while bare quantities stay
  cardinal ("2000 items" → "two thousand items"), ordinals, fractions,
  phone numbers, money, decimals, percentages, times.
- **Latency** — wall-clock per normalisation call (mean of 25 runs per
  sample, plus mean/p50/p95 across samples).
- **Cost per finished video** — a documented estimate model
  (narration pace, CPU-seconds per spoken word, core-hour price).
  The assumptions are printed in `RESULTS.md`; the TTS model itself
  is not executed by this harness, and no LLM provider is called.

## Run it

From the repository root, in an environment with the backend
requirements installed (the harness imports the real service module):

```sh
python -m evals.run_evals
```

This regenerates `evals/RESULTS.md` and exits non-zero if any sample
misses its gold expectation.

## Adding a sample

1. Add the raw narration text to `samples.json` with a unique `id`.
2. Write the expected spoken form in `gold.json` under the same `id`,
   derived from the spoken-form rules — not by copying current output.
3. Re-run the harness. If the run fails, either the code or the gold
   is wrong; fix the one that is, and say which in the commit message.
