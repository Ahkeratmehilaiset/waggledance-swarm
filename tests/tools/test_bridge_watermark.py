"""Shadow decisions must never authorize a production action."""
from dataclasses import replace
import hashlib

import pytest

from tools import bridge_watermark as wm


def snapshot(**changes):
    defaults = dict(generation="abc", identity="id", eof=4, prefix_sha256=hashlib.sha256(b"a\nb\n").hexdigest(),
                    accepted=3, delivered=3, epoch=1, ready=0, pending=0, unknown=0,
                    heartbeat_ns=50)
    return wm.Snapshot(**{**defaults, **changes})


def check(begin=None, end=None, chunks=None, **options):
    seen = iter((begin or snapshot(), end or snapshot()))
    config = dict(pin="abc", epoch=1, now_ns=lambda: 60, max_age_ns=15,
                  minimum_sequence=3, expected_identity="id")
    return wm.shadow_read(lambda: next(seen), lambda _: iter(chunks or [b"a\n", b"b\n"]),
                          **{**config, **options})


def test_valid_shadow():
    r = check()
    assert r.observed and r.sequence == 3 and r.eof == 4 and len(r.digest) == 64
    assert r.authorized is False
    assert check(begin=snapshot(heartbeat_ns=49)).digest == r.digest


@pytest.mark.parametrize("field,bad", [
    ("epoch", 2), ("identity", "other"), ("generation", "previous"),
    ("accepted", 4), ("delivered", 2), ("pending", 1), ("ready", 1),
    ("unknown", 1), ("eof", 5), ("prefix_sha256", "f"*64),
    ("heartbeat_ns", 44), ("heartbeat_ns", 61), ("heartbeat_ns", True),
    ("accepted", 3.0), ("unknown", False), ("epoch", True), ("eof", -1)])
@pytest.mark.parametrize("side", ["begin", "end"])
def test_fail_closed(field, bad, side):
    r = check(**{side:replace(snapshot(), **{field:bad})})
    assert not r.observed and not r.digest and r.authorized is False


@pytest.mark.parametrize("changes", [dict(accepted=4, delivered=4), dict(accepted=2, delivered=2)])
def test_gap_or_new_ingress(changes):
    assert not check(end=snapshot(**changes)).observed
    if changes['accepted'] == 2:
        assert not check(begin=snapshot(**changes), end=snapshot(**changes)).observed


@pytest.mark.parametrize("chunks", [[b"b\na\n"], [b"a\n"], [b"a\nbx"], [b"a\nb\n", b"c\n"], [None]])
def test_untrusted_or_unfinished_stream(chunks):
    assert not check(chunks=chunks).observed


def test_reader_refusal_and_timeout():
    def refused():
        raise OSError("no snapshot")
    r = wm.shadow_read(refused, lambda _: iter(()), pin="abc", epoch=1, now_ns=lambda: 5,
                       max_age_ns=8, minimum_sequence=1, expected_identity="id")
    assert not r.observed
    times = iter((60, 75))
    assert not check(now_ns=lambda: next(times)).observed


def test_out_of_order_delivery_does_not_close_a_hole():
    state = wm.Sequence(accepted=4, delivered=1)
    state = state.confirm(4).confirm(3)
    assert state.delivered == 1
    assert state.confirm(2) == wm.Sequence(4, 4)
    for bad in [0, -1, 1, 4, 5, True, 2.0]:
        with pytest.raises(ValueError):
            state.confirm(bad)
    assert state.reserve() == wm.Sequence(5, 1, (3, 4))


@pytest.mark.parametrize("args", [(True,0), (3,4), (3,-1), (3,1,(2,)), (3,1,(3,3)),
                                  (6,1,(5,3)), (4,1,(5,)), (3,0,(True,))])
def test_bad_counter_refused(args):
    with pytest.raises(ValueError):
        wm.Sequence(*args)


@pytest.mark.parametrize("failure", ["", "mixed", "unknown", "gap", "new", "stale", "fence"])
def test_sequence_witness_under_two_fences(tmp_path, failure):
    from contextlib import contextmanager

    generation = "a" * 64
    generation_dir = tmp_path / "spool" / "sequence-v1" / generation
    generation_dir.mkdir(parents=True)
    if failure == "mixed":
        (generation_dir.parent / ("b" * 64)).mkdir()
    held = []
    calls = []

    @contextmanager
    def fence(name):
        held.append(name)
        try:
            if name == "append" and failure == "fence":
                raise TimeoutError
            yield
        finally:
            assert held.pop() == name

    def inspect(root, pin, *, inventory_complete):
        # This walks the sequence journal and hashes replayed WALs.
        # Ingress and canonical publication must remain possible.
        assert not held
        assert (root, pin, inventory_complete) == (tmp_path, generation, True)
        calls.append("inspect")
        if failure == "gap":
            return None
        return 4 if failure == "new" and len(calls) > 1 else 3

    def capture():
        assert held == ["publish", "append"]
        return snapshot(generation=generation, unknown=int(failure == "unknown"),
                        heartbeat_ns=1 if failure == "stale" else 50)

    def history(cut):
        assert not held
        yield b"a\nb\n"

    result = wm.shadow_sequence_read(tmp_path, capture, history, pin=generation,
        expected_identity="id", epoch=1, minimum_sequence=3, now_ns=lambda: 60,
        max_age_ns=15, publication=lambda: fence("publish"), append=lambda: fence("append"),
        inspect=inspect)
    assert result.observed is (not failure)
    assert not held and not result.authorized
    if not failure:
        assert calls == ["inspect", "inspect"]


@pytest.mark.parametrize("drift", ["last", "middle", "none"])
def test_sequence_witness_closes_after_last_inventory_scan(tmp_path, drift):
    from contextlib import nullcontext
    generation = "c" * 64
    (tmp_path / "spool" / "sequence-v1" / generation).mkdir(parents=True)
    operations = []

    def capture():
        operations.append("cut")
        n = len(operations)
        changed = (drift == "last" and n == 7) or (drift == "middle" and n == 3)
        return snapshot(generation=generation, ready=int(changed))

    def inspect(*args, **kwargs):
        operations.append("journal")
        return 3

    def history(cut):
        operations.append("history")
        yield b"a\nb\n"

    result = wm.shadow_sequence_read(tmp_path, capture, history, pin=generation,
        expected_identity="id", epoch=1, minimum_sequence=3, now_ns=lambda: 60,
        max_age_ns=15, publication=nullcontext, append=nullcontext, inspect=inspect)
    assert result.observed is (drift == "none")
    assert not result.authorized
    if drift == "none":
        assert operations == ["cut", "journal", "cut", "history", "cut", "journal", "cut"]


@pytest.mark.parametrize("case", ["veto", "other", "pr", "invalid", "drift", "double", "lag", "new"])
def test_whole_stream_task_veto_with_final_fence(tmp_path, case):
    from contextlib import nullcontext
    import json
    generation = "c" * 64
    (tmp_path / "spool" / "sequence-v1" / generation).mkdir(parents=True)
    event = dict(agent="claude-rco-1", type="finding",
                 task_id="other" if case in {"other", "pr"} else "lane/work",
                 payload={"pr_number": 2322} if case == "pr" else {},
                 status="changes_requested")
    raw = json.dumps(event).encode() + b'\n{"agent":"later"}\n'
    if case == "invalid":
        raw += b"[1]\n"
    if case == "double":
        raw += b'{"agent":"a","agent":"b"}\n'
    count = 0

    def capture():
        nonlocal count
        count += 1
        return snapshot(generation=generation, eof=len(raw), prefix_sha256=hashlib.sha256(raw).hexdigest(),
                        pending=int(case == "lag"), ready=int(case == "drift" and count == 4))

    result = wm.task_observation(tmp_path, capture, lambda _: (raw[:17], raw[17:-1], raw[-1:]),
        task_id="lane/work", pr_number=2322, author_agent="lane", merging_agent="lead",
        head="1"*40, pin=generation, expected_identity="id", epoch=1, minimum_sequence=3,
        now_ns=lambda: 60, max_age_ns=15, publication=nullcontext, append=nullcontext,
        inspect=lambda *a, **kw: 4 if case == "new" else 3)
    assert result.authorized is False
    assert result.state == {"veto": "veto", "other": "observed", "pr": "veto"}.get(case, "pending")
    assert bool(result.digest) == (result.state != "pending")


@pytest.mark.parametrize("beats,ok", [
    ((48, 49, 50, 51), True), ((49, 48, 50, 51), False),
    ((48, 50, 49, 51), False), ((48, 49, 51, 50), False),
    ((44, 49, 50, 51), False), ((48, 49, 50, True), False),
])
def test_lease_ticks_during_journal_walk(tmp_path, beats, ok):
    from contextlib import nullcontext
    generation = "c" * 64
    (tmp_path / "spool" / "sequence-v1" / generation).mkdir(parents=True)
    samples = iter(beats)
    result = wm.shadow_sequence_read(tmp_path,
        lambda: snapshot(generation=generation, heartbeat_ns=next(samples)),
        lambda _: (b"a\nb\n",), pin=generation, expected_identity="id", epoch=1,
        minimum_sequence=3, now_ns=lambda: 60, max_age_ns=15,
        publication=nullcontext, append=nullcontext, inspect=lambda *a, **kw: 3)
    assert result.observed is ok
    assert not result.authorized
