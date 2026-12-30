"""The self-host tree gate: the self-hosting compiler's codegen trees equal
the Python bootstrap's, binding for binding and in order, before linking.

``Compiler.gls`` is compiled by the Python bootstrap and run under the
test harness (whichever ``GALLOWGLASS_BACKEND`` is in force).  For each
fixture, its ``compile_program_in d`` result (a ``List (Pair Nat
PlanVal)``) is decoded into harness values and compared with Python's
``compile_program`` of the same source under the matching target: dialect
0 against ``bootstrap.target.REAVER``, dialect 1 against
``bootstrap.target_v1.V1``.  ``PNamed`` tags are dropped (they only tell
the emitter to print a symbol), and a v1 primitive marker, ``PPrim space
(name, arity)``, is read as ``V1Target.prim`` gives it (the ``marduk.v1``
value in ``bootstrap.v1_ops.OPS``, or the placeholder for an op with no v1
value).

The fixtures are the Phase G3 sources (``tests/reaver/test_selfhost.py``,
``TestPhaseG3ByteIdentity``), collected by running that class's test
methods with the assertion replaced, so both gates use the same sources;
the v1 spelling cases of ``tests/bootstrap/test_target_v1.py`` (globals
placed in bodies, top-level matches, effect handlers with resume in each
position); and a few more for code no other fixture reaches (two-op and
partial handlers, ``pure``/``run``, BPLAN and RPLAN externals).  Phase G
compares Plan Assembler text on Reaver; this gate needs no Reaver and
compares trees, so it can check dialect 1, which Plan Assembler cannot
print.  A green gate means the trees agree on these fixtures, not that
the two compilers agree in general: the strict xfails below are known
divergences, and there are more outside the fixtures (AUDIT.md D11).
"""

from __future__ import annotations

import sys

import pytest

from bootstrap import target as _target
from bootstrap.codegen import compile_program
from bootstrap.lexer import lex
from bootstrap.parser import parse
from bootstrap.scope import resolve
from bootstrap.target_v1 import V1
from dev.harness.eval import bevaluate
from dev.harness.plan import A, L, N, P, is_app, is_nat, nat as _nat
from tests.bootstrap.test_target_v1 import _EFF, _HANDLERS
from tests.compiler.test_selfhost import compile_module_bplan

NN_COMPILER = 8243113893085146947     # "Compiler", the self-host's module name

DIALECTS = {0: _target.REAVER, 1: V1}


def _g3_sources() -> list[str]:
    from tests.reaver import test_selfhost as g
    cls = g.TestPhaseG3ByteIdentity
    srcs: list[str] = []

    class _Collect(cls):
        def _assert_byte_identical(self, src):
            srcs.append(src)

    for name in sorted(dir(cls)):
        if name.startswith("test_"):
            getattr(_Collect(name), name)()
    # Every G3 test is one _assert_byte_identical call; if that changes,
    # collection here must change with it.
    assert len(srcs) == len([n for n in dir(cls) if n.startswith("test_")]) >= 37
    return srcs


_EFF2 = 'eff Yield {\n  yield_val : Nat → Nat\n  ping : Nat → Nat\n}\n'

# Known divergences, all predating PLAN v1 (the same in both dialects).
_KNOWN = {
    # The self-host has no tuple literals; it reads (3, 4, 5) as (3 4).
    'let tup = (3, 4, 5)\nlet fget = λ x → tup\nlet main = fget 0':
        "self-host has no tuple literals",
    # A handler arm using a parameter of the enclosing lambda: Python
    # captures it; the self-host compiles it as 0 (issue #122, AUDIT.md D11).
    _EFF2 + 'let comp = xx ← yield_val 10 in yield_val xx\n'
    'let ff = λ b → handle comp {\n  | return rr → rr\n  | yield_val vv kk → kk b\n}\n'
    'let main = ff 1':
        "self-host handler arms lose captured parameters",
    # Typeclass method law names and dictionary pinning differ.  With
    # parameter arguments the self-host passes slot 0 as the dictionary,
    # a silent miscompile (issue #123).
    'class MyEq a {\n  my_eq : a → a → Nat\n}\n'
    'instance MyEq Nat {\n  my_eq = λ a b → 1\n}\n'
    'let same : ∀ a. MyEq a => a → a → Nat\n  = λ x y → my_eq x y\n'
    'let apply_it = λ n → same 1 2':
        "self-host instance methods differ from Python's (#123)",
}

FIXTURES = _g3_sources() + [
    'let main = 42',
    'let add2 = λ a b → a\nlet main = add2 1 2',
    'type T = | Aa | Bb Nat | Cc Nat Nat\n'
    'let pick = λ t → match t { | Aa → 0 | Bb n → n | Cc a b → b }\n'
    'let main = pick (Cc 1 2)',
    'let chain = λ n → let m = n in let k = m in k\nlet main = chain 5',
    'let txt = "ab"\nlet fget = λ x → txt\nlet main = fget 0',
    'let txt = "a"\nlet fget = λ x → txt\nlet main = fget 0',
    'type P = | MkP Nat Nat\nlet tup = MkP 1 2\nlet fget = λ x → tup\nlet main = fget 0',
    'let main = match 0 { | 0 → 10 | _ → 20 }',
    'let main = match 3 { | 0 → 10 | _ → 20 }',
    _EFF2 + 'let comp = xx ← yield_val 10 in ping xx\n'
    'let result = handle comp {\n  | return rr → rr\n  | yield_val vv kk → kk 1\n  | ping pp kk → kk 2\n}',
    _EFF2 + 'let comp = xx ← yield_val 10 in ping xx\n'
    'let inner = handle comp {\n  | return rr → rr\n  | yield_val vv kk → kk 1\n}\n'
    'let result = handle inner {\n  | return rr → rr\n  | ping pp kk → kk 2\n}',
    'let cc = pure 5\nlet main = run cc',
    'external mod Core.PLAN { inc : Nat → Nat }\nlet go = λ n → Core.PLAN.inc n\nlet main = go 1',
    # a match whose only arm binds the scrutinee (cg_compile_fallback_match)
    'external mod Core.PLAN { inc : Nat → Nat }\n'
    'let go = λ n → match (Core.PLAN.inc n) { | y → y }\nlet main = go 1',
    'external mod Reaver.RPLAN { output : Nat → Nat }\nlet go = λ n → Reaver.RPLAN.output n',
] + [_EFF + h for h in _HANDLERS.values()] + list(_KNOWN)


def _params():
    return [pytest.param(d, s, id=f"{DIALECTS[d].name}-{s[:40]}",
                         marks=[pytest.mark.xfail(strict=True, reason=_KNOWN[s])] if s in _KNOWN else [])
            for d in DIALECTS for s in FIXTURES]


def _spine(v):
    v = bevaluate(v)
    items = []
    while is_app(v):
        items.append(v.tail)
        v = v.head
    return v, items[::-1]


def _n(v) -> int:
    v = bevaluate(v)
    assert is_nat(v), v
    return int(_nat(v))


# PlanVal constructor tags, in the order of `type PlanVal` in Compiler.gls.
_PLANVAL = ["PNat", "PApp", "PLaw", "PPin", "PNamed", "PMutual", "PConstrained", "POpTag", "PPrim"]
_TAG = {name: i for i, name in enumerate(_PLANVAL)}
_SPACES = {66: False, 82: True}       # op space -> rplan


def decode(pv):
    """A GLS ``PlanVal`` as a harness value."""
    head, xs = _spine(pv)
    tag = _n(head)
    if tag == _TAG["PNat"]:
        return N(_n(xs[0]))
    if tag == _TAG["PApp"]:
        return A(decode(xs[0]), decode(xs[1]))
    if tag == _TAG["PLaw"]:                        # name (MkPair arity body)
        _, pr = _spine(xs[1])
        return L(_n(pr[0]), _n(xs[0]), decode(pr[1]))
    if tag == _TAG["PPin"]:
        return P(decode(xs[0]))
    if tag == _TAG["PNamed"]:                      # fq v
        return decode(xs[1])
    if tag == _TAG["PPrim"]:                       # space (MkPair name arity)
        space = _n(xs[0])
        assert space in _SPACES, f"PPrim op space {space}"
        _, pr = _spine(xs[1])
        name = _n(pr[0]).to_bytes(32, "little").rstrip(b"\0").decode()
        return V1.prim(name, _n(pr[1]), rplan=_SPACES[space])
    raise ValueError(f"PlanVal {_PLANVAL[tag] if tag < len(_PLANVAL) else tag} has no tree form")


def _gls_list(v):
    out = []
    v = bevaluate(v)
    while not (is_nat(v) and v == 0):
        _, xs = _spine(v)
        out.append(xs[0])
        v = bevaluate(xs[1])
    return out


def _bytes(s: str):
    b = s.encode()
    return A(A(N(0), N(len(b))), N(int.from_bytes(b, "little")))


def gls_trees(src: str, dialect: int = 0) -> list[tuple[int, object]]:
    """The self-host's (name, tree) bindings for ``src``, in order."""
    bc = compile_module_bplan()
    toks = A(A(A(A(bc["Compiler.lex"], _bytes(src)), N(0)), N(1)), N(1))
    rt = A(bc["Compiler.collect_record_types"], toks)
    decls = A(A(bc["Compiler.parse_program"], rt), toks)
    decls = A(A(bc["Compiler.resolve_program"], decls), N(NN_COMPILER))
    out = A(A(A(bc["Compiler.compile_program_in"], N(dialect)), decls), N(NN_COMPILER))
    trees = []
    for pair in _gls_list(out):
        _, (name, val) = _spine(pair)
        trees.append((_n(name), decode(val)))
    return trees


def python_trees(src: str, target) -> list[tuple[int, object]]:
    """Python's (name, tree) bindings for ``src`` under ``target``, in order."""
    prog = parse(lex(src, "<fixture>"), "<fixture>")
    resolved, _ = resolve(prog, "Compiler", {}, "<fixture>")
    with _target.using(target):
        compiled = compile_program(resolved, "Compiler")
    return [(int.from_bytes(k.encode(), "little"), v) for k, v in compiled.items()]


def _name(k: int) -> str:
    return k.to_bytes(64, "little").rstrip(b"\0").decode()


@pytest.fixture(scope="module", autouse=True)
def _deep():
    old = sys.getrecursionlimit()
    sys.setrecursionlimit(max(old, 200000))
    yield
    sys.setrecursionlimit(old)


@pytest.mark.parametrize("dialect,src", _params())
def test_trees(dialect, src):
    gls = gls_trees(src, dialect)
    py = python_trees(src, DIALECTS[dialect])
    assert [_name(k) for k, _ in gls] == [_name(k) for k, _ in py]
    assert [_name(k) for (k, g), (_, p) in zip(gls, py) if g != p] == []


@pytest.mark.parametrize("dialect", list(DIALECTS))
def test_gate_detects_a_difference(dialect):
    """Negative control: one fixture's trees against another's, through a
    nat dispatch (an Elim, so in dialect 1 a decoded PPrim)."""
    gls = gls_trees("let mm = λ n → match n { | 0 → 1 | _ → 2 }", dialect)
    assert gls
    assert gls != python_trees("let mm = λ n → match n { | 0 → 1 | _ → 3 }", DIALECTS[dialect])
    assert gls == python_trees("let mm = λ n → match n { | 0 → 1 | _ → 2 }", DIALECTS[dialect])
