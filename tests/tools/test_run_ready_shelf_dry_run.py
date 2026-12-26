# SPDX-License-Identifier: BUSL-1.1
import json
import subprocess
import sys
from pathlib import Path

import pytest

from tools.run_ready_shelf_dry_run import next_landing


def pr(path, kind="A", ready=1, **fields):
    row = {"class": kind, "ready": ready, "paths": [path], "depends_on": [],
           "signature": "not_required" if kind == "B" else "needed", "contract": []}
    return {**row, **fields}


def signed(path, **fields):
    return {**pr(path), "signature": "signed", "head": "a" * 40, "signed_head": "a" * 40,
            "train": "one", **fields}


def check(queue, action, keys, **options):
    result = next_landing(queue, 9, **options)
    assert (result["action"], result["next"]) == (action, keys), result
    return result


def test_empty_shelf_cap_and_stable_order():
    queue = {"c": pr("c"), "a": pr("a"), "d": pr("d"), "b": pr("b", "B", 0)}
    check(queue, "land", ["b"])
    for order in (queue, dict(reversed(queue.items()))):
        check(order, "prepare one head", ["a", "c"], b_in_row=2)
        check(order, "prepare one head", ["a"], cap=0, train=1)
        check(order, "prepare one head", ["a", "c", "d"], cap=0, train=4)
    check({"b": queue["b"]}, "land", ["b"], b_in_row=3)


def test_shelf_needs_explicit_absence_and_room_for_b():
    queue = {"a": pr("a"), "b": pr("b", "B")}
    check(queue, "keep ready", ["a"], shelf=["a"])
    check(queue, "keep ready", ["a"], shelf=["a"], signer_away=True, b_in_row=2)
    check(queue, "land, then refresh the shelf", ["b"], shelf=["a"], signer_away=True)
    queue["a"]["ready"] = None
    check(queue, "prepare again", ["a"], shelf=["a"], signer_away=True)


@pytest.mark.parametrize("other", [pr("SRC\\x", "B"), pr("src", "B"), pr("src/x/child", "B"),
                                    pr("other", "B", contract=["schema"])])
def test_file_ancestor_or_contract_overlap(other):
    queue = {"a": pr("src/x", contract=["schema"]), "b": other}
    check(queue, "prepare one head", ["a"])
    check(queue, "keep ready", ["a"], shelf=["a"], signer_away=True)


def test_unknown_class_and_missing_contract():
    queue = {"a": pr("a", "?", signature="not_required"), "c": pr("c")}
    del queue["a"]["contract"]
    assert check(queue, "prepare one head", ["a"])["unknown_contracts"] == ["a"]
    check(queue, "prepare again", ["a", "c"], shelf=["a", "c"])
    queue["b"] = pr("b", "B")
    check(queue, "keep ready", ["a"], shelf=["a"], signer_away=True)


def test_shared_prerequisite_can_land_even_through_transitive_dependency():
    queue = {"a": pr("a", depends_on=["m"], contract=["schema"]),
             "m": pr("m", ready=2, depends_on=["b"]),
             "b": pr("a", "B", 3, contract=["schema"])}
    check(queue, "land", ["b"])
    del queue["b"]
    check(queue, "prepare one head", ["m"], landed=["b"])


def test_dependency_cycle_and_unavailable_rows():
    queue = {"a": pr("a", depends_on=["b"]), "b": pr("b", depends_on=["a"]),
             "c": pr("c", ready=10), "d": pr("d", "B", signature="needed")}
    blocked = check(queue, "none", [])["blocked"]
    assert all("dependency cycle" in blocked[k] for k in ("a", "b"))
    assert blocked["c"] == ["not ready"]
    assert blocked["d"] == ["signature unresolved"]


def test_urgent_solo_after_signed_head_only():
    queue = {"a": pr("a"), "u": pr("u", ready=2, urgent=True)}
    check(queue, "prepare this head alone and ask now", ["u"], shelf=["a"])
    check(queue, "prepare again", ["a", "u"], shelf=["a", "u"])
    queue["u"] = pr("u", "B", urgent=True)
    check(queue, "land", ["u"], shelf=["a"])
    queue["a"] = signed("a")
    check(queue, "land", ["a"])
    queue["a"]["head"] = "b" * 40
    check(queue, "none", ["a"])
    del queue["a"]["signed_head"]
    check(queue, "none", ["a"])


@pytest.mark.parametrize("fields", [
    {"ready": None}, {"ready": 10}, {"depends_on": ["m"]}, {"contract": None},
    {"contract": ["schema"]}, {"urgent": True}, {"paths": ["A"]},
    {"head": "c" * 40, "signed_head": "c" * 40},
])
def test_signed_train_must_be_clear_on_one_head(fields):
    queue = {"a": signed("a", contract=["schema"]), "b": signed("b")}
    check(queue, "land", ["a", "b"])
    check(queue, "none", ["a", "b"], train=1)
    queue["b"].update(fields)
    check(queue, "none", ["a", "b"])


def test_incomplete_or_separate_signatures():
    queue = {"a": signed("a"), "b": pr("b", train="one")}
    check(queue, "none", ["a"])
    queue["b"] = signed("b", train="two")
    with pytest.raises(ValueError):
        next_landing(queue, 9)


@pytest.mark.parametrize("fields", [
    {"ready": True}, {"paths": []}, {"paths": ["../x"]}, {"paths": "x"},
    {"contract": "gate"}, {"depends_on": "a"}, {"urgent": "false"},
    {"head": "abc"}, {"signature": "asked"}, {"typo": 1},
])
def test_signed_priority_cannot_bypass_validation(fields):
    with pytest.raises(ValueError):
        next_landing({"a": signed("a"), "b": {**pr("b"), **fields}}, 9)


@pytest.mark.parametrize("options", [
    {"train": 5}, {"cap": False}, {"b_in_row": -1}, {"signer_away": 1},
    {"landed": ["a"]}, {"shelf": ["a", "a"]}, {"shelf": ["b"]}, {"shelf": "a"},
])
def test_invalid_snapshot(options):
    with pytest.raises(ValueError):
        next_landing({"a": pr("a"), "b": pr("b", "B")}, 9, **options)


def test_cli_one_snapshot_and_duplicate_key_rejection():
    script = Path(__file__).resolve().parents[2] / "tools/run_ready_shelf_dry_run.py"

    def run(data):
        return subprocess.run([sys.executable, str(script)], input=data, text=True, capture_output=True)

    result = run(json.dumps({"queue": {"a": pr("a")}, "now": 9}))
    assert result.returncode == 0
    assert json.loads(result.stdout) == next_landing({"a": pr("a")}, 9)
    bad = run('{"queue":{},"now":1,"now":9}')
    assert bad.returncode == 2 and not bad.stdout and "duplicate JSON key" in bad.stderr


@pytest.mark.parametrize("shelf", [[], ["old"]])
def test_urgent_repair_precedes_older_overlapping_work(shelf):
    queue = {"old": pr("src/a"), "repair": pr("src", ready=2, urgent=True), "b": pr("b", "B")}
    check(queue, "prepare this head alone and ask now", ["repair"], shelf=shelf)
    queue["repair"]["depends_on"] = ["old"]
    assert check(queue, "keep ready" if shelf else "land", ["old" if shelf else "b"],
                 shelf=shelf)["blocked"]["repair"] == ["unlanded: old"]


def test_blocked_and_snapshot_visible_on_every_decision():
    queue = {"a": pr("a", depends_on=["absent"]), "c": pr("a", ready=2), "b": pr("b", "B")}
    r = check(queue, "land", ["b"])
    assert r["blocked"] == {"a": ["unlanded: absent"], "c": ["overlap: a"]}
    assert r["recheck_required"] is True
    assert next_landing(dict(reversed(queue.items())), 9)["snapshot_sha256"] == r["snapshot_sha256"]
    assert next_landing(queue, 10)["snapshot_sha256"] != r["snapshot_sha256"]


@pytest.mark.parametrize("missing", ["a", "b"])
def test_unverified_contract_cannot_overtake_a(missing):
    queue = {"a": pr("a"), "b": pr("b", "B", 2)}
    del queue[missing]["contract"]
    assert check(queue, "prepare one head", ["a"])["unknown_contracts"] == [missing]

def test_blocked_middle_cannot_create_age_cycle():
    q = {"a": pr("x", depends_on=["c"]), "b": pr("x", paths=["x", "y"], ready=2),
         "c": pr("y", ready=3)}
    check(q, "prepare one head", ["c"])


def test_unavailable_urgent_does_not_reserve_or_preempt():
    q = {"x": pr("x"), "u": pr("x", ready=2, urgent=True, depends_on=["absent"])}
    check(q, "keep ready", ["x"], shelf=["x"])
    check(q, "prepare one head", ["x"])


@pytest.mark.parametrize("when", [None, 10])
def test_not_ready_a_stops_overlapping_b_except_prerequisite(when):
    q = {"a": pr("x", ready=when), "b": pr("x", "B")}
    check(q, "none", [])
    q["a"]["depends_on"] = ["b"]
    check(q, "land", ["b"])


def test_competing_rows_visible_even_for_signed_or_shelf():
    q = {"a": pr("x"), "b": pr("x", ready=2)}
    assert check(q, "keep ready", ["a"], shelf=["a"])["path_conflicts"] == [["a", "b"]]
    q["b"] = signed("x")
    assert check(q, "land", ["b"])["path_conflicts"] == [["a", "b"]]


@pytest.mark.parametrize("old_class", ["A", "B"])
@pytest.mark.parametrize("new_class", ["A", "B"])
def test_known_contract_reservation_is_independent_of_class(old_class, new_class):
    queue = {"older": pr("x", old_class, depends_on=["absent"], contract=["schema"]),
             "younger": pr("y", new_class, 2, contract=["other", "schema"])}
    result = check(queue, "none", [])
    assert result["blocked"]["younger"] == ["shared contract: older"]
    queue["younger"]["contract"] = ["other"]
    check(queue, "prepare one head" if new_class == "A" else "land", ["younger"])


@pytest.mark.parametrize("via", [False, True])
def test_contract_reservation_yields_to_own_prerequisite(via):
    queue = {"older": pr("x", depends_on=["mid" if via else "new"], contract=["schema"]),
             "new": pr("y", ready=3, contract=["schema"])}
    if via:
        queue["mid"] = pr("z", ready=2, depends_on=["new"])
    check(queue, "prepare one head", ["new"])


@pytest.mark.parametrize("kind", ["contract", "path", "mixed"])
def test_crossed_reservations_yield_only_when_closing_a_wait_cycle(kind):
    from itertools import permutations, product

    for classes in product("AB", repeat=4):
        rows = {k: pr(k, cls, i, depends_on={"a": ["d"], "b": ["c"]}.get(k, []))
                for i, (k, cls) in enumerate(zip("abcd", classes), 1)}
        for left, right in ("ac", "bd"):
            if kind == "path" or (kind == "mixed" and left == "a"):
                rows[right]["paths"] = rows[left]["paths"]
            else:
                rows[right]["contract"] = rows[left]["contract"] = [left]
        for order in permutations(rows):
            r = next_landing({k: rows[k] for k in order}, 9)
            assert r["next"] == ["d"], (classes, order, r)
            assert set(r["blocked"]) == {"a", "b", "c"}
        rows["d"]["depends_on"] = ["missing"]
        check(rows, "none", [])
        rows["d"]["depends_on"] = ["a"]
        check(rows, "none", [])


def test_age_cycle_yield_keeps_an_independent_reservation():
    q = {"a": pr("x", depends_on=["d"]), "b": pr("y", ready=2, depends_on=["c"]),
         "c": pr("x", ready=3), "d": pr("y", ready=4, contract=["z"]),
         "hold": pr("other", depends_on=["missing"], contract=["z"])}
    assert check(q, "none", [])["blocked"]["d"] == ["shared contract: hold"]
