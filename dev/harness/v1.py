"""PLAN v1 backend: run gallowglass codegen output on ``marduk.v1``.

A probe for the PLAN v1 port.  The bootstrap still emits the Reaver-era
PLAN (three opcodes, BPLAN named ops through the ``<66>`` gateway, law
bodies read by Reaver's rules).  This module translates those values into
PLAN v1 (Ben's ``plan.md``) and evaluates them with ``marduk.v1``, so the
existing test suite can run against v1 without changing codegen:

    PYTHONPATH=~/Code/marduk/packages/marduk GALLOWGLASS_BACKEND=v1 pytest tests/

Results are translated back into the legacy ``P``/``L``/``A``/``N`` values
the tests expect, fully evaluated.

Translation
-----------

Values:

* a natural is itself;
* ``P(x)`` is ``Pin x``, except the legacy opcode pins ``P(0)``, ``P(1)``,
  ``P(2)`` (Pin, Law, Elim) and the BPLAN wrapper laws
  ``P(L(k, "Name", <66>("Name" 1 .. k)))``, which become the v1 primop or
  the ``marduk.v1.intrinsics`` law of that name;
* ``L(a, m, b)`` is ``Law a m b'``, with the body translated as below;
* ``A(<66>, ("Name" x ..))`` is a call of that op on the arguments;
* any other ``A(f, x)`` is a thunk of ``f`` applied to ``x``.

Law bodies are read by the legacy rules (``dev.harness.plan.kal`` and
``judge``) and written by the v1 rules (``plan.md`` "Instantiating a law
body"):

* a natural ``b <= n`` (``n`` = arity plus lets so far) is variable ``b``;
* ``(0 f x)`` is a call; chains of calls are flattened to ``(0 f x ..)``;
* ``(0 x)`` is the constant ``x``;
* ``(1 v k)`` at the top of a body is a let; a chain of them becomes one
  v1 let table ``(1 d .. r)``.  Variable numbering is the same in both;
* anything else is a constant.

Every constant is written quoted, ``(0 c)``.  That is needed in v1 where
it was not before: a bare pin or law as a whole body is a *selector* in
v1, a bare ``(2 t)`` is a primop, a bare ``(1 x)`` anywhere is a memo, and
a natural can become a variable once a let table adds holes.

Ops with no v1 meaning: ``Trace`` becomes a law returning its second
argument (v1 has no I/O).  RPLAN (``<82>``) calls are not translated and
raise :class:`Untranslatable`.
"""

from __future__ import annotations

import os as _os
import sys
from typing import Any

from dev.harness.plan import P, L, A, is_app, is_law, is_nat, is_pin, nat_str
from dev.harness.bplan import _COMPILER_JETS, _PRELUDE_JETS

try:
    from marduk.v1 import core, intrinsics, jets as v1jets
    from marduk.v1.core import Node, deref, data, primop
    from marduk.v1.core import LAW, PIN, CLO
except ImportError as e:  # pragma: no cover
    raise ImportError(
        "marduk.v1 not importable; put the marduk checkout on PYTHONPATH "
        "(e.g. PYTHONPATH=~/Code/marduk/packages/marduk)"
    ) from e


__all__ = ["bevaluate", "register_jets", "register_prelude_jets", "apply",
           "to_v1", "from_v1", "Untranslatable", "jet_collisions"]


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


_ELIM7 = primop(4)

# The v1 value for each BPLAN op, by name.  Arity in the second slot.
OPS: dict[str, tuple[Any, int]] = {
    "Pin": (primop(0), 1),
    # Reaver's BPLAN Law takes (arity name body), as v1's op 1 does.
    "Law": (primop(1), 3),
    "Force": (primop(2), 1),
    "Inc": (primop(3), 1),
    # Reaver's Elim has no first argument; v1's first is unused.
    "Elim": (_law(6, "Elim", _call(_q(_ELIM7), _q(0), 1, 2, 3, 4, 5, 6)), 6),
    "Trace": (_law(2, "Trace", 2), 2),
}
for _name, _val in intrinsics.INTRINSICS.items():
    OPS[_name] = (_val, intrinsics.ARITY[_name])

# Legacy direct-dispatch opcode pins.  The legacy opcode-1 Law takes
# (name arity body), unlike Reaver's BPLAN Law.
_OPCODE_PINS = {
    0: OPS["Pin"][0],
    1: _law(3, "LawNAB", _call(_q(primop(1)), 2, 1, 3)),
    2: OPS["Elim"][0],
}


# ---------------------------------------------------------------------------
# Legacy -> v1
# ---------------------------------------------------------------------------

# id(legacy) -> (legacy, v1).  The legacy object is kept so its id is not
# reused.  Sharing v1 thunks across evaluations is sound: PLAN is pure.
_TO: dict[int, tuple[Any, Any]] = {}


def _spine(v):
    """Flatten a legacy App spine: (head, [args])."""
    args = []
    while is_app(v):
        args.append(v.arg)
        v = v.fun
    args.reverse()
    return v, args


def _is_gateway(v, opcode: int) -> bool:
    return is_pin(v) and is_nat(v.val) and v.val == opcode


def _op_call_parts(inner_head, inner_args):
    """Name and arguments of a gateway call ``<66> ("Name" x ..)``."""
    if not is_nat(inner_head):
        raise Untranslatable(f"BPLAN call with non-nat name {inner_head!r}")
    name = nat_str(inner_head)
    if name not in OPS:
        raise Untranslatable(f"BPLAN op {name!r} has no v1 translation")
    op, k = OPS[name]
    if k != len(inner_args):
        raise Untranslatable(f"BPLAN op {name} wants {k} args, got {len(inner_args)}")
    return op, inner_args


def _wrapper_op(law):
    """If ``law`` is a BPLAN wrapper ``L(k, "Name", <66>("Name" 1..k))``,
    the v1 op it stands for; else None."""
    if not is_nat(law.name):
        return None
    try:
        h, args = _body_spine(law.body)
    except ValueError:
        return None
    if len(args) != 1 or not _is_gateway(_unquote(h), _BPLAN):
        return None
    ih, iargs = _body_spine(args[0])
    ih = _unquote(ih)
    if not is_nat(ih) or iargs != list(range(1, law.arity + 1)):
        return None
    name = nat_str(ih)
    if name not in OPS or OPS[name][1] != law.arity:
        return None
    return OPS[name][0]


def _unquote(e):
    if is_app(e) and is_nat(e.fun) and e.fun == 0:
        return e.arg
    return e


def _body_spine(e):
    """Flatten a legacy body call chain ``(0 (0 f x) y)``: (f, [x, y])."""
    args = []
    while is_app(e) and is_app(e.fun) and is_nat(e.fun.fun) and e.fun.fun == 0:
        args.append(e.arg)
        e = e.fun.arg
    if not args:
        raise ValueError("not a call")
    args.reverse()
    return e, args


def to_v1(v):
    """Translate a legacy value into a v1 value (lazily: apps become thunks)."""
    if isinstance(v, (Node,)):
        return v
    if type(v) is int:
        return v
    hit = _TO.get(id(v))
    if hit is not None and hit[0] is v:
        return hit[1]
    out = _to_v1(v)
    _TO[id(v)] = (v, out)
    return out


def _to_v1(v):
    if is_pin(v):
        x = v.val
        if is_nat(x):
            if x in _OPCODE_PINS:
                return _OPCODE_PINS[x]
            if x in (_BPLAN, _RPLAN):
                raise Untranslatable(f"bare gateway pin <{x}>")
            return core.pin(x)
        if is_law(x):
            op = _wrapper_op(x)
            if op is not None:
                return op
        return core.pin(to_v1(x))
    if is_law(v):
        name = _FQ_NAME.get(id(v), v.name)
        out = core.law(v.arity, to_v1(name), _body(v.body, v.arity))
        # v1 jets fire only on pinned laws; the bootstrap leaves most laws
        # unpinned, so the jetted ones are pinned here.
        return core.pin(out) if id(v) in _PIN_IDS else out
    if is_app(v):
        h, args = _spine(v)
        if _is_gateway(h, _RPLAN):
            raise Untranslatable("RPLAN call (I/O) has no v1 translation")
        if _is_gateway(h, _BPLAN) and args:
            ih, iargs = _spine(args[0])
            op, xs = _op_call_parts(ih, iargs)
            return core._thunks(op, [to_v1(x) for x in xs + args[1:]])
        return core._thunks(to_v1(h), [to_v1(x) for x in args])
    raise TypeError(f"to_v1: unknown legacy value {v!r}")


def _body(b, n: int):
    """Translate a legacy law body (arity ``n``) into a v1 body."""
    ds = []
    while (is_app(b) and is_app(b.fun) and is_nat(b.fun.fun)
           and b.fun.fun == 1):
        ds.append(_expr(b.fun.arg, n))
        n += 1
        b = b.arg
    r = _expr(b, n)
    return data(1, *ds, r) if ds else r


def _expr(e, n: int):
    if is_nat(e):
        return e if e <= n else _q(e)
    if is_app(e):
        if is_app(e.fun) and is_nat(e.fun.fun) and e.fun.fun == 0:
            h, args = _body_spine(e)
            hc = _unquote(h) if _is_const_expr(h, n) else None
            if hc is not None and _is_gateway(hc, _RPLAN):
                raise Untranslatable("RPLAN call (I/O) has no v1 translation")
            if hc is not None and _is_gateway(hc, _BPLAN):
                # (0 <66> ("Name" x ..) extra ..): the op call, applied on.
                try:
                    ih, iargs = _body_spine(args[0])
                except ValueError:
                    raise Untranslatable("BPLAN gateway applied to a non-call")
                if not _is_const_expr(ih, n):
                    raise Untranslatable("BPLAN op name is not a constant")
                op, xs = _op_call_parts(_unquote(ih), iargs)
                return _call(_q(op), *[_expr(x, n) for x in xs + args[1:]])
            return _call(_expr(h, n), *[_expr(x, n) for x in args])
        if is_nat(e.fun) and e.fun == 0:
            return _q(to_v1(e.arg))
    return _q(to_v1(e))


def _is_const_expr(e, n: int) -> bool:
    """Whether the legacy body expression ``e`` is a constant (not a
    variable or a call)."""
    if is_nat(e):
        return e > n
    if is_app(e) and is_app(e.fun) and is_nat(e.fun.fun) and e.fun.fun == 0:
        return False
    return True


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
#: ids of unpinned legacy laws that get a jet, so to_v1 pins them.
_PIN_IDS: set[int] = set()
#: id(top-level law) -> FQ name nat, when V1_FQ_NAMES=1.
_FQ_NAME: dict[int, int] = {}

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
