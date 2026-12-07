# SPDX-License-Identifier: BUSL-1.1
"""Read a pinned declaration of shared quota pools for a lane roster."""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path

from jsonschema import Draft202012Validator

from tools.bridge_capacity_advisor import MAX_INPUT_BYTES, _load


_SCHEMA = Path(__file__).resolve().parents[1] / "ops/windows/reboot/wd-capacity-pools.schema.json"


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
    validator = Draft202012Validator(json.loads(_SCHEMA.read_text(encoding="utf-8")))
    error = next(validator.iter_errors(document), None)
    if error is not None:
        raise ValueError(f"invalid capacity pool map at {error.json_path}: {error.message}")

    refs: set[str] = set()
    members: set[str] = set()
    for pool in document["pools"]:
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
