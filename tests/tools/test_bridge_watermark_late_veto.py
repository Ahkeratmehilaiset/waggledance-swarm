"""A late veto with the same generation and an unchanged EOF is not quiet.

The veto row is not part of the canonical prefix. shadow_read sees only that
prefix. This module calls the pure shadow API and does not drain or replay.
"""

import hashlib

from tools import bridge_watermark as wm


def test_late_veto_same_generation_unchanged_eof_is_not_quiet():
    prefix = b'{"type":"message","status":"open"}\n'
    veto = b'{"type":"finding","status":"changes_requested"}\n'
    assert veto not in prefix and prefix.endswith(b"\n")
    eof = len(prefix)
    prefix_sha256 = hashlib.sha256(prefix).hexdigest()
    common = dict(
        generation="abc",
        identity="id",
        eof=eof,
        prefix_sha256=prefix_sha256,
        epoch=1,
        ready=0,
        pending=0,
        unknown=0,
        heartbeat_ns=50,
    )
    inflight = wm.Snapshot(accepted=4, delivered=3, **common)
    delivered = wm.Snapshot(accepted=3, delivered=3, **common)
    assert inflight.generation == delivered.generation == "abc"
    assert inflight.eof == delivered.eof == eof
    assert inflight.prefix_sha256 == delivered.prefix_sha256

    def read(shot):
        pair = iter((shot, shot))
        return wm.shadow_read(
            lambda: next(pair),
            lambda _cut: iter((prefix,)),
            pin="abc",
            expected_identity="id",
            epoch=1,
            minimum_sequence=3,
            now_ns=lambda: 60,
            max_age_ns=15,
        )

    late = read(inflight)
    assert late.observed is False
    assert late.digest is None
    assert late.authorized is False
    quiet = read(delivered)
    assert quiet.observed is True
    assert quiet.sequence == 3
    assert quiet.eof == eof
    assert quiet.authorized is False
