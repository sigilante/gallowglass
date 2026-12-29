"""The self-host tree gate: the self-hosting compiler's codegen trees equal
the Python bootstrap's, binding for binding, before linking.

``Compiler.gls`` is compiled by the Python bootstrap and run under the
test harness (whichever ``GALLOWGLASS_BACKEND`` is in force).  For each
fixture, its ``compile_program`` result (a ``List (Pair Nat PlanVal)``) is
decoded into harness values and compared with Python's ``compile_program``
of the same source in the same dialect: ``compile_program_in 0`` against
the Reaver target, ``compile_program_in 1`` against ``V1Target``.
``PNamed`` tags are dropped (they only tell the emitter to print a
symbol), and a v1 op marker, ``POp gateway (name, arity)``, is read as
``V1Target.prim`` gives it (the ``marduk.v1`` value in
``bootstrap.v1_ops.OPS``, or the placeholder for an op with no v1 value).

The fixtures are the Phase G3 sources (``tests/reaver/test_selfhost.py``,
``TestPhaseG3ByteIdentity``), collected by running that class's test
methods with the assertion replaced, so both gates use the same sources;
and the v1 spelling cases of ``tests/bootstrap/test_target_v1.py``
(globals placed in bodies, top-level matches, effect handlers with resume
in each position), none of which Phase G covers.
Phase G compares Plan Assembler text on Reaver; this gate needs no Reaver
and compares trees, so it can check dialects Plan Assembler cannot print.
"""

from __future__ import annotations

import sys

import pytest

from bootstrap import target as _target
from bootstrap.codegen import compile_program
from bootstrap.lexer import lex
from bootstrap.parser import parse
from bootstrap.scope import resolve
from dev.harness.eval import bevaluate
from dev.harness.plan import A, L, N, P, is_app, is_nat, nat as _nat
from bootstrap.target_v1 import V1
from tests.compiler.test_selfhost import compile_module_bplan

NN_COMPILER = 8243113893085146947     # "Compiler", the self-host's module name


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
    return srcs


from tests.bootstrap.test_target_v1 import _EFF, _HANDLERS  # noqa: E402

_TUPLE = 'let tup = (3, 4, 5)\nlet fget = λ x → tup\nlet main = fget 0'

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
    _TUPLE,
    'let main = match 0 { | 0 → 10 | _ → 20 }',
    'let main = match 3 { | 0 → 10 | _ → 20 }',
] + [_EFF + h for h in _HANDLERS.values()]

# Known divergence (predates PLAN v1): the self-host has no tuple literals;
# it reads ``(3, 4, 5)`` as ``(3 4)``.
_NO_TUPLES = pytest.mark.xfail(strict=True, reason="self-host has no tuple literals")


def _params(srcs):
    return [pytest.param(s, id=s[:40], marks=[_NO_TUPLES] if s == _TUPLE else [])
            for s in srcs]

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


def decode(pv):
    """A GLS ``PlanVal`` as a harness value."""
    head, xs = _spine(pv)
    tag = _n(head)
    if tag == 0:                                   # PNat n
        return N(_n(xs[0]))
    if tag == 1:                                   # PApp f x
        return A(decode(xs[0]), decode(xs[1]))
    if tag == 2:                                   # PLaw name (MkPair arity body)
        _, pr = _spine(xs[1])
        return L(_n(pr[0]), _n(xs[0]), decode(pr[1]))
    if tag == 3:                                   # PPin v
        return P(decode(xs[0]))
    if tag == 4:                                   # PNamed fq v
        return decode(xs[1])
    if tag == 8:                                   # POp gateway (MkPair name arity)
        _, pr = _spine(xs[1])
        name = _n(pr[0]).to_bytes(32, "little").rstrip(b"\0").decode()
        return V1.prim(name, _n(pr[1]), rplan=_n(xs[0]) == 82)
    raise ValueError(f"PlanVal tag {tag} has no tree form")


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


def gls_trees(src: str, dialect: int = 0) -> dict[int, object]:
    bc = compile_module_bplan()
    toks = A(A(A(A(bc["Compiler.lex"], _bytes(src)), N(0)), N(1)), N(1))
    rt = A(bc["Compiler.collect_record_types"], toks)
    decls = A(A(bc["Compiler.parse_program"], rt), toks)
    decls = A(A(bc["Compiler.resolve_program"], decls), N(NN_COMPILER))
    out = A(A(A(bc["Compiler.compile_program_in"], N(dialect)), decls), N(NN_COMPILER))
    trees = {}
    for pair in _gls_list(out):
        _, (name, val) = _spine(pair)
        trees[_n(name)] = decode(val)
    return trees


def python_trees(src: str, target) -> dict[int, object]:
    prog = parse(lex(src, "<fixture>"), "<fixture>")
    resolved, _ = resolve(prog, "Compiler", {}, "<fixture>")
    with _target.using(target):
        compiled = compile_program(resolved, "Compiler")
    return {int.from_bytes(k.encode(), "little"): v for k, v in compiled.items()}


@pytest.fixture(scope="module", autouse=True)
def _deep():
    old = sys.getrecursionlimit()
    sys.setrecursionlimit(max(old, 200000))
    yield
    sys.setrecursionlimit(old)


@pytest.mark.parametrize("src", _params(FIXTURES))
def test_reaver_trees(src):
    gls = gls_trees(src)
    py = python_trees(src, _target.REAVER)
    assert set(gls) == set(py)
    differing = [k.to_bytes(32, "little").rstrip(b"\0").decode() for k in py if gls[k] != py[k]]
    assert not differing


@pytest.mark.parametrize("src", _params(FIXTURES))
def test_v1_trees(src):
    gls = gls_trees(src, 1)
    py = python_trees(src, V1)
    assert set(gls) == set(py)
    differing = [k.to_bytes(32, "little").rstrip(b"\0").decode() for k in py if gls[k] != py[k]]
    assert not differing


def test_gate_detects_a_difference():
    """Negative control: a fixture's trees against another's."""
    assert gls_trees("let kk = λ x y → x") != python_trees("let kk = λ x y → y", _target.REAVER)
