"""PLAN v1 backend: run gallowglass codegen output on ``marduk.v1``.

With ``GALLOWGLASS_BACKEND=v1``, ``dev.harness.eval`` makes the v1 codegen
target the default (``bootstrap/target_v1.py``), so codegen spells PLAN v1
(Ben's ``plan.md``) and this module reads its output into ``marduk.v1``
values and evaluates them, so the tests that evaluate through
``dev.harness.eval`` run against v1:

    PYTHONPATH=~/Code/marduk/packages/marduk GALLOWGLASS_BACKEND=v1 pytest tests/

Modules marked ``reaver_only``, and ``tests/reaver/``, still compile and run
Reaver under that command (``tests/conftest.py``).

Results are translated back into the legacy ``P``/``L``/``A``/``N`` values
the tests expect, fully evaluated.

The reading is :class:`bootstrap.emit_v1.Reader` with the back end's
linking policy (:func:`bootstrap.emit_v1.link_policy`), applied to each
compiled dict that registers jets.  Here it runs with a shared memo, so
results translated back keep their identity, and top-level values are not
normalised ahead of time.  Values built by hand in tests are read by the
same v1 rules; a hand-built Reaver multi-argument call or let reads
differently.
"""

from __future__ import annotations

import os as _os
import sys
from typing import Any

from dev.harness.plan import P, L, A, is_law, is_nat, is_pin, nat_str
from dev.harness.bplan import _COMPILER_JETS, _PRELUDE_JETS

try:
    from marduk.v1 import core, jets as v1jets
    from marduk.v1.core import deref
    from marduk.v1.core import LAW, PIN, CLO
except ImportError as e:  # pragma: no cover
    raise ImportError(
        "marduk.v1 not importable; put the marduk checkout on PYTHONPATH "
        "(e.g. PYTHONPATH=~/Code/marduk/packages/marduk)"
    ) from e


__all__ = ["bevaluate", "register_jets", "register_prelude_jets", "apply",
           "to_v1", "from_v1", "Untranslatable", "jet_collisions"]


from bootstrap.emit_v1 import Reader, Untranslatable, link_policy  # noqa: E402


# id(legacy) -> (legacy, v1), shared by to_v1 and from_v1 so round trips
# keep identity.
_TO: dict[int, tuple[Any, Any]] = {}
#: ids of unpinned legacy laws that get a jet, so to_v1 pins them.
_PIN_IDS: set[int] = set()
#: id(top-level law) -> name nat (link_policy: its FQ name).
_FQ_NAME: dict[int, int] = {}

_READ = Reader(names=_FQ_NAME, pinned=_PIN_IDS, memo=_TO)


def to_v1(v):
    """Translate a legacy value into a v1 value (lazily: apps become thunks)."""
    return _READ.value(v)


# ---------------------------------------------------------------------------
# v1 -> legacy
# ---------------------------------------------------------------------------

def from_v1(v, _depth: int = 0):
    """Evaluate ``v`` fully and translate it back into a legacy value."""
    v = deref(core.eval_(v))
    if type(v) is int:
        return v
    if v.k == PIN:
        out = P(from_v1(v.x))
    elif v.k == LAW:
        # The v1 body is kept as-is inside the legacy L (translating it
        # back would need the inverse of Reader.body); such an L is only
        # valid through the _TO round trip below, never read afresh.
        out = L(deref(v.x), from_v1(v.y), v.z)
    elif v.k == CLO:
        out = from_v1(v.x)
        for item in v.y:
            out = A(out, from_v1(item))
    else:  # pragma: no cover
        raise TypeError(f"from_v1: unexpected node kind {v.k}")
    if not isinstance(out, int):
        _TO[id(out)] = (out, v)
    return out


# ---------------------------------------------------------------------------
# Public surface (mirrors dev.harness.marduk)
# ---------------------------------------------------------------------------

def bevaluate(val):
    old = sys.getrecursionlimit()
    sys.setrecursionlimit(max(old, 50_000))
    try:
        return from_v1(to_v1(val))
    finally:
        sys.setrecursionlimit(old)


def apply(f, x):
    return A(f, x)


# Jets whose functions call back into the legacy evaluator: not usable here.
_SKIP_JETS = {"Compiler.emit_bind", "Compiler.emit_program"}
_SKIP_PREFIXES = ("Core.List.",)

#: (name, arity) -> list of FQ names registered under it, for the report.
REGISTERED: dict[tuple[int, int], list[str]] = {}
#: (name, arity) keys claimed by two different laws: no jet registered.
AMBIGUOUS: dict[tuple[int, int], list[str]] = {}

def _mark_toplevel(compiled: dict) -> None:
    """The back end's linking policy (every top-level law pinned and named
    by FQ name), so the harness runs what bootstrap.emit_v1.link emits."""
    link_policy(compiled, _FQ_NAME, _PIN_IDS, _PIN_KEEP)


_PIN_KEEP: list = []
_KEY_LAW: dict[tuple[int, int], Any] = {}


def _wrap(fn):
    def jet(*args):
        vals = []
        for a in args:
            x = deref(core.eval_(a))
            vals.append(x if type(x) is int else from_v1(x))
        r = fn(*vals)
        return to_v1(r)
    return jet


def _register(table: dict, compiled: dict) -> None:
    for fq, (arity, fn) in table.items():
        if fq in _SKIP_JETS or fq.startswith(_SKIP_PREFIXES):
            continue
        lv = compiled.get(fq)
        if lv is None:
            continue
        if is_pin(lv) and is_law(lv.val):
            lw = lv.val
        elif is_law(lv):
            lw = lv
        else:
            continue
        if not is_nat(lw.name) or lw.arity != arity:
            continue
        key = (_FQ_NAME.get(id(lw), lw.name), lw.arity)
        if key in AMBIGUOUS:
            AMBIGUOUS[key].append(fq)
            continue
        prev = _KEY_LAW.get(key)
        if prev is not None and prev is not lw and prev != lw:
            # Two different laws share a name and arity: a name-keyed
            # jet would run for both.  Register neither.
            AMBIGUOUS[key] = REGISTERED.pop(key, []) + [fq]
            v1jets.unregister_jet(lw.name, lw.arity)
            continue
        _KEY_LAW[key] = lw
        if is_law(lv) and id(lv) not in _PIN_IDS:
            if id(lv) in _TO:
                raise RuntimeError(f"{fq} translated before its jet was registered")
            _PIN_IDS.add(id(lv))
            _PIN_KEEP.append(lv)
        REGISTERED.setdefault(key, [])
        if fq not in REGISTERED[key]:
            REGISTERED[key].append(fq)
        v1jets.register_jet(key[0], lw.arity, _wrap(fn))


def register_jets(compiled: dict) -> None:
    v1jets.clear_jets()
    REGISTERED.clear()
    AMBIGUOUS.clear()
    _KEY_LAW.clear()
    v1jets.install_intrinsic_jets()
    _mark_toplevel(compiled)
    _register(_COMPILER_JETS, compiled)


def register_prelude_jets(compiled: dict) -> None:
    if not v1jets._REGISTRY:
        v1jets.install_intrinsic_jets()
    _mark_toplevel(compiled)
    _register(_PRELUDE_JETS, compiled)


def jet_collisions(compiled: dict) -> dict[str, list[str]]:
    """Laws in ``compiled`` that a registered jet would replace though they
    are not the law the jet was written for: same name and arity, other
    FQ name.  Keyed by the law's name."""
    out: dict[str, list[str]] = {}
    for fq, lv in compiled.items():
        lw = lv.val if is_pin(lv) and is_law(lv.val) else lv if is_law(lv) else None
        if lw is None or not is_nat(lw.name):
            continue
        owners = REGISTERED.get((_FQ_NAME.get(id(lw), lw.name), lw.arity))
        if owners and fq not in owners:
            out.setdefault(nat_str(lw.name), []).append(fq)
    return out


v1jets.install_intrinsic_jets()

# Reaver shares the results of lets and arguments; v1 by name does not,
# and some gallowglass code is exponential without sharing.  V1_STRATEGY
# picks: "need" (default) or "name".
core.set_memoize(_os.environ.get("V1_STRATEGY", "need") == "need")
