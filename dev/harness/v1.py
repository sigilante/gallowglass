"""PLAN v1 backend: run gallowglass codegen output on ``marduk.v1``.

A probe for the PLAN v1 port.  The bootstrap still emits the Reaver-era
PLAN (three opcodes, BPLAN named ops through the ``<66>`` gateway, law
bodies read by Reaver's rules).  This module translates those values into
PLAN v1 (Ben's ``plan.md``) and evaluates them with ``marduk.v1``, so the
existing test suite can run against v1 without changing codegen:

    PYTHONPATH=~/Code/marduk/packages/marduk GALLOWGLASS_BACKEND=v1 pytest tests/

Results are translated back into the legacy ``P``/``L``/``A``/``N`` values
the tests expect, fully evaluated.

The translation is :class:`bootstrap.emit_v1.Lowerer`, shared with the
compiler's v1 output pass; see that module for the rules.  Here it runs with
a shared memo, so results translated back keep their identity, and pins
only the laws that get a jet (plus the experiments below).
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


from bootstrap.emit_v1 import Lowerer, OPS, Untranslatable, _nm  # noqa: E402,F401


# id(legacy) -> (legacy, v1), shared by to_v1 and from_v1 so round trips
# keep identity.
_TO: dict[int, tuple[Any, Any]] = {}
#: ids of unpinned legacy laws that get a jet, so to_v1 pins them.
_PIN_IDS: set[int] = set()
#: id(top-level law) -> name nat, under V1_FQ_NAMES / V1_PLANCHEZ_JETS.
_FQ_NAME: dict[int, int] = {}

_LOWER = Lowerer(names=_FQ_NAME, pinned=_PIN_IDS, memo=_TO)


def to_v1(v):
    """Translate a legacy value into a v1 value (lazily: apps become thunks)."""
    return _LOWER.value(v)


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
        # The v1 body is kept as-is; translating it back would need the
        # inverse of _body.  Round trips go through _TO below.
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

# Experiments (plans/plan-v1-port.md): V1_PIN_ALL=1 pins every top-level
# law; V1_FQ_NAMES=1 names top-level laws by FQ name.
_PIN_ALL = _os.environ.get("V1_PIN_ALL") == "1"
_FQ_NAMES = _os.environ.get("V1_FQ_NAMES") == "1"
# V1_PLANCHEZ_JETS=1 names the prelude laws that agree with planchez's jet
# table on naturals by that table's names, so planchez's native jets run them.
# Differences: the jets evaluate both arguments, and Div gives 0 for a zero
# divisor where div_nat loops.
_PLANCHEZ_JETS = _os.environ.get("V1_PLANCHEZ_JETS") == "1"
PLANCHEZ_NAMES = {
    "Core.Nat.add": "Add", "Core.Nat.sub": "Sub",
    "Core.Nat.mul": "Mul", "Core.Nat.div_nat": "Div",
}


def _mark_toplevel(compiled: dict) -> None:
    for fq, lv in compiled.items():
        lw = lv.val if is_pin(lv) and is_law(lv.val) else lv if is_law(lv) else None
        if lw is None or id(lw) in _TO:
            continue
        if _PLANCHEZ_JETS and fq in PLANCHEZ_NAMES:
            _FQ_NAME[id(lw)] = _nm(PLANCHEZ_NAMES[fq])
            _PIN_KEEP.append(lw)
            if is_law(lv) and id(lv) not in _PIN_IDS:
                _PIN_IDS.add(id(lv))
                _PIN_KEEP.append(lv)
        if _FQ_NAMES and id(lw) not in _FQ_NAME:
            _FQ_NAME[id(lw)] = _nm(fq)
            _PIN_KEEP.append(lw)
        if _PIN_ALL and is_law(lv) and id(lv) not in _PIN_IDS:
            _PIN_IDS.add(id(lv))
            _PIN_KEEP.append(lv)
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
