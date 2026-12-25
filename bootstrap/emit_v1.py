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
  ``marduk.v1.notation`` read: one definition per distinct pin, dependencies
  first. It is a view for diffing and reading. The seeds are what count.

Policy, for top-level values (``link``):
* every top-level law is pinned (v1 jets fire only on pinned laws);
* a top-level law is named by its FQ name. When one law is bound to several
  names, the first in ``compiled`` order wins;
* every top-level value is normalised. A seed holds a value in normal form, so
  a top-level computation runs at compile time.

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

import sys
from dataclasses import dataclass
from typing import Any, Iterable

from dev.harness.plan import is_app, is_law, is_nat, is_pin, nat_str

from marduk.v1 import core, intrinsics, seed as _seed
from marduk.v1.core import Node, data, primop, LAW, PIN, CLO

__all__ = ["Untranslatable", "Lowerer", "link_policy", "link", "Silo",
           "root_pin", "build_silo", "plan_text"]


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


def _top_law(v):
    if is_pin(v) and is_law(v.val):
        return v.val
    return v if is_law(v) else None


def link_policy(compiled: dict[str, Any], names: dict[int, int],
                pinned: set[int], keep: list) -> None:
    """Add the linking policy for ``compiled``'s top-level values to
    ``names`` and ``pinned`` (as :class:`Lowerer` takes them): every
    top-level law is pinned and named by FQ name, the first name in
    ``compiled`` order of a law bound to several.  Laws already named or
    pinned are left alone.  The objects are appended to ``keep``, so their
    ids stay valid."""
    for fq, v in compiled.items():
        lw = _top_law(v)
        if lw is not None and id(lw) not in names:
            names[id(lw)] = _nm(fq)
            keep.append(lw)
        if is_law(v) and id(v) not in pinned:
            pinned.add(id(v))
            keep.append(v)


def link(compiled: dict[str, Any], *, by_need: bool = True) -> dict[str, Any]:
    """Each top-level value of ``compiled`` (FQ name -> Reaver-form value),
    lowered by :func:`link_policy` and normalised: a seed holds a normal
    value, so a top-level computation runs here, at compile time, and one
    that diverges does not return.

    Normalisation runs on marduk.v1 with memoisation set to ``by_need``
    for the call and restored after.  It uses whatever jets are registered
    (``marduk.v1.jets``); without them arithmetic runs as written (unary
    for Peano code), which changes time, not results.  Errors name the
    binding."""
    return link_with(compiled, lambda names, pinned: Lowerer(names=names, pinned=pinned),
                     by_need=by_need)


def link_with(compiled: dict[str, Any], reader, *, by_need: bool = True) -> dict[str, Any]:
    """:func:`link`, with ``reader(names, pinned)`` making the object whose
    ``value`` turns a compiled value into a ``marduk.v1`` value."""
    names: dict[int, int] = {}
    pinned: set[int] = set()
    keep: list = []
    link_policy(compiled, names, pinned, keep)
    lo = reader(names, pinned)
    out = {}
    was = core.memoize_enabled()
    core.set_memoize(by_need)
    try:
        for fq, v in compiled.items():
            try:
                out[fq] = core.norm(lo.value(v))
            except Untranslatable as e:
                raise Untranslatable(f"{fq}: {e}") from e
            except (core.PlanCrash, core.PlanDiverge, core.PlanTooDeep) as e:
                raise type(e)(f"{fq}: normalising at compile time: {e}") from e
    finally:
        core.set_memoize(was)
    return out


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


@dataclass
class Silo:
    """``manifest``: the pin hash of each top-level value that is a pin
    (others, naturals such as nullary constructors, are not pins and have
    no hash; they are in ``values``).  ``seeds``: the seed of every pin
    reachable from them, by hash (``seed.md``: a pin's identity is the
    SHA-256 of its seed)."""
    manifest: dict[str, bytes]
    seeds: dict[bytes, bytes]
    values: dict[str, Any]
    #: The hash of :func:`root_pin`: one identity for the whole program,
    #: non-pin values included.
    root: bytes


def root_pin(linked: dict[str, Any]) -> Node:
    """A pin of every top-level binding, ``#[[name value] ..]`` in FQ-name
    order, so that its hash changes when any value does, pin or not."""
    pairs = [data(0, _nm(fq), linked[fq]) for fq in sorted(linked)]
    return core.pin(data(0, *pairs))


def build_silo(linked: dict[str, Any]) -> Silo:
    root = root_pin(linked)
    seeds: dict[bytes, bytes] = {}
    for p in _pins_in_order([root]):
        seeds[_seed.pin_hash(p)] = _seed.seed(p)
    manifest: dict[str, bytes] = {}
    for fq, v in linked.items():
        v = core.deref(v)
        if type(v) is Node and v.k == PIN:
            manifest[fq] = _seed.pin_hash(v)
    return Silo(manifest, seeds, dict(linked), _seed.pin_hash(root))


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
            out.append("_x" + _hexword(c.encode().hex()) + "_")
    w = "".join(out)
    return w[0].lower() + w[1:] if w and w[0].isalpha() else "v_" + w


def _hexword(h: str) -> str:
    """Hex digits as letters a-p (``.plan`` words have no digits)."""
    return "".join(chr(97 + int(c, 16)) for c in h)


def _plan_words(linked: dict[str, Any]) -> tuple[list[Node], dict[int, str]]:
    """The pins to define, one per distinct hash, dependencies first, and
    the word for every pin (by id; pins with one hash share a word).  A
    top-level pin's word comes from its first FQ name; any other's is
    ``p_`` and the start of its hash."""
    hashes = {}
    words_by_hash: dict[bytes, str] = {}
    used: set[str] = set()

    def h_of(p):
        if id(p) not in hashes:
            hashes[id(p)] = _seed.pin_hash(p)
        return hashes[id(p)]

    for fq, v in linked.items():
        v = core.deref(v)
        if type(v) is Node and v.k == PIN and h_of(v) not in words_by_hash:
            w = _word(fq)
            while w in used:
                w += "_"
            words_by_hash[h_of(v)] = w
            used.add(w)
    order: list[Node] = []
    defined: set[bytes] = set()
    for p in _pins_in_order(linked.values()):
        h = h_of(p)
        if h not in words_by_hash:
            hx = h.hex()
            k = 8
            while "p_" + _hexword(hx[:k]) in used:
                k += 2
            words_by_hash[h] = "p_" + _hexword(hx[:k])
            used.add(words_by_hash[h])
        if h not in defined:
            defined.add(h)
            order.append(p)
    words = {i: words_by_hash[h] for i, h in hashes.items()}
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


def plan_text(linked: dict[str, Any], header: str = "") -> str:
    """The linked values as a ``.plan`` program: one definition per
    distinct pin (by hash), dependencies first, then one per top-level
    value that is not a pin, then a ``PINHASH`` check for each top-level
    pin and for :func:`root_pin`."""
    old_limit = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(0)       # large naturals print in full
    try:
        order, words = _plan_words(linked)
        out = [f"' {line}" for line in header.splitlines()]
        for p in order:
            # "=#" would read as one rune, so the pin is parenthesised.
            out.append(f"{words[id(p)]}=({_show(p, words, top=True)})")
        used = set(words.values())
        for fq, v in linked.items():
            v = core.deref(v)
            if not (type(v) is Node and v.k == PIN):
                w = _word(fq)
                while w in used:
                    w += "_"
                used.add(w)
                out.append(f"{w}=({_show(v, words)})")
        for fq, v in linked.items():
            v = core.deref(v)
            if type(v) is Node and v.k == PIN:
                h = int.from_bytes(_seed.pin_hash(v), "little")
                out.append(f"' {fq}")
                out.append(f"PINHASH[{words[id(v)]}]==>{h}")
        root = root_pin(linked)
        rw = {**words}
        body = " ".join(f"[{_nm(fq)} {_show(linked[fq], rw)}]" for fq in sorted(linked))
        h = int.from_bytes(_seed.pin_hash(root), "little")
        out.append("' the whole program (bootstrap.emit_v1.root_pin)")
        out.append(f"PINHASH[#[{body}]]==>{h}")
        return "\n".join(out) + "\n"
    finally:
        sys.set_int_max_str_digits(old_limit)
