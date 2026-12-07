"""Use only public synthetic evidence when exercising the replay workflow."""

import json
from pathlib import Path

from tools.wd_mind_runtime_process import free_text_question_ok


EXAMPLE = Path(__file__).resolve().parents[1] / "fixtures" / "mind_paired_replay_example.json"


def test_public_cases_fit_the_existing_free_question_route():
    cases = json.loads(EXAMPLE.read_text(encoding="utf-8"))["cases"]
    assert {case["language"] for case in cases} == {"en", "fi"}
    for case in cases:
        assert free_text_question_ok(case["question"])
