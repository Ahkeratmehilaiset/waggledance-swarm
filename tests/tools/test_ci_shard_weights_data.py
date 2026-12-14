# SPDX-License-Identifier: Apache-2.0
"""Invariants of the checked-in Linux shard weight table (.github/ci/ci_shard_weights.data).

The table is data for the shard planner. These tests check only the file itself:
its provenance names one main commit and its runs, every Python minor carries a
complete measured weight set, and no value is missing, negative or non-numeric.
They do not compare the table with the current test files, because the planner
handles added, removed and renamed files itself.
"""
from __future__ import annotations

import json
import math
import re
from pathlib import Path

import pytest

WEIGHTS = Path(__file__).resolve().parents[2] / ".github" / "ci" / "ci_shard_weights.data"
MINORS = ("3.11", "3.12", "3.13")
SHA40 = re.compile(r"^[0-9a-f]{40}$")
ZERO_COUNTS = (
    "incomplete_execution_files_count",
    "partial_missing_duration_files_count",
    "missing_duration_files_count",
    "unexecuted_files_count",
    "missing_duration_reports",
    "invalid_duration_reports",
    "truncated_or_malformed_report_lines",
)


@pytest.fixture(scope="module")
def table() -> dict:
    # Windows checkouts with core.autocrlf=true may hold CRLF; JSON parsing ignores it.
    return json.loads(WEIGHTS.read_bytes().decode("utf-8"))


def _is_seconds(value: object) -> bool:
    return (
        type(value) in (int, float)
        and math.isfinite(value)
        and value >= 0
    )


def test_schema_and_minors(table: dict) -> None:
    assert table["schema"] == "wd.ci-shard-weights.v1"
    assert sorted(table["by_python_version"]) == list(MINORS)


def test_provenance_names_one_main_commit_and_its_runs(table: dict) -> None:
    prov = table["provenance"]
    assert prov["measurement_scope"] == "main_commit"
    assert SHA40.match(prov["source_commit"])
    assert prov["checked_out_sha"] == prov["source_commit"]
    runs = prov["run_ids"]
    assert sorted(runs) == ["ci", "tests"]
    for run_id in runs.values():
        assert type(run_id) is int and run_id > 0
    shards = table["sources"]["shards"]
    assert len(shards) == 12
    for shard in shards.values():
        assert shard["run_id"] in runs.values()
        assert type(shard["run_attempt"]) is int and shard["run_attempt"] >= 1
        for key in ("zip_sha256", "meta_sha256", "tests_reports_sha256"):
            assert re.fullmatch(r"[0-9a-f]{64}", shard[key])


@pytest.mark.parametrize("minor", MINORS)
def test_each_minor_is_complete_and_measured(table: dict, minor: str) -> None:
    block = table["by_python_version"][minor]
    assert block["python_minor"] == minor
    assert block["scope"] == "tests"
    assert block["weights_complete"] is True
    assert block["coverage_status"] == "usable_weights"
    assert block["incomplete_reasons"] == []
    for key in ZERO_COUNTS:
        assert type(block[key]) is int and block[key] == 0, key
    files = block["files"]
    assert files and len(files) == block["measured_files_count"]
    for path, seconds in files.items():
        assert path.startswith("tests/") and path.endswith(".py"), path
        assert "\\" not in path and ".." not in path.split("/"), path
        assert _is_seconds(seconds), (path, seconds)
    assert math.isclose(sum(files.values()), block["total_measured_duration_s"], abs_tol=1e-3)
    mind = block["mind_fixed_load_s"]
    assert _is_seconds(mind) and mind > 0


def test_minors_cover_the_same_files(table: dict) -> None:
    sets = [set(table["by_python_version"][minor]["files"]) for minor in MINORS]
    assert sets[0] == sets[1] == sets[2]


def test_bool_and_string_values_are_not_seconds() -> None:
    assert not _is_seconds(True)
    assert not _is_seconds("1.0")
    assert not _is_seconds(None)
    assert not _is_seconds(float("nan"))
    assert not _is_seconds(-0.1)
    assert _is_seconds(0.0) and _is_seconds(2)
