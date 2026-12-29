"""The self-host tree gate: the self-hosting compiler's codegen trees equal
the Python bootstrap's, binding for binding, before linking.

``Compiler.gls`` is compiled by the Python bootstrap and run under the
test harness (whichever ``GALLOWGLASS_BACKEND`` is in force).  For each
fixture, its ``compile_program`` result (a ``List (Pair Nat PlanVal)``) is
decoded into harness values and compared with Python's ``compile_program``
of the same source under the same dialect.  ``PNamed`` tags are dropped
(they only tell the emitter to print a symbol).

The fixtures are the Phase G3 sources (``tests/reaver/test_selfhost.py``,
``TestPhaseG3ByteIdentity``), collected by running that class's test
methods with the assertion replaced, so both gates use the same sources.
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


FIXTURES = _g3_sources()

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


def gls_trees(src: str) -> dict[int, object]:
    bc = compile_module_bplan()
    toks = A(A(A(A(bc["Compiler.lex"], _bytes(src)), N(0)), N(1)), N(1))
    rt = A(bc["Compiler.collect_record_types"], toks)
    decls = A(A(bc["Compiler.parse_program"], rt), toks)
    decls = A(A(bc["Compiler.resolve_program"], decls), N(NN_COMPILER))
    out = A(A(bc["Compiler.compile_program"], decls), N(NN_COMPILER))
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


@pytest.mark.parametrize("src", FIXTURES, ids=[s[:40] for s in FIXTURES])
def test_reaver_trees(src):
    gls = gls_trees(src)
    py = python_trees(src, _target.REAVER)
    assert set(gls) == set(py)
    differing = [k.to_bytes(32, "little").rstrip(b"\0").decode() for k in py if gls[k] != py[k]]
    assert not differing


def test_gate_detects_a_difference():
    """Negative control: a fixture's trees against another's."""
    assert gls_trees("let kk = λ x y → x") != python_trees("let kk = λ x y → y", _target.REAVER)
