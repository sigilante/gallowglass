"""The PLAN v1 codegen target, and the reader that turns its output into
``marduk.v1`` values.

Under :class:`V1Target` (``with bootstrap.target.using(V1):``), codegen
spells law bodies by the v1 rules (``plan.md``, "Instantiating a law body"):

* a call is one flat spine ``(0 f x ..)``. A call built on a call extends
  it, so ``f x y`` is ``(0 f x y)``, not ``(0 (0 f x) y)``;
* an argument that is itself a call is shared, ``(1 x)``. Reaver shares
  arguments, but a v1 call is by name and only a memo is evaluated once;
* a let is one flat table ``(1 d .. r)``, and each binding is shared;
* a literal natural is always quoted;
* named ops are the v1 primops and ``marduk.v1.intrinsics`` laws,
  embedded as ``marduk.v1`` nodes.

Codegen still builds with ``dev.harness.plan``'s ``P``/``L``/``A``/``N``.
:func:`read` turns the result into ``marduk.v1`` values by shape alone:
* outside law bodies, an application is a thunk;
* inside a law body, the spine is body syntax:
  - ``[0 x]`` is a quote;
  - ``[0 f ..]`` is a call;
  - ``[1 x]`` is a memo;
  - ``[1 d .. r]`` at the top is a let table;
  - a natural is a variable when it is in scope and quoted otherwise;
  - anything else is a constant and is quoted (a bare pin or law at the top
    of a v1 body would otherwise be a selector).

:func:`link` applies ``bootstrap.emit_v1``'s linking policy, so its output
can be compared seed for seed with ``emit_v1.link`` of the Reaver output.
"""

from __future__ import annotations

from typing import Any

from dev.harness.plan import A, N, is_app, is_law, is_nat, is_pin

from marduk.v1 import core
from marduk.v1.core import Node, data, PIN

from bootstrap.emit_v1 import OPS, Untranslatable, link_with

__all__ = ["V1Target", "V1", "read", "link", "Untranslatable"]


def _nm(name: str) -> int:
    return int.from_bytes(name.encode("utf-8"), "little")


class _NoV1:
    """A placeholder for something with no v1 translation (an RPLAN op, or a
    BPLAN op marduk.v1 does not have).  :func:`read` raises on it."""

    def __init__(self, why: str):
        self.why = why

    def __repr__(self):
        return f"<no v1: {self.why}>"


def _spine(x):
    """``(head, items)`` of a harness App spine; ``(x, [])`` otherwise."""
    items = []
    while is_app(x):
        items.append(x.arg)
        x = x.fun
    items.reverse()
    return x, items


def _build(head, items):
    out = head
    for i in items:
        out = A(out, i)
    return out


def _is_body_form(x, tag: int, min_items: int, max_items: int | None = None) -> bool:
    if not is_app(x):
        return False
    h, items = _spine(x)
    return (is_nat(h) and h == tag and len(items) >= min_items
            and (max_items is None or len(items) <= max_items))


def _is_call(x) -> bool:
    return _is_body_form(x, 0, 2)


def _is_quote(x) -> bool:
    return _is_body_form(x, 0, 1, 1)


def _is_table(x) -> bool:
    return _is_body_form(x, 1, 2)


class V1Target:
    name = "v1"

    def call(self, f, *args):
        if not args:
            return f
        items = _spine(f)[1] if _is_call(f) else [f]
        return _build(N(0), list(items) + [self._share(a) for a in args])

    def _share(self, a):
        return A(N(1), a) if _is_call(a) else a

    def quote(self, x):
        return A(N(0), x)

    def lit(self, k: int, arity: int):
        return A(N(0), N(k))

    def const(self, x):
        return A(N(0), x)

    def let(self, rhs, body):
        rest = _spine(body)[1] if _is_table(body) else [body]
        return _build(N(1), [self._share(rhs)] + list(rest))

    def subst(self, body, idx: int, repl):
        """``body`` with the variable ``idx`` replaced by the body
        expression ``repl``, respelled: a call whose head becomes a call
        is flattened, and an argument or binding that becomes a call is
        shared.  Quotes are constants and are left alone; a v1 literal is
        always quoted, so a bare natural is always a variable."""
        if is_nat(body):
            return repl if body == idx else body
        if _is_call(body):
            _, items = _spine(body)
            return self.call(*[self.subst(i, idx, repl) for i in items])
        if _is_table(body):
            _, items = _spine(body)
            ds = [self._share(self.subst(d, idx, repl)) for d in items[:-1]]
            return _build(N(1), ds + [self.subst(items[-1], idx, repl)])
        if _is_body_form(body, 1, 1, 1):
            return A(N(1), self.subst(body.arg, idx, repl))
        return body

    def prim(self, name: str, arity: int, rplan: bool = False):
        if rplan:
            return _NoV1(f"RPLAN op {name}")
        op = OPS.get(name)
        if op is None or op[1] != arity:
            return _NoV1(f"BPLAN op {name}/{arity}")
        return op[0]

    def elim_top(self, p, l, a, z, m, o):
        return _build(OPS["Elim"][0], [p, l, a, z, m, o])

    def elim_body(self, p, l, a, z, m, o):
        return self.call(self.quote(OPS["Elim"][0]), p, l, a, z, m, o)


V1 = V1Target()


# ---------------------------------------------------------------------------
# Reading the target's output into marduk.v1 values
# ---------------------------------------------------------------------------

class _Reader:
    def __init__(self, names: dict[int, int], pinned: set[int]):
        self.names = names
        self.pinned = pinned
        self.memo: dict[int, tuple[Any, Any]] = {}

    def value(self, v):
        if type(v) is int or isinstance(v, Node):
            return v
        if isinstance(v, _NoV1):
            raise Untranslatable(v.why)
        hit = self.memo.get(id(v))
        if hit is not None and hit[0] is v:
            return hit[1]
        out = self._value(v)
        self.memo[id(v)] = (v, out)
        return out

    def _value(self, v):
        if is_nat(v):
            return int(v)
        if is_pin(v):
            x = v.val
            if is_nat(x) and int(x) in (_nm("B"), _nm("R")):
                raise Untranslatable(f"gateway pin <{int(x)}> under the v1 target")
            if is_law(x) and id(x) in self.pinned:
                return self.value(x)
            if isinstance(x, Node) and x.k == PIN:
                return x            # a v1 op, already a pin
            return core.pin(self.value(x))
        if is_law(v):
            name = self.names.get(id(v), v.name)
            out = core.law(v.arity, self.value(name), self.body(v.body, v.arity))
            return core.pin(out) if id(v) in self.pinned else out
        if is_app(v):
            h, items = _spine(v)
            return core._thunks(self.value(h), [self.value(i) for i in items])
        raise TypeError(f"read: unknown value {v!r}")

    def body(self, b, n: int):
        if _is_table(b):
            _, items = _spine(b)
            ds, r = items[:-1], items[-1]
            # Each binding at its own depth, as codegen built it.
            out = [self.expr(d, n + i) for i, d in enumerate(ds)]
            return data(1, *out, self.expr(r, n + len(ds)))
        return self.expr(b, n)

    def expr(self, e, n: int):
        if is_nat(e):
            return int(e) if e <= n else data(0, int(e))
        if isinstance(e, Node):
            return data(0, e)
        if is_app(e):
            h, items = _spine(e)
            if is_nat(h) and h == 0:
                if len(items) == 1:
                    return data(0, self.value(items[0]))
                return data(0, *[self.expr(i, n) for i in items])
            if is_nat(h) and h == 1:
                if len(items) == 1:
                    return data(1, self.expr(items[0], n))
                raise ValueError("a let table below the top of a law body")
        return data(0, self.value(e))


def read(v, names: dict[int, int] | None = None, pinned: set[int] | None = None):
    """``v``, built under :data:`V1`, as a ``marduk.v1`` value (lazy)."""
    return _Reader(names or {}, pinned or set()).value(v)


def link(compiled: dict[str, Any], *, by_need: bool = True) -> dict[str, Any]:
    """As :func:`bootstrap.emit_v1.link`, for output built under :data:`V1`."""
    return link_with(compiled, _Reader, by_need=by_need)
