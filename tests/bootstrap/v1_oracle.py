"""The Reaver->v1 lowering: a test oracle for the v1 codegen target.

Codegen once emitted only Reaver-era PLAN (three opcodes, BPLAN named ops
called through the ``<66>`` gateway, law bodies read by Reaver's rules),
and ``bootstrap/emit_v1.py`` lowered that to PLAN v1 after the fact.
Codegen now spells v1 directly (``bootstrap/target_v1.py``); this
lowering is kept here so that the two routes can be compared seed for seed
(``tests/bootstrap/test_target_v1.py``).  They are independent in how they
spell law bodies; they share the op table (``bootstrap.v1_ops.OPS``), the
linking policy and ``emit_v1.link_with``, which the oracle does not check.

Values:
* a natural is itself;
* ``P(x)`` becomes ``Pin x``, except that a BPLAN wrapper law
  ``P(L(k, m, <66>("Name" 1 .. k)))`` becomes the v1 primop or
  ``marduk.v1.intrinsics`` law ``Name``. The wrapper's own name ``m`` (for
  example ``Core.PLAN.inc``) is dropped: the wrapper and the op are the same
  function. A pinned natural is data; the old opcode pins ``P(0..2)`` are not
  emitted by codegen and are not treated as ops;
* ``L(a, m, b)`` becomes ``Law a m b'``, with the body lowered as below;
* ``A(<66>, ("Name" x ..))`` becomes a call of that op on the arguments;
* any other ``A(f, x)`` becomes a thunk of ``f`` applied to ``x``.

Law bodies are read by the legacy rules (``dev.harness.plan.kal`` and
``judge``) and written by the v1 rules (``plan.md``, "Instantiating a law
body"):
* a natural ``b <= n`` is variable ``b``, where ``n`` is the arity plus the
  lets so far;
* ``(0 f x)`` is a call, and a chain of calls is flattened to ``(0 f x ..)``;
* ``(0 x)`` is the constant ``x``;
* ``(1 v k)`` at the top of a body is a let. A chain of them becomes one v1 let
  table ``(1 d .. r)``; variable numbering is the same in both;
* anything else is a constant.

A let binding or a call argument that is itself a call is written by need,
``(1 x)``: Reaver shares lets and arguments, while a v1 call is by name and
only a memo is evaluated once.

Every constant is written quoted, ``(0 c)``. Reaver didn't need that, but v1
does:
* a bare pin or law as a whole body is a *selector*;
* a bare ``(2 t)`` is a primop;
* a bare ``(1 x)`` anywhere is a memo;
* a natural can become a variable once a let table adds holes.

Ops with no v1 meaning:
* ``Trace`` becomes a law that returns its second argument (v1 has no I/O);
* RPLAN (``<82>``) calls raise :class:`Untranslatable`.
"""

from __future__ import annotations

from typing import Any

from dev.harness.plan import is_app, is_law, is_nat, is_pin, nat_str

from marduk.v1 import core
from marduk.v1.core import Node, data, CLO

from bootstrap.emit_v1 import link_with
from bootstrap.v1_ops import OPS, Untranslatable, _BPLAN, _RPLAN, _q, _call

__all__ = ["Lowerer", "link", "Untranslatable"]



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
    """The op and arguments of a gateway call ``<66> ("Name" x ..)``."""
    if not is_nat(inner_head):
        raise Untranslatable(f"BPLAN call with non-nat name {inner_head!r}")
    name = nat_str(inner_head)
    if name not in OPS:
        raise Untranslatable(f"BPLAN op {name!r} has no v1 translation")
    op, k = OPS[name]
    if k != len(inner_args):
        raise Untranslatable(f"BPLAN op {name} wants {k} args, got {len(inner_args)}")
    return op, inner_args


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
    try:
        ih, iargs = _body_spine(args[0])
    except ValueError:
        return None
    ih = _unquote(ih)
    if not is_nat(ih) or iargs != list(range(1, law.arity + 1)):
        return None
    name = nat_str(ih)
    if name not in OPS or OPS[name][1] != law.arity:
        return None
    return OPS[name][0]


def _is_quote(x) -> bool:
    """Whether the v1 body expression ``x`` is a quoted constant ``(0 c)``."""
    x = core.deref(x)
    return (type(x) is Node and x.k == CLO and core.deref(x.x) == 0
            and len(x.y) == 1)


def _is_const_expr(e, n: int) -> bool:
    """Whether the legacy body expression ``e`` is a constant (not a
    variable or a call)."""
    if is_nat(e):
        return e > n
    if is_app(e) and is_app(e.fun) and is_nat(e.fun.fun) and e.fun.fun == 0:
        return False
    return True


class Lowerer:
    """Reaver-form values to v1 values.  Apps become thunks and are not
    run, but building a pin evaluates its contents (``core.pin``) and
    building a law normalises its name and body (``core.law``), so
    constants inside a pinned value or a law body are evaluated here, and
    a divergent one does not return.

    ``names`` maps ``id(law)`` to the name nat to give that law instead of
    its own; ``pinned`` holds the ids of bare laws to pin.  ``memo`` maps
    ``id(legacy)`` to ``(legacy, v1)`` (the legacy object is kept so its id
    is not reused); pass a dict to share it.  Sharing v1 values across
    evaluations is sound: PLAN is pure.
    """

    def __init__(self, names: dict[int, int] | None = None,
                 pinned: set[int] | None = None,
                 memo: dict[int, tuple[Any, Any]] | None = None):
        self.names = {} if names is None else names
        self.pinned = set() if pinned is None else pinned
        self.memo = {} if memo is None else memo

    def value(self, v):
        if type(v) is int or isinstance(v, Node):
            return v
        hit = self.memo.get(id(v))
        if hit is not None and hit[0] is v:
            return hit[1]
        out = self._value(v)
        self.memo[id(v)] = (v, out)
        return out

    def _value(self, v):
        if is_pin(v):
            x = v.val
            if is_nat(x):
                # A pinned natural is data (e.g. a pin-wrapped nullary
                # constructor).  Codegen no longer emits the old opcode
                # pins P(0)/P(1)/P(2); it calls Pin/Law/Elim by name.
                if x in (_BPLAN, _RPLAN):
                    raise Untranslatable(f"bare gateway pin <{x}>")
                return core.pin(x)
            if is_law(x):
                op = _wrapper_op(x)
                if op is not None:
                    return op
                if id(x) in self.pinned:
                    # value(x) is already this law's pin; pinning again
                    # would give a second identity.
                    return self.value(x)
            return core.pin(self.value(x))
        if is_law(v):
            name = self.names.get(id(v), v.name)
            out = core.law(v.arity, self.value(name), self.body(v.body, v.arity))
            return core.pin(out) if id(v) in self.pinned else out
        if is_app(v):
            h, args = _spine(v)
            if _is_gateway(h, _RPLAN):
                raise Untranslatable("RPLAN call (I/O) has no v1 translation")
            if _is_gateway(h, _BPLAN) and args:
                ih, iargs = _spine(args[0])
                op, xs = _op_call_parts(ih, iargs)
                return core._thunks(op, [self.value(x) for x in xs + args[1:]])
            return core._thunks(self.value(h), [self.value(x) for x in args])
        raise TypeError(f"Lowerer: unknown legacy value {v!r}")

    def body(self, b, n: int):
        """A legacy law body of arity ``n``, as a v1 body."""
        ds = []
        while (is_app(b) and is_app(b.fun) and is_nat(b.fun.fun)
               and b.fun.fun == 1):
            # Each binding at its own depth, as Reaver reads it.  v1 let
            # tables are recursive, but a binding lowered here refers only
            # to variables it could see, and every other natural is quoted.
            ds.append(self.shared(b.fun.arg, n))
            n += 1
            b = b.arg
        r = self.expr(b, n)
        return data(1, *ds, r) if ds else r

    def shared(self, e, n: int):
        """``e`` by need: ``(1 e')`` unless it is a variable or a
        constant.  Reaver shares lets and arguments; a v1 call is by name,
        and only a memo is evaluated once."""
        x = self.expr(e, n)
        if type(x) is int or _is_quote(x):
            return x
        return data(1, x)

    def expr(self, e, n: int):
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
                    return _call(_q(op), *[self.shared(x, n) for x in xs + args[1:]])
                return _call(self.expr(h, n), *[self.shared(x, n) for x in args])
            if is_nat(e.fun) and e.fun == 0:
                return _q(self.value(e.arg))
        return _q(self.value(e))


def link(compiled: dict[str, Any], *, by_need: bool = True) -> dict[str, Any]:
    """As :func:`bootstrap.emit_v1.link`, for Reaver-form ``compiled``
    (built under the default Reaver target)."""
    return link_with(compiled, lambda names, pinned: Lowerer(names=names, pinned=pinned),
                     by_need=by_need)
