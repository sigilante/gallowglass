"""The PLAN v1 codegen target.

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

Codegen still builds with ``dev.harness.plan``'s ``P``/``L``/``A``/``N``;
:class:`bootstrap.emit_v1.Reader` turns the result into ``marduk.v1`` values.
"""

from __future__ import annotations

from dev.harness.plan import A, N, is_app, is_nat

from bootstrap.v1_ops import OPS

__all__ = ["V1Target", "V1"]


class _NoV1:
    """A placeholder for something with no v1 translation (an RPLAN op, or a
    BPLAN op marduk.v1 does not have).  :class:`bootstrap.emit_v1.Reader`
    raises on it."""

    def __init__(self, why: str):
        self.why = why

    def __repr__(self):
        return f"<no v1: {self.why}>"

    def __eq__(self, other):
        return isinstance(other, _NoV1) and other.why == self.why

    def __hash__(self):
        return hash(("_NoV1", self.why))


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
