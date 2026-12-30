"""PLAN v1 output: read codegen's v1 output into ``marduk.v1`` values,
link it, and write it out.

Codegen spells law bodies for PLAN v1 under the v1 target
(``with bootstrap.target.using(bootstrap.target_v1.V1):``), still building
with ``dev.harness.plan``'s ``P``/``L``/``A``/``N``.  :class:`Reader` turns
that into ``marduk.v1`` values by shape alone:
* outside law bodies, an application is a thunk;
* inside a law body, the spine is body syntax:
  - ``[0 x]`` is a quote;
  - ``[0 f ..]`` is a call;
  - ``[1 x]`` is a memo;
  - ``[1 d .. r]`` at the top is a let table;
  - a natural is a variable when it is in scope and quoted otherwise;
  - anything else is a constant and is quoted (a bare pin or law at the top
    of a v1 body would otherwise be a selector).

Policy, for top-level values (:func:`link`):
* every top-level law is pinned (v1 jets fire only on pinned laws);
* a top-level law is named by its FQ name. When one law is bound to several
  names, the first in ``compiled`` order wins;
* every top-level value is normalised. A seed holds a value in normal form, so
  a top-level computation runs at compile time.

Output, in two forms:
* **seeds**, per ``seed.md`` (:func:`build_silo`). A pin's identity is the
  SHA-256 of its seed, so equality of seeds is the fixed point;
* **``.plan`` text** (:func:`plan_text`), the program notation that
  ``planspec``, planchez and ``marduk.v1.notation`` read: one definition
  per distinct pin, dependencies first. It is a view for diffing and
  reading. The seeds are what count.

Ops with no v1 meaning (``bootstrap.v1_ops``): ``Trace`` returns its second
argument (v1 has no I/O); an RPLAN op, or a BPLAN op that ``OPS`` lacks or
has at another arity, raises :class:`Untranslatable` when read.

Only v1 codegen output is read correctly.  Reaver output is refused when it
holds a BPLAN gateway pin (any program that calls an op) or a let table
below the top of a body; other Reaver output is read as if it were v1, and
can give wrong values silently (a one-byte text global, ``(1 97)``, reads
as a memo of 97).

The Reaver->v1 lowering that this module once did is kept as a test oracle,
``tests/bootstrap/v1_oracle.py``.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import Any, Iterable

from dev.harness.plan import is_app, is_law, is_nat, is_pin

from marduk.v1 import core, seed as _seed
from marduk.v1.core import Node, data, PIN, LAW, CLO

from bootstrap.target_v1 import _NoV1, _spine, _is_table
from bootstrap.v1_ops import OPS, Untranslatable, _nm

__all__ = ["Untranslatable", "OPS", "Reader", "read", "link_policy", "link",
           "link_with", "Silo", "root_pin", "build_silo", "plan_text"]


class Reader:
    """Values built by codegen under :data:`bootstrap.target_v1.V1`, as
    ``marduk.v1`` values, read by shape (module docstring).  Apps become
    thunks and are not run; building a pin or a law evaluates its contents.

    ``names`` maps ``id(law)`` to the name nat to give that law instead of
    its own; ``pinned`` holds the ids of bare laws to pin.  ``memo`` maps
    ``id(value)`` to ``(value, v1)`` (the value is kept so its id is not
    reused); pass a dict to share it.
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
                raise Untranslatable(f"gateway pin <{int(x)}>: Reaver output (compile under target_v1.V1)")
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
        raise TypeError(f"Reader: unknown value {v!r}")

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
                raise Untranslatable("a let table below the top of a law body "
                                     "(Reaver output? compile under target_v1.V1)")
        return data(0, self.value(e))


def read(v, names: dict[int, int] | None = None, pinned: set[int] | None = None):
    """``v``, built under :data:`bootstrap.target_v1.V1`, as a
    ``marduk.v1`` value (lazy)."""
    return Reader(names, pinned).value(v)



def _top_law(v):
    if is_pin(v) and is_law(v.val):
        return v.val
    return v if is_law(v) else None


def link_policy(compiled: dict[str, Any], names: dict[int, int],
                pinned: set[int], keep: list) -> None:
    """Add the linking policy for ``compiled``'s top-level values to
    ``names`` and ``pinned`` (as :class:`Reader` takes them): every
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
    """Each top-level value of ``compiled`` (FQ name -> value built under
    :data:`bootstrap.target_v1.V1`), read by :class:`Reader` with
    :func:`link_policy` and normalised: a seed holds a normal value, so a
    top-level computation runs here, at compile time, and one that
    diverges does not return.

    This runs the program: a divergent top-level value never returns (and
    grows memory), and one that recurses too deep raises
    ``marduk.v1.core.PlanTooDeep``.

    Normalisation runs on marduk.v1 with memoisation set to ``by_need``
    for the call and restored after (the flag is process-wide: do not
    link from two threads at once).  It uses whatever jets are registered
    (``marduk.v1.jets``); without them arithmetic runs as written (unary
    for Peano code), which costs time and recursion depth, so a program
    that links with jets can raise ``PlanTooDeep`` without them.  Errors
    name the binding.  Reaver output is refused only in part (module
    docstring)."""
    return link_with(compiled, Reader, by_need=by_need)


def link_with(compiled: dict[str, Any], reader, *, by_need: bool = True) -> dict[str, Any]:
    """:func:`link`, with ``reader(names, pinned)`` making the object whose
    ``value`` turns a compiled value into a ``marduk.v1`` value."""
    names: dict[int, int] = {}
    pinned: set[int] = set()
    keep: list = []
    link_policy(compiled, names, pinned, keep)
    rd = reader(names, pinned)
    out = {}
    was = core.memoize_enabled()
    core.set_memoize(by_need)
    try:
        for fq, v in compiled.items():
            try:
                out[fq] = core.norm(rd.value(v))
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
    (others, such as naturals, constructor values and partial
    applications, are not pins and have no entry; they are in
    ``values``).  ``seeds``: the seed of every pin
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
