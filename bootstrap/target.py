"""Codegen targets: how law bodies are spelled.

``bootstrap/codegen.py`` builds values with ``dev.harness.plan``'s
``P``/``L``/``A``/``N`` and spells law bodies through the current target, so
one codegen can emit either PLAN dialect:

* :class:`ReaverTarget`: Reaver's PLAN (``vendor/reaver/src/hs/Plan.hs``).
  This is the default and reproduces codegen's historical output exactly.
* :class:`bootstrap.target_v1.V1Target`: PLAN v1 (``plan.md``), read by
  ``bootstrap.emit_v1``.  It must agree seed for seed with lowering the
  Reaver output after codegen (``tests/bootstrap/v1_oracle.py``, checked
  by ``tests/bootstrap/test_target_v1.py``).

In body syntax, both dialects quote a constant as ``(0 x)``, ``A(0, x)``,
and a one-argument call is ``(0 f x)``, ``A(A(0, f), x)``. They differ in:
* calls with more arguments;
* lets;
* raw constants (``const``);
* named primitive ops;
* respelling a body after a substitution (``subst``, for effect
  handlers' resume).
The methods below are the places where they differ.

The current target is per context (:func:`using`), with a process default
(:func:`set_default`); codegen reads it through :func:`current`.
"""

from __future__ import annotations

import contextlib
import contextvars
from typing import Any

from dev.harness.plan import A, L, N, P


def _nm(name: str) -> int:
    return int.from_bytes(name.encode("utf-8"), "little")

__all__ = ["ReaverTarget", "REAVER", "current", "using"]


class ReaverTarget:
    """Reaver's PLAN.  Body rules (``Plan.hs`` ``lawExp``, the harness's
    ``kal``/``judge``):
    * a natural ``b <= n`` is a variable;
    * ``(0 f x)`` is a call;
    * ``(0 x)`` is a quote;
    * ``(1 v k)`` at the top of a body is a let;
    * anything else is a constant.
    """

    name = "reaver"

    def call(self, f, *args):
        """A call in a body.  Reaver's call is binary, so ``f x y`` is
        ``(0 (0 f x) y)``."""
        result = f
        for arg in args:
            result = A(A(N(0), result), arg)
        return result

    def quote(self, x):
        """The constant ``x`` in a body: ``(0 x)``."""
        return A(N(0), x)

    def lit(self, k: int, arity: int):
        """The literal natural ``k`` in a body with ``arity`` variables:
        quoted only if it would read as a variable."""
        if k <= arity:
            return A(N(0), N(k))
        return N(k)

    def const(self, x):
        """A constant pin, law or value placed raw in a body.  Reaver reads
        anything that is not a natural, call or quote as a constant."""
        return x

    def let(self, rhs, body):
        """``(1 rhs body)``: bind ``rhs`` to the next variable in ``body``."""
        return A(A(N(1), rhs), body)

    def subst(self, body, idx: int, repl):
        """``body`` with the natural ``idx`` replaced by the body
        expression ``repl`` (codegen's virtual resume index).  Walks the
        App spine, not into pins or laws (another scope)."""
        if isinstance(body, int):
            return repl if body == idx else body
        if isinstance(body, A):
            return A(self.subst(body.fun, idx, repl), self.subst(body.arg, idx, repl))
        return body

    # Named primitive ops.  Reaver calls them through a gateway pin:
    # ``<66> ("Name" args..)`` for BPLAN, ``<82>`` for RPLAN.

    BPLAN = P(N(_nm("B")))
    RPLAN = P(N(_nm("R")))

    def prim(self, name: str, arity: int, rplan: bool = False):
        """The pinned law for the op ``name``: ``boot.plan``'s ``bplan`` /
        ``rplan`` macro, ``#{arity "Name" (<G> ("Name" 1 .. arity))}``."""
        gateway = self.RPLAN if rplan else self.BPLAN
        inner = self.call(self.quote(N(_nm(name))), *[N(k) for k in range(1, arity + 1)])
        return P(L(arity, _nm(name), self.call(gateway, inner)))

    def elim_top(self, p, l, a, z, m, o):
        """``Elim p l a z m o`` as a value (not in a law body)."""
        inner = A(A(A(A(A(A(N(_nm("Elim")), p), l), a), z), m), o)
        return A(self.BPLAN, inner)

    def elim_body(self, p, l, a, z, m, o):
        """``Elim p l a z m o`` in a law body, each argument a body
        expression."""
        inner = self.call(self.quote(N(_nm("Elim"))), p, l, a, z, m, o)
        return self.call(self.quote(self.BPLAN), inner)


REAVER = ReaverTarget()

_CURRENT: contextvars.ContextVar = contextvars.ContextVar("codegen_target", default=None)
_DEFAULT = REAVER


def current() -> Any:
    """The target set by the innermost :func:`using`, else the process
    default (:func:`set_default`; Reaver unless changed)."""
    return _CURRENT.get() or _DEFAULT


def set_default(target) -> None:
    """Make ``target`` the target wherever no :func:`using` is in force,
    in every thread.  The test harness sets it once, at import, for
    ``GALLOWGLASS_BACKEND=v1``."""
    global _DEFAULT
    _DEFAULT = target


@contextlib.contextmanager
def using(target):
    token = _CURRENT.set(target)
    try:
        yield target
    finally:
        _CURRENT.reset(token)
