"""
Pin manifest and PinId computation.

PinIds are content-addressed hashes (BLAKE3-256) of a PLAN value's seed
serialization. This module provides:

- compute_pin_id(plan_value) -> str: hash a PLAN value via save_seed + BLAKE3
- pin_ids(compiled, context) -> dict: the PinId of each value in a compiled dict
- build_manifest(compiled, module) -> dict: map FQ names to PinId hex strings

Under the PLAN v1 codegen target (``bootstrap.target_v1.V1``), a PinId is
the canonical v1 pin hash instead: the SHA-256 of the pin's seed per
``seed.md``, hex.  :func:`pin_ids` takes it after
:func:`bootstrap.emit_v1.link` (laws pinned and named by FQ name), so it
agrees with ``emit_v1.build_silo``'s manifest; a value that is not a pin
(a natural) gets the hash of its pin.  :func:`compute_pin_id` hashes the
one value it is given, as compiled (laws keep codegen's short names).
- save_manifest(manifest, path): write manifest JSON
- load_manifest(path) -> dict: read manifest JSON

Requires the `blake3` pip package for spec-compliant hashing. Falls back to
SHA-256 with a warning if blake3 is unavailable (not spec-compliant).
"""

from __future__ import annotations

import json
import warnings
from typing import Any

from dev.harness.seed import save_seed

try:
    import blake3 as _blake3

    def _hash_bytes(data: bytes) -> str:
        return _blake3.blake3(data).hexdigest()

except ImportError:
    import hashlib
    warnings.warn(
        "blake3 package not available; falling back to SHA-256. "
        "Install blake3 for spec-compliant PinIds: pip install blake3",
        stacklevel=2,
    )

    def _hash_bytes(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()


def _v1_active() -> bool:
    from bootstrap import target
    return target.current().name == "v1"


def _v1_pin(v):
    """A ``marduk.v1`` pin for ``v``: ``v`` itself if it is one, else its
    pin."""
    from marduk.v1 import core
    from marduk.v1.core import Node, PIN
    v = core.deref(v)
    if type(v) is Node and v.k == PIN:
        return v
    return core.pin(v)


def compute_pin_id(plan_value) -> str:
    """Compute the PinId (BLAKE3-256 hex digest) of a PLAN value.

    Serializes the value to seed format, then hashes the seed bytes.
    Under the v1 target: the v1 pin hash of the value read as compiled
    (module docstring).
    """
    if _v1_active():
        from bootstrap.emit_v1 import read
        from marduk.v1 import seed as v1seed
        return v1seed.pin_hash(_v1_pin(read(plan_value))).hex()
    seed_bytes = save_seed(plan_value)
    return _hash_bytes(seed_bytes)


def pin_ids(compiled: dict[str, Any], context: dict[str, Any] | None = None) -> dict[str, str]:
    """The PinId of each value in ``compiled`` (FQ name -> PLAN value).

    ``context`` holds already-compiled values that ``compiled`` refers to
    (the prelude, for a snippet); under the v1 target they are linked
    with it, so the laws they bind are named by FQ name, but get no
    PinIds here.  Under the Reaver target this is :func:`compute_pin_id`
    of each value."""
    if not _v1_active():
        return {fq: compute_pin_id(v) for fq, v in compiled.items()}
    from bootstrap.emit_v1 import link
    from marduk.v1 import seed as v1seed
    linked = link({**(context or {}), **compiled})
    return {fq: v1seed.pin_hash(_v1_pin(linked[fq])).hex() for fq in compiled}


def build_manifest(compiled: dict[str, Any], module: str) -> dict:
    """Build a pin manifest for a module's compiled output.

    Args:
        compiled: FQ name -> PLAN value dict (may contain entries from
                  multiple modules; only entries starting with `module.`
                  are included).
        module: Module name (e.g. 'Core.Nat').

    Returns:
        Dict with 'module' and 'pins' keys.
    """
    prefix = module + '.'
    if _v1_active():
        mine = {fq: v for fq, v in compiled.items() if fq.startswith(prefix)}
        rest = {fq: v for fq, v in compiled.items() if not fq.startswith(prefix)}
        return {'module': module, 'pins': dict(sorted(pin_ids(mine, rest).items()))}
    pins = {}
    for fq_name, plan_value in sorted(compiled.items()):
        if fq_name.startswith(prefix):
            pins[fq_name] = compute_pin_id(plan_value)
    return {'module': module, 'pins': pins}


def save_manifest(manifest: dict, path: str) -> None:
    """Write a manifest to a JSON file."""
    with open(path, 'w') as f:
        json.dump(manifest, f, indent=2, sort_keys=True)
        f.write('\n')


def load_manifest(path: str) -> dict:
    """Read a manifest from a JSON file."""
    with open(path) as f:
        return json.load(f)
