"""Marduk backend — runtime evaluator alternative to ``dev.harness.bplan``.

Converts gallowglass codegen output (``P``/``L``/``A``/``N`` from
``dev.harness.plan``) into Marduk ``Val`` objects and forces them
through Marduk's spec-faithful interpreter. Intended as a drop-in
replacement for ``dev.harness.bplan.bevaluate`` once codegen no longer
emits direct-dispatch ``<1>``/``<2>`` opcode pins (see commit 91ab3a1
on this branch).

Public surface mirrors ``dev.harness.bplan``:

* :func:`bevaluate(val)` — force ``val`` to WHNF, return result. The
  return value is a Marduk ``Val``; for ``Nat`` results, ``.nat``
  gives the int. Pin / Law / App returns are also Marduk Vals.
* :func:`register_jets(compiled_dict)` — install gallowglass's
  built-in compiler-jet table against the FQ names in ``compiled_dict``.
* :func:`register_prelude_jets(compiled_dict)` — install the
  ``Core.Nat`` / ``Core.Text`` / ``Core.List`` prelude jets.

Both jet-registration functions read the same ``_COMPILER_JETS`` and
``_PRELUDE_JETS`` tables ``dev.harness.bplan`` does, so the migration
inherits jet coverage exactly. The legacy backend stays untouched —
nothing here mutates anything in ``dev/harness/{plan,bplan}.py``.

The converter is recursive on the legacy Val tree. For programs of
realistic size (the calculator demo's compiled ``main`` is ~10 KB of
nested App nodes) the recursion fits inside Python's default
1000-frame limit; for the self-host compiler we bump
``sys.setrecursionlimit`` the same way the legacy harness does.

Caching: each legacy Val (identified by ``id``) is converted once.
Two legacy Vals that share Python identity (which gallowglass codegen
does heavily — every law referenced from multiple call sites is the
same Python object) get the same converted Marduk Val, preserving
the jet-relevant ``id(law.box)`` identity inside Marduk's registry.
"""

from __future__ import annotations

import sys
from typing import Any

from dev.harness.plan import is_app, is_law, is_nat, is_pin
# Re-use bplan's jet tables — they're the same set of native
# implementations regardless of which evaluator drives them.
from dev.harness.bplan import _COMPILER_JETS, _PRELUDE_JETS

try:
    from marduk import (
        App as _MApp, Law as _MLaw, Nat as _MNat, Pin as _MPin, Val as _MVal,
        evaluate as _m_evaluate,
        force as _m_force,
        register_jet as _m_register_jet,
        clear_jets as _m_clear_jets,
    )
    from marduk.runtime.jets import register_named_jet as _m_register_named_jet
except ImportError as e:  # pragma: no cover — surface a clear setup hint
    raise ImportError(
        "marduk is not installed. From the gallowglass repo root: "
        "`pip install -e vendor/marduk/packages/marduk`. The Marduk "
        "checkout is gitignored under vendor/; see vendor.lock."
    ) from e


__all__ = [
    "bevaluate",
    "register_jets",
    "register_prelude_jets",
    "convert",
]


# ---------------------------------------------------------------------------
# Converter
# ---------------------------------------------------------------------------

def convert(val: Any, _cache: dict | None = None) -> _MVal:
    """Convert a legacy gallowglass Val into a Marduk ``Val``.

    Idempotent: passing in a Marduk ``Val`` returns it unchanged.
    Memoizes on Python identity within a single conversion to preserve
    structural sharing in that pass.

    **Per-call cache only.** App Vals are memo-updated in place by E()
    during evaluation — a globally cached App would appear pre-forced on
    its second use, corrupting the graph. Law body App Vals are reachable
    via quotes in R(), and E()'s trampoline can alias and then mutate
    them transitively. Per-call semantics keep the graph fresh for each
    bevaluate() call.

    Jet registration does not use Val identity (see register_prelude_jets).
    It uses (name_nat, arity) content keys, which are stable across calls
    without caching."""
    # Already a Marduk Val? Return as-is. Means callers can pass in a
    # value of either flavor and get back something Marduk can evaluate.
    if isinstance(val, _MVal):
        return val

    if _cache is None:
        _cache = {}
    cached = _cache.get(id(val))
    if cached is not None:
        return cached

    if isinstance(val, int):
        # Bare Python int — only legacy nats use this representation;
        # Marduk wraps via ``Nat``.
        out: _MVal = _MNat(val)
    elif is_pin(val):
        out = _MPin(convert(val.val, _cache))
    elif is_law(val):
        out = _MLaw(
            convert(val.name, _cache),
            _MNat(val.arity),
            _convert_body(val.body, _cache),
        )
    elif is_app(val):
        # Use ``.head``/``.tail`` accessors which the alias work on
        # legacy ``A`` makes available alongside the original
        # ``.fun``/``.arg``. This route also handles any future Val
        # shape that exposes the Marduk-aligned names.
        out = _MApp(
            convert(val.head, _cache),
            convert(val.tail, _cache),
        )
    else:
        raise TypeError(
            f"convert: unknown legacy value type {type(val).__name__}: {val!r}"
        )
    _cache[id(val)] = out
    return out


def _is_nat0(v: Any, k: int) -> bool:
    return is_nat(v) and v == k


def _convert_body(body: Any, _cache: dict) -> _MVal:
    """Convert a law body, quoting its raw application constants.

    Reaver's body rules (``Plan.hs`` ``judge``/``kal``): ``(1 v k)`` at
    the top is a let, a natural ``b <= n`` a variable, ``(0 f x)`` a call,
    ``(0 x)`` a quote, and anything else a constant.  The default codegen
    target places a global's value in a body raw (``ReaverTarget.const``),
    so a constant can be an unevaluated application, such as a constructor
    call ``(MkSFP Pos 707)``.

    Reaver never changes a body.  Marduk's ``R`` returns such a constant
    as the body's own node, and ``E`` then updates that node in place to
    its value, ``(0 0 707)`` here, which every later call of the law reads
    as a call.  A program whose constant is forced in one law and read in
    another then computes the wrong value (Lesson 06, cell 96).  Quoting
    the constant, ``(0 x)``, means the same under Reaver's rules and keeps
    the body's reading fixed whatever happens to ``x``."""
    key = ('body', id(body))
    cached = _cache.get(key)
    if cached is not None:
        return cached
    if is_app(body) and is_app(body.fun) and _is_nat0(body.fun.fun, 1):
        # (1 v k): a let, only at the top of the body (and of k).
        out = _MApp(_MApp(_MNat(1), _convert_body_expr(body.fun.arg, _cache)),
                    _convert_body(body.arg, _cache))
    else:
        out = _convert_body_expr(body, _cache)
    _cache[key] = out
    return out


def _convert_body_expr(expr: Any, _cache: dict) -> _MVal:
    """A body expression (``kal``): calls are walked, quotes and non-App
    constants converted as they are, and App constants quoted."""
    if not is_app(expr):
        return convert(expr, _cache)
    # Body readings are cached apart from data conversions (their own key):
    # the same node converts differently as a body expression and as data.
    key = ('expr', id(expr))
    cached = _cache.get(key)
    if cached is not None:
        return cached
    if is_app(expr.fun) and _is_nat0(expr.fun.fun, 0):
        # (0 f x): a call.
        out = _MApp(_MApp(_MNat(0), _convert_body_expr(expr.fun.arg, _cache)),
                    _convert_body_expr(expr.arg, _cache))
    elif _is_nat0(expr.fun, 0):
        # (0 x): already a quote.
        out = convert(expr, _cache)
    else:
        # Any other application is a constant: quote it.
        out = _MApp(_MNat(0), convert(expr, _cache))
    _cache[key] = out
    return out


# ---------------------------------------------------------------------------
# Jet registration
# ---------------------------------------------------------------------------

def _register_table(table: dict, compiled: dict) -> None:
    """Register each ``(fq_name, (arity, fn))`` in ``table`` as a named
    content-addressed jet against the compiled Law for ``fq_name``.

    Uses ``(name_nat, arity, body_hash)`` as the key — the same approach
    as ``register_prelude_jets`` — so jets fire reliably across multiple
    ``bevaluate`` calls regardless of Val identity. Val identity changes
    on every call because Marduk's evaluator mutates ``Val.box`` in place;
    content-based keys are stable.

    Vals not present in ``compiled`` are skipped silently (same as the
    legacy harness). ``fn`` is adapted from the legacy
    ``fn(*ints)`` convention to Marduk's ``fn(*Val)`` calling convention
    via ``_wrap_legacy_jet``.
    """
    for fq_name, (arity, fn) in table.items():
        legacy_val = compiled.get(fq_name)
        if legacy_val is None:
            continue
        marduk_val = convert(legacy_val)
        if marduk_val.type == "pin" and marduk_val.item.type == "law":
            marduk_law = marduk_val.item
        elif marduk_val.type == "law":
            marduk_law = marduk_val
        else:
            continue
        if marduk_law.name.type != "nat" or marduk_law.args.type != "nat":
            continue
        name_nat = marduk_law.name.nat
        actual_arity = marduk_law.args.nat
        body_hash = hash(repr(marduk_law.body))
        _m_register_named_jet(name_nat, actual_arity, _wrap_legacy_jet(fn), body_hash)


def _wrap_legacy_jet(fn):
    """Adapt a legacy-style jet ``fn(*ints)`` to Marduk's
    ``fn(*Val)`` calling convention."""
    def wrapped(*marduk_args):
        unwrapped = []
        for a in marduk_args:
            # Normal form, not WHNF: the legacy jets read fields directly
            # (bytes are ``MkPair len content``), so an unevaluated field
            # would be read as 0.  These jets take finite data only.
            _m_force(a)
            if a.type == "nat":
                unwrapped.append(a.nat)
            elif a.type == "pin" and a.item.type == "nat":
                unwrapped.append(a.item.nat)
            else:
                unwrapped.append(a)
        result = fn(*unwrapped)
        # Legacy jets return either an int (for nat results) or a
        # legacy Val. Convert to Marduk Val on the way out.
        if isinstance(result, int):
            return _MNat(result)
        if isinstance(result, _MVal):
            return result
        # Legacy Val — convert.
        return convert(result)
    return wrapped


def register_jets(compiled: dict) -> None:
    """Install the gallowglass compiler-jet table against
    ``compiled``. Idempotent within a process: re-registering the same
    law overwrites the previous registration. Clears any prior
    registrations to match the legacy ``register_jets`` contract
    (legacy resets the registry on every call)."""
    _m_clear_jets()
    _register_table(_COMPILER_JETS, compiled)


# ---------------------------------------------------------------------------
# Marduk-native prelude jets
#
# Jets are needed for two categories of prelude Laws:
#
# * Arithmetic (``Core.Nat.add``, ``mul``, ``Core.Text.pow2``, ...):
#   these are Peano-recursive Gallowglass laws, NOT thin wrappers around
#   BPLAN primitives. ``add m n`` takes n recursive law evaluations;
#   ``mul m n`` takes n recursive calls to ``add``; ``pow2 40`` calls
#   ``mul 2 (pow2 39)`` = ``mul 2 (2^39)`` which requires 2^39 recursive
#   law evaluations — blowing the 50,000-frame Python stack limit.
#   Jets collapse these to O(1) Python arithmetic.
#
# * Structural (``Core.List.map``, ``foldl``, ``foldr``, ``filter``,
#   ``length``, ``append``, ``concat_list``, plus
#   ``Core.Text.Prim.mk_text`` / ``text_len`` / ``text_nat``): these
#   walk the gallowglass Cons / Text encoding and have no BPLAN
#   primitive equivalent. Without jets, Marduk runs them through the
#   spec-faithful interpreter — correct but slow on long lists.
#
# Encoding recap (identical between backends):
#   List a:  Nil   = Nat(0)
#            Cons  = App(App(Nat(1), head), tail)
#   Text:    App(Nat(byte_length), Nat(content_nat))
# ---------------------------------------------------------------------------


def _force_nat_m(v: _MVal) -> int:
    _m_evaluate(v)
    return v.nat if v.type == "nat" else 0


def _add_jet_m(m: _MVal, n: _MVal) -> _MVal:
    return _MNat(_force_nat_m(m) + _force_nat_m(n))


def _mul_jet_m(m: _MVal, n: _MVal) -> _MVal:
    return _MNat(_force_nat_m(m) * _force_nat_m(n))


def _pred_jet_m(n: _MVal) -> _MVal:
    return _MNat(max(0, _force_nat_m(n) - 1))


def _is_zero_jet_m(n: _MVal) -> _MVal:
    return _MNat(1 if _force_nat_m(n) == 0 else 0)


def _nat_eq_jet_m(m: _MVal, n: _MVal) -> _MVal:
    return _MNat(1 if _force_nat_m(m) == _force_nat_m(n) else 0)


def _nat_lt_jet_m(m: _MVal, n: _MVal) -> _MVal:
    return _MNat(1 if _force_nat_m(m) < _force_nat_m(n) else 0)


def _sat_sub_jet_m(m: _MVal, n: _MVal) -> _MVal:
    return _MNat(max(0, _force_nat_m(m) - _force_nat_m(n)))


def _pow2_jet_m(n: _MVal) -> _MVal:
    return _MNat(1 << _force_nat_m(n))


def _div_nat_jet_m(a: _MVal, b: _MVal) -> _MVal:
    av, bv = _force_nat_m(a), _force_nat_m(b)
    return _MNat(av // bv if bv else 0)


def _mod_nat_jet_m(a: _MVal, b: _MVal) -> _MVal:
    av, bv = _force_nat_m(a), _force_nat_m(b)
    return _MNat(av % bv if bv else 0)

def _is_nil_m(v: _MVal) -> bool:
    return v.type == "nat" and v.nat == 0


def _is_cons_m(v: _MVal) -> bool:
    if v.type != "app":
        return False
    inner = v.head
    if inner.type != "app":
        return False
    tag = inner.head
    return tag.type == "nat" and tag.nat == 1


def _list_to_pylist_m(v: _MVal) -> list[_MVal]:
    """Decode a Marduk-shaped List into a Python list of Vals.

    Mirrors :func:`dev.harness.bplan._list_to_pylist` but uses Marduk's
    ``.head``/``.tail`` accessors. Forces the spine one Cons cell at
    a time so lazy ``Cons head tail`` chains evaluate progressively
    rather than triggering recursive forcing of the entire tail."""
    out: list[_MVal] = []
    _m_evaluate(v)
    while not _is_nil_m(v):
        if not _is_cons_m(v):
            raise ValueError(f"List jet: not a List spine node {v!r}")
        out.append(v.head.tail)        # head field of the Cons
        v = v.tail                      # tail field
        _m_evaluate(v)
    return out


def _pylist_to_list_m(items: list[_MVal]) -> _MVal:
    """Build a Marduk List from a Python list of Vals."""
    result: _MVal = _MNat(0)
    for item in reversed(items):
        result = _MApp(_MApp(_MNat(1), item), result)
    return result


def _apply_m(fn: _MVal, x: _MVal) -> _MVal:
    """Apply ``fn`` to ``x`` and force to WHNF."""
    out = _MApp(fn, x)
    _m_evaluate(out)
    return out


def _list_map_jet_m(fn: _MVal, xs: _MVal) -> _MVal:
    items = _list_to_pylist_m(xs)
    return _pylist_to_list_m([_apply_m(fn, x) for x in items])


def _list_foldl_jet_m(fn: _MVal, init: _MVal, xs: _MVal) -> _MVal:
    acc = init
    for x in _list_to_pylist_m(xs):
        acc = _apply_m(_apply_m(fn, acc), x)
    return acc


def _list_foldr_jet_m(fn: _MVal, init: _MVal, xs: _MVal) -> _MVal:
    items = _list_to_pylist_m(xs)
    acc = init
    for x in reversed(items):
        acc = _apply_m(_apply_m(fn, x), acc)
    return acc


def _list_filter_jet_m(fn: _MVal, xs: _MVal) -> _MVal:
    items = _list_to_pylist_m(xs)
    out: list[_MVal] = []
    for x in items:
        keep = _apply_m(fn, x)
        if keep.type == "nat" and keep.nat != 0:
            out.append(x)
    return _pylist_to_list_m(out)


def _list_length_jet_m(xs: _MVal) -> _MVal:
    return _MNat(len(_list_to_pylist_m(xs)))


def _list_append_jet_m(xs: _MVal, ys: _MVal) -> _MVal:
    return _pylist_to_list_m(
        _list_to_pylist_m(xs) + _list_to_pylist_m(ys)
    )


def _list_concat_jet_m(xss: _MVal) -> _MVal:
    items: list[_MVal] = []
    for sub in _list_to_pylist_m(xss):
        items.extend(_list_to_pylist_m(sub))
    return _pylist_to_list_m(items)


def _mk_text_jet_m(length: _MVal, content: _MVal) -> _MVal:
    _m_evaluate(length); _m_evaluate(content)
    l = length.nat if length.type == "nat" else 0
    c = content.nat if content.type == "nat" else 0
    return _MApp(_MNat(l), _MNat(c))


def _text_len_jet_m(t: _MVal) -> _MVal:
    _m_evaluate(t)
    if t.type == "app":
        head = t.head
        _m_evaluate(head)
        if head.type == "nat":
            return _MNat(head.nat)
    return _MNat(0)


def _text_nat_jet_m(t: _MVal) -> _MVal:
    _m_evaluate(t)
    if t.type == "app":
        tail = t.tail
        _m_evaluate(tail)
        if tail.type == "nat":
            return _MNat(tail.nat)
    return _MNat(0)


_PRELUDE_JETS_MARDUK = {
    # Core.Nat arithmetic — Peano recursive; must be jetted or pow2(40)
    # blows the Python stack (2^39 recursive law evaluations).
    "Core.Nat.add":     (2, _add_jet_m),
    "Core.Nat.mul":     (2, _mul_jet_m),
    "Core.Nat.pred":    (1, _pred_jet_m),
    "Core.Nat.is_zero": (1, _is_zero_jet_m),
    "Core.Nat.nat_eq":  (2, _nat_eq_jet_m),
    "Core.Nat.nat_lt":  (2, _nat_lt_jet_m),
    # Core.Text arithmetic helpers (same Peano issue via text_concat/pow2)
    "Core.Text.sub":     (2, _sat_sub_jet_m),
    "Core.Text.pow2":    (1, _pow2_jet_m),
    "Core.Text.div_nat": (2, _div_nat_jet_m),
    "Core.Text.mod_nat": (2, _mod_nat_jet_m),
    # Lists
    "Core.List.map":         (2, _list_map_jet_m),
    "Core.List.foldl":       (3, _list_foldl_jet_m),
    "Core.List.foldr":       (3, _list_foldr_jet_m),
    "Core.List.filter":      (2, _list_filter_jet_m),
    "Core.List.length":      (1, _list_length_jet_m),
    "Core.List.append":      (2, _list_append_jet_m),
    "Core.List.concat_list": (1, _list_concat_jet_m),
    # Text primitives
    "Core.Text.Prim.mk_text":  (2, _mk_text_jet_m),
    "Core.Text.Prim.text_len": (1, _text_len_jet_m),
    "Core.Text.Prim.text_nat": (1, _text_nat_jet_m),
}


def register_prelude_jets(compiled: dict) -> None:
    """Register Marduk-native prelude jets keyed by Law content.

    Key is ``(name_nat, arity, body_hash)`` derived from the compiled
    Law's declared name, arity, and body structure. All three are stable
    across bevaluate() calls — the same Law always produces the same PLAN
    body structure regardless of which Python Val object the converter
    creates for it.

    The body hash uses ``hash(repr(marduk_law.body))`` computed from a
    fresh Marduk conversion at registration time. At lookup time,
    ``lookup_jet`` computes the same hash from the Law the evaluator
    reaches. Because both use the same Marduk Val repr format, the hashes
    match for the same PLAN body.

    The body hash is necessary: some prelude Laws share name and arity
    (e.g. Core.Text.Prim.text_len and text_nat both compile to name
    "text_field" with arity 1 but different bodies). Name+arity alone
    would be ambiguous; adding body_hash makes the key unique.

    Does NOT clear existing jet registrations; caller is responsible for
    ordering (register_jets clears, register_prelude_jets adds).
    """
    for fq_name, (arity, fn) in _PRELUDE_JETS_MARDUK.items():
        legacy_val = compiled.get(fq_name)
        if legacy_val is None:
            continue
        # Convert to Marduk to get name_nat, arity, and body repr in
        # the same format the evaluator will use at lookup time.
        marduk_val = convert(legacy_val)
        if marduk_val.type == "pin" and marduk_val.item.type == "law":
            marduk_law = marduk_val.item
        elif marduk_val.type == "law":
            marduk_law = marduk_val
        else:
            continue
        if marduk_law.name.type != "nat" or marduk_law.args.type != "nat":
            continue
        name_nat = marduk_law.name.nat
        actual_arity = marduk_law.args.nat
        body_hash = hash(repr(marduk_law.body))
        _m_register_named_jet(name_nat, actual_arity, fn, body_hash)


# ---------------------------------------------------------------------------
# Driver
# ---------------------------------------------------------------------------

def bevaluate(val: Any) -> _MVal:
    """Force ``val`` to WHNF via Marduk's evaluator. Accepts either a
    legacy Val (auto-converted) or a Marduk ``Val`` (passed through).

    The PLAN recursion limit gets bumped (matching the legacy
    harness's behavior) — production gallowglass programs reach
    PLAN-level depths that overflow Python's default 1000-frame
    ceiling without it.
    """
    if not isinstance(val, _MVal):
        val = convert(val)
    old = sys.getrecursionlimit()
    if old < 50_000:
        sys.setrecursionlimit(50_000)
    try:
        return _m_evaluate(val)
    finally:
        if sys.getrecursionlimit() != old:
            sys.setrecursionlimit(old)
