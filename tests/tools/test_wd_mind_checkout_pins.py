"""The checkout bytes of these pin files must match the LF literals.

The comparison does not strip CR. A core.autocrlf=true checkout that rewrites
one of these files fails this contract.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

CHECKOUT_PINS = {
    "tools/bridge_segment_chain.py":
        "5b2acce3499685133b77e3c325ad307ccf1f6bd14f11ffca2014ab177e8e3928",
    "tools/bridge_chain_source.py":
        "fdc993bbb2422edcce2a23d11e6642e44a1a8bc4b3c6140caae9c647c011f8ae",
    "tools/wd_mind_runtime_manifest.py":
        "d488a8495f0ee89aebc26d2d1345878d26e5a6c85b228e2c10086f4134680a64",
}


def test_raw_checkout_bytes_match_the_lf_pins():
    for relative, pin in CHECKOUT_PINS.items():
        raw = (ROOT / relative).read_bytes()
        assert b"\r\n" not in raw, relative
        assert hashlib.sha256(raw).hexdigest() == pin, relative
