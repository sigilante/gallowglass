"""The PLAN v1 values of the named ops codegen calls, for both the v1
target (``bootstrap.target_v1``) and the Reaver->v1 lowering kept as a test
oracle (``tests/bootstrap/v1_oracle.py``)."""

from __future__ import annotations

from typing import Any

from marduk.v1 import core, intrinsics
from marduk.v1.core import Node, data, primop

__all__ = ["Untranslatable", "OPS"]


class Untranslatable(Exception):
    """A legacy value with no PLAN v1 translation (RPLAN I/O, bare gateway)."""


_BPLAN = 66      # strNat("B")
_RPLAN = 82      # strNat("R")


def _nm(s: str) -> int:
    return int.from_bytes(s.encode(), "little")


def _law(arity: int, name: str, body) -> Node:
    return core.pin(core.law(arity, _nm(name), body))


def _q(x):
    return data(0, x)


def _call(f, *xs):
    return data(0, f, *xs)


# The v1 value for each BPLAN op, by name, and its arity.
OPS: dict[str, tuple[Any, int]] = {
    "Pin": (primop(0), 1),
    # Reaver's BPLAN Law takes (a name body), in v1's op 1 order (arity name
    # body), but makes a law of arity a+1 (Plan.hs: L (nat a + 1) m b).
    "Law": (_law(3, "Law", _call(_q(primop(1)), _call(_q(primop(3)), 1), 2, 3)), 3),
    "Force": (primop(2), 1),
    "Inc": (primop(3), 1),
    # Reaver's Elim has no first argument; v1's first is unused.
    "Elim": (_law(6, "Elim", _call(_q(primop(4)), _q(0), 1, 2, 3, 4, 5, 6)), 6),
    "Trace": (_law(2, "Trace", 2), 2),
}
for _name, _val in intrinsics.INTRINSICS.items():
    OPS[_name] = (_val, intrinsics.ARITY[_name])
