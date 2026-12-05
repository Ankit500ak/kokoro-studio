"""Eval harness: Story Forge pipeline, end to end.

``run_evals`` measures the deterministic text-normalisation stage.
This harness measures the Story Forge *pipeline* around the LLM:
session creation, the stage sequence (classification -> hooks ->
retention plan -> architecture -> draft -> unified polish -> quality
scoring -> publish pack), and the pipeline's own output contract:

* every expected stage completes,
* a final script exists and ``word_count`` agrees with it,
* the word count sits inside the pipeline's own duration envelope
  (``_bound_story_length`` cap and the run's undersized-draft floor),
* ``estimated_duration`` is consistent with the word count,
* a cold-open hook is selected and the publish pack has titles,
* the script was produced by the generation path, not by the
  undersized-draft safety fallback,
* (stub mode) the whole run is deterministic: two runs of the same
  case produce byte-identical scripts.

MODES - read this before quoting any number from STORY_RESULTS.md:

* **STUB mode** (default; no GEMINI_API_KEY configured): the LLM is a
  deterministic stub (schema-valid canned payloads + a fixed story of
  the requested length). The checks above measure *pipeline contract
  compliance only*. They say nothing about real model output quality,
  and the pipeline-reported ``quality_score`` in this mode is the
  stub's canned value - it is recorded for completeness and is NOT a
  quality measurement.
* **LIVE mode** (GEMINI_API_KEY set in the environment or
  backend/.env): the real Gemini client runs. The same contract
  checks then exercise genuine model output end to end, but a single
  run per case is still a smoke test, not a quality benchmark;
  the determinism check is skipped (model output is not
  deterministic).

The theme tracker is neutralised for the duration of the run
(``is_theme_used``/``mark_theme_used`` are patched out) so evals are
re-runnable and never pollute the used-themes database.

Usage (from the repository root, backend requirements installed):

    python -m evals.story_evals

Writes ``evals/STORY_RESULTS.md`` and exits non-zero if any check
fails.
"""

import asyncio
import copy
import hashlib
import json
import os
import re
import sys
import time
from datetime import date
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
EVALS_DIR = Path(__file__).resolve().parent
BACKEND_DIR = REPO_ROOT / "backend"

CASES = [
    {"theme": "the lighthouse keeper who found a door in the sea", "target_duration": 120},
    {"theme": "the night train passenger who vanished between stations", "target_duration": 60},
]

_SENTENCE_BANK = [
    "I never told anyone what I found that night.",
    "The air smelled of salt and old iron.",
    "My hands were shaking before I understood why.",
    "Nobody believed me when I finally spoke about it.",
    "There was one detail I could not explain to anyone.",
    "I kept the photograph hidden for eleven years.",
    "Every sound in the building seemed to stop at once.",
    "The letter arrived three days after the funeral.",
    "I counted the steps twice and got a different number.",
    "Someone had been there minutes before me.",
    "The door was locked from the inside, and that was impossible.",
    "I promised myself I would never go back.",
    "But then the phone rang at exactly midnight.",
    "The voice on the line knew my childhood nickname.",
    "I ran until my lungs burned and the road disappeared.",
    "When I turned around, the light was on again.",
    "The truth was smaller and worse than I had imagined.",
    "I understood then that the warning had been real.",
    "Nobody was supposed to find that room.",
    "I still hear the knocking on quiet nights.",
    "The evidence had been in front of me the whole time.",
    "I made the call I had been avoiding for years.",
    "And that was when everything finally changed.",
    "I never saw the stranger again after that night.",
]


def _build_story(target_words: int) -> str:
    """Deterministic story of at least ``target_words`` words."""
    sentences = []
    words = 0
    i = 0
    while words < target_words:
        s = _SENTENCE_BANK[i % len(_SENTENCE_BANK)]
        sentences.append(s)
        words += len(s.split())
        i += 1
    return " ".join(sentences)


def _parse_target_words(system_prompt: str, user_prompt: str) -> int:
    m = re.search(r"At least (\d+) words", user_prompt)
    if m:
        return int(m.group(1))
    for text in (system_prompt, user_prompt):
        m = re.search(r"(\d+)\s*words", text)
        if m:
            return int(m.group(1))
    return 360


class StubGeminiClient:
    """Deterministic stand-in for GeminiClient.

    Structured stages get the client's own schema-valid default
    payloads; text generation returns a fixed story sized to the
    length the prompt asks for, and the polish stage gets its input
    draft back unchanged (a perfect-preserving rewrite).
    """

    def __init__(self):
        from app.services.gemini_client import GeminiClient

        self.api_key = "stub-key"
        # stage_with_fallback watches these counters to tell AI success
        # from fallback; a client without them fails every stage.
        self.parse_failures = 0
        self.successful_parses = 0
        self._defaults = GeminiClient()

    async def generate(self, system_prompt="", user_prompt="", **kwargs):
        if "Complete draft to improve:" in user_prompt:
            draft = user_prompt.split("Complete draft to improve:", 1)[1]
            draft = draft.split("\n\nPerform tense correction", 1)[0].strip()
            return draft
        return _build_story(_parse_target_words(system_prompt, user_prompt))

    async def generate_structured(self, schema_key=None, **kwargs):
        return copy.deepcopy(self._defaults._get_default_payload(schema_key))


def _make_pipeline(live: bool):
    from app.services.auto_gen.story_forge import StoryForgePipeline

    pipeline = StoryForgePipeline()
    if not live:
        pipeline.client = StubGeminiClient()
    return pipeline


def _isolate_theme_tracker():
    import importlib

    # NOTE: `from app.services.auto_gen import story_forge` binds the
    # singleton *instance* (the package __init__ re-exports it under the
    # module's name), so import the module itself before patching.
    forge_module = importlib.import_module("app.services.auto_gen.story_forge")

    forge_module.is_theme_used = lambda theme, db=None: False
    forge_module.mark_theme_used = lambda **kwargs: None


async def _run_case(case, live):
    pipeline = _make_pipeline(live)
    start = time.perf_counter()
    result = await pipeline.run_full_pipeline(
        case["theme"], target_duration=case["target_duration"]
    )
    elapsed = time.perf_counter() - start
    return result, elapsed


def _check_case(case, result, live):
    from app.core.config import settings

    target = case["target_duration"]
    words = len(result.final_script.split()) if result.final_script else 0
    floor = max(80, int(target * 3 * 0.5))
    cap = max(80, int(target * 3 * 1.2))
    expected_stages = {1, 2, 3, 4, 5, 10}
    if settings.STORY_ENABLE_PUBLISH_PACK:
        expected_stages.add(12)

    checks = []
    checks.append((
        "expected stages completed",
        expected_stages.issubset(set(result.completed_stages)),
        f"completed={sorted(result.completed_stages)}",
    ))
    checks.append((
        "final script present",
        bool(result.final_script and result.final_script.strip()),
        f"{words} words",
    ))
    checks.append((
        "word_count agrees with script",
        result.word_count == words,
        f"reported={result.word_count} actual={words}",
    ))
    checks.append((
        f"word count inside pipeline envelope [{floor}, {cap}]",
        floor <= words <= cap,
        f"words={words}",
    ))
    checks.append((
        "estimated_duration consistent (words / 3)",
        result.estimated_duration == round(words / 3.0, 1),
        f"reported={result.estimated_duration}",
    ))
    checks.append((
        "cold-open hook selected",
        bool(result.cold_hooks) and result.selected_hook is not None,
        f"hooks={len(result.cold_hooks)}",
    ))
    if settings.STORY_ENABLE_PUBLISH_PACK:
        pack = result.publish_pack
        checks.append((
            "publish pack has titles",
            bool(pack and getattr(pack, 'titles', None)),
            f"titles={len(pack.titles) if pack and pack.titles else 0}",
        ))
    checks.append((
        "generation path produced the script (no undersized fallback)",
        not any("replaced an undersized result" in e for e in result.errors),
        "; ".join(result.errors) if result.errors else "no pipeline errors",
    ))
    return checks


def run():
    if str(BACKEND_DIR) not in sys.path:
        sys.path.insert(0, str(BACKEND_DIR))

    from app.core.config import settings

    live = bool(os.environ.get("GEMINI_API_KEY") or settings.GEMINI_API_KEY)
    _isolate_theme_tracker()

    case_rows = []
    all_passed = True
    for case in CASES:
        result, elapsed = asyncio.run(_run_case(case, live))
        checks = _check_case(case, result, live)
        if not live:
            # Determinism: a second, identical run must produce the
            # identical script in stub mode.
            result2, _ = asyncio.run(_run_case(case, live))
            same = hashlib.sha256(
                (result.final_script or "").encode()
            ).hexdigest() == hashlib.sha256(
                (result2.final_script or "").encode()
            ).hexdigest()
            checks.append(("deterministic across runs (stub mode)", same, "sha256 compared"))
        for _, passed, _ in checks:
            all_passed = all_passed and passed
        case_rows.append({
            "case": case,
            "checks": checks,
            "elapsed_s": elapsed,
            "quality_score": result.quality_score,
            "script_sha256": hashlib.sha256(
                (result.final_script or "").encode()
            ).hexdigest()[:12],
        })
    return live, case_rows, all_passed


def render_results(live, case_rows, all_passed):
    mode = "LIVE" if live else "STUB"
    lines = []
    lines.append("# Eval results - Story Forge pipeline (end to end)")
    lines.append("")
    lines.append(f"_Generated by `python -m evals.story_evals` on {date.today().isoformat()}. "
                 "Regenerate after any pipeline change; do not hand-edit the numbers._")
    lines.append("")
    lines.append(f"## Mode: {mode}")
    lines.append("")
    if live:
        lines.append("- The real Gemini client ran (GEMINI_API_KEY configured). The checks below "
                     "exercise genuine model output end to end, but one run per case is a smoke "
                     "test, not a quality benchmark. The determinism check is skipped in this mode.")
    else:
        lines.append("- No GEMINI_API_KEY configured: the LLM is a deterministic stub (schema-valid "
                     "canned payloads + a fixed story of the requested length). These results measure "
                     "**pipeline contract compliance only** - stage sequencing, output bounds, "
                     "bookkeeping. They are NOT measurements of model story quality, and the "
                     "pipeline-reported quality score below is the stub's canned value.")
    lines.append("- The theme tracker is neutralised during the run, so evals are re-runnable and "
                 "never mark themes as used.")
    lines.append("")
    for row in case_rows:
        case = row["case"]
        lines.append(f"## Case: {case['theme']} (target {case['target_duration']}s)")
        lines.append("")
        lines.append(f"- Wall time: {row['elapsed_s']:.2f}s "
                     f"({'real model calls' if live else 'stub - pipeline overhead only'})")
        lines.append(f"- Final script sha256: `{row['script_sha256']}`")
        lines.append(f"- Pipeline-reported quality_score: {row['quality_score']} "
                     f"({'produced by the real model' if live else 'STUB canned value - not a quality measurement'})")
        lines.append("")
        lines.append("| Check | Result | Detail |")
        lines.append("|---|:---:|---|")
        for name, passed, detail in row["checks"]:
            detail = detail.replace("|", "/")[:200]
            lines.append(f"| {name} | {'PASS' if passed else 'FAIL'} | {detail} |")
        lines.append("")
    lines.append(f"**Overall: {'PASS' if all_passed else 'FAIL'}** "
                 f"({sum(1 for r in case_rows for c in r['checks'] if c[1])}/"
                 f"{sum(len(r['checks']) for r in case_rows)} checks passed, mode {mode})")
    lines.append("")
    return "\n".join(lines)


def main():
    live, case_rows, all_passed = run()
    out = render_results(live, case_rows, all_passed)
    (EVALS_DIR / "STORY_RESULTS.md").write_text(out + "\n", encoding="utf-8")
    total = sum(len(r["checks"]) for r in case_rows)
    passed = sum(1 for r in case_rows for c in r["checks"] if c[1])
    print(
        f"story evals [{('LIVE' if live else 'STUB')}]: {passed}/{total} checks passed "
        f"across {len(case_rows)} cases -> evals/STORY_RESULTS.md"
    )
    return 0 if all_passed else 1


if __name__ == "__main__":
    sys.exit(main())
