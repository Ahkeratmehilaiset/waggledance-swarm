# SPDX-License-Identifier: BUSL-1.1
"""Read a pinned declaration of shared quota pools for a lane roster."""
from __future__ import annotations

import hashlib
import io
from pathlib import Path

if __package__:
    from .bridge_capacity_advisor import MAX_INPUT_BYTES, _load
else:  # Installed observer runs with site packages disabled.
    from bridge_capacity_advisor import MAX_INPUT_BYTES, _load


def load_pool_map(path: Path, *, expected_sha256: str, roster: dict[str, str]) -> dict:
    """Return the validated map. Roster lanes absent from it have no declared pool.

    The caller supplies the approved digest independently of the data file.
    Roster keys are lane IDs and values are provider names.
    """
    with path.open("rb") as stream:
        raw = stream.read(MAX_INPUT_BYTES + 1)
    if len(raw) > MAX_INPUT_BYTES:
        raise ValueError("capacity pool map exceeds the input size limit")
    if not isinstance(expected_sha256, str) or hashlib.sha256(raw).hexdigest() != expected_sha256.lower():
        raise ValueError("capacity pool map SHA-256 mismatch")

    document = _load(io.BytesIO(raw))
    if (set(document) != {"schema", "mapping_source", "pools"}
            or document["schema"] != "wd.capacity-pools.v1"
            or document["mapping_source"] != "operator_declared" or not isinstance(document["pools"], list)):
        raise ValueError("invalid capacity pool map")

    refs: set[str] = set()
    members: set[str] = set()
    for pool in document["pools"]:
        if (not isinstance(pool, dict) or set(pool) != {"pool_ref", "provider", "external_use", "lanes"}
                or not isinstance(pool["pool_ref"], str) or not pool["pool_ref"]
                or pool["provider"] not in ("codex", "claude", "gemini", "grok")
                or type(pool["external_use"]) is not bool or not isinstance(pool["lanes"], list)
                or not all(isinstance(lane, str) and lane for lane in pool["lanes"])):
            raise ValueError("invalid capacity pool map entry")
        ref = pool["pool_ref"]
        if ref in refs:
            raise ValueError(f"duplicate pool_ref: {ref}")
        refs.add(ref)
        for lane in pool["lanes"]:
            if lane in members:
                raise ValueError(f"duplicate pool assignment: {lane}")
            if roster.get(lane) != pool["provider"]:
                raise ValueError(f"pool member missing or provider differs in roster: {lane}")
            members.add(lane)
    return document
