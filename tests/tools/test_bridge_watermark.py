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
