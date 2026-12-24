"""Lower gallowglass codegen output to PLAN v1, and write it out.

The bootstrap's codegen produces Reaver-era PLAN:
- three opcodes;
- BPLAN named ops called through the ``<66>`` gateway;
- law bodies read by Reaver's rules.

This pass lowers those values to PLAN v1, as defined in Ben's ``plan.md``. It
builds ``marduk.v1`` values, and writes them out in two forms:

* **seeds**, per ``seed.md``. A pin's identity is the SHA-256 of its seed, so
  equality of seeds is the fixed point;
* **``.plan`` text**, the program notation that ``planspec``, planchez and
  ``marduk.v1.notation`` read: one definition per pin, dependencies first. It
  is a view for diffing and reading. The seeds are what count.

Policy, for top-level values (``lower``):
* every top-level law is pinned (v1 jets fire only on pinned laws);
* a top-level law is named by its FQ name. When one law is bound to several
  names, the first in ``compiled`` order wins;
* every top-level value is normalised. A seed holds a value in normal form, so
  a top-level computation runs at compile time.

Values:
* a natural is itself;
* ``P(x)`` becomes ``Pin x``, with two exceptions, which become the v1 primop
  or the ``marduk.v1.intrinsics`` law of that name:
  - the legacy opcode pins ``P(0)``, ``P(1)`` and ``P(2)`` (Pin, Law, Elim);
  - the BPLAN wrapper laws ``P(L(k, "Name", <66>("Name" 1 .. k)))``;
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

from typing import Any, Iterable

from dev.harness.plan import is_app, is_law, is_nat, is_pin, nat_str

from marduk.v1 import core, intrinsics, seed as _seed
from marduk.v1.core import Node, data, primop, LAW, PIN, CLO

__all__ = ["Untranslatable", "Lowerer", "OPS", "lower", "seeds", "plan_text",
           "plan_words"]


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
    # Reaver's BPLAN Law takes (arity name body), as v1's op 1 does.
    "Law": (primop(1), 3),
    "Force": (primop(2), 1),
    "Inc": (primop(3), 1),
    # Reaver's Elim has no first argument; v1's first is unused.
    "Elim": (_law(6, "Elim", _call(_q(primop(4)), _q(0), 1, 2, 3, 4, 5, 6)), 6),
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


def _is_const_expr(e, n: int) -> bool:
    """Whether the legacy body expression ``e`` is a constant (not a
    variable or a call)."""
    if is_nat(e):
        return e > n
    if is_app(e) and is_app(e.fun) and is_nat(e.fun.fun) and e.fun.fun == 0:
        return False
    return True


class Lowerer:
    """Legacy values to v1 values.  Apps become thunks: nothing is evaluated.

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
                if x in _OPCODE_PINS:
                    return _OPCODE_PINS[x]
                if x in (_BPLAN, _RPLAN):
                    raise Untranslatable(f"bare gateway pin <{x}>")
                return core.pin(x)
            if is_law(x):
                op = _wrapper_op(x)
                if op is not None:
                    return op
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
            ds.append(self.expr(b.fun.arg, n))
            n += 1
            b = b.arg
        r = self.expr(b, n)
        return data(1, *ds, r) if ds else r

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
                    return _call(_q(op), *[self.expr(x, n) for x in xs + args[1:]])
                return _call(self.expr(h, n), *[self.expr(x, n) for x in args])
            if is_nat(e.fun) and e.fun == 0:
                return _q(self.value(e.arg))
        return _q(self.value(e))


def _top_law(v):
    if is_pin(v) and is_law(v.val):
        return v.val
    return v if is_law(v) else None


def lower(compiled: dict[str, Any]) -> dict[str, Any]:
    """Each top-level value of ``compiled`` (FQ name -> legacy value), as a
    normal v1 value.  Every top-level law is pinned and named by FQ name
    (the first name, in ``compiled`` order, of a law bound to several)."""
    names: dict[int, int] = {}
    pinned: set[int] = set()
    for fq, v in compiled.items():
        lw = _top_law(v)
        if lw is not None and id(lw) not in names:
            names[id(lw)] = _nm(fq)
        if is_law(v):
            pinned.add(id(v))
    lo = Lowerer(names=names, pinned=pinned)
    return {fq: core.norm(lo.value(v)) for fq, v in compiled.items()}


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def _pins_in_order(roots: Iterable[Any]) -> list[Node]:
    """Every pin reachable from ``roots``, each once, dependencies first."""
    seen: set[int] = set()
    order: list[Node] = []
    stack = [(r, False) for r in reversed(list(roots))]
    while stack:
        x, done = stack.pop()
        x = core.deref(x)
        if type(x) is int:
            continue
        if done:
            if id(x) not in seen and x.k == PIN:
                seen.add(id(x))
                order.append(x)
            continue
        if x.k == PIN and id(x) in seen:
            continue
        stack.append((x, True))
        if x.k == PIN:
            kids = [x.x]
        elif x.k == LAW:
            kids = [x.x, x.y, x.z]
        elif x.k == CLO:
            kids = [x.x, *x.y]
        else:
            raise TypeError(f"not a normal value: node kind {x.k}")
        stack.extend((k, False) for k in reversed(kids))
    return order


def seeds(lowered: dict[str, Any]) -> tuple[dict[str, bytes], dict[bytes, bytes]]:
    """``(manifest, silo)``: the pin hash of each top-level value that is a
    pin, and the seed of every pin reachable from them, by hash."""
    manifest: dict[str, bytes] = {}
    silo: dict[bytes, bytes] = {}
    for p in _pins_in_order(lowered.values()):
        silo[_seed.pin_hash(p)] = _seed.seed(p)
    for fq, v in lowered.items():
        v = core.deref(v)
        if type(v) is Node and v.k == PIN:
            manifest[fq] = _seed.pin_hash(v)
    return manifest, silo


_DIGITS = ("zero", "one", "two", "three", "four", "five", "six", "seven",
           "eight", "nine")


def _word(fq: str) -> str:
    """An FQ name as a ``.plan`` word: letters and ``_`` only, lower-case
    first."""
    out = []
    for c in fq:
        if c == ".":
            out.append("_")
        elif "0" <= c <= "9":
            out.append("_" + _DIGITS[ord(c) - 48] + "_")
        elif c == "_" or c.isascii() and c.isalpha():
            out.append(c)
        else:
            out.append("_x%02x_" % ord(c))
    w = "".join(out)
    return w[0].lower() + w[1:] if w and w[0].isalpha() else "v_" + w


def _letters(i: int) -> str:
    s = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(97 + r) + s
    return s


def plan_words(lowered: dict[str, Any]) -> tuple[list[Node], dict[int, str]]:
    """The pins in definition order, and the word for each (by id): a
    top-level pin's word comes from its first FQ name, any other pin's is
    ``p_`` and letters."""
    order = _pins_in_order(lowered.values())
    words: dict[int, str] = {}
    used: set[str] = set()
    for fq, v in lowered.items():
        v = core.deref(v)
        if type(v) is Node and v.k == PIN and id(v) not in words:
            w = _word(fq)
            while w in used:
                w += "_"
            words[id(v)] = w
            used.add(w)
    k = 0
    for p in order:
        if id(p) not in words:
            while "p_" + _letters(k) in used:
                k += 1
            words[id(p)] = "p_" + _letters(k)
            used.add(words[id(p)])
            k += 1
    return order, words


def _show(x, words: dict[int, str], top: bool = False) -> str:
    x = core.deref(x)
    if type(x) is int:
        return str(x)
    if x.k == PIN:
        return "#" + _show(x.x, words) if top else words[id(x)]
    if x.k == LAW:
        return "{" + " ".join(_show(y, words) for y in (x.x, x.y, x.z)) + "}"
    if x.k == CLO:
        args = " ".join(_show(a, words) for a in x.y)
        h = core.deref(x.x)
        if h == 0:
            return "[" + args + "]"
        return _show(h, words) + "[" + args + "]"
    raise TypeError(f"not a normal value: node kind {x.k}")


def plan_text(lowered: dict[str, Any], header: str = "") -> str:
    """The lowered values as a ``.plan`` program: one definition per pin,
    dependencies first, then a ``PINHASH`` check for each top-level pin.
    Top-level values that are not pins are not defined; they are written in
    place where used."""
    order, words = plan_words(lowered)
    out = [f"' {line}" for line in header.splitlines()]
    for p in order:
        # "=#" would read as one rune, so the pin is parenthesised.
        out.append(f"{words[id(p)]}=({_show(p, words, top=True)})")
    for fq, v in lowered.items():
        v = core.deref(v)
        if type(v) is Node and v.k == PIN:
            h = int.from_bytes(_seed.pin_hash(v), "little")
            out.append(f"' {fq}")
            out.append(f"PINHASH[{words[id(v)]}]==>{h}")
    return "\n".join(out) + "\n"
