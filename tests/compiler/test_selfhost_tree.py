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
_PLANVAL = ["PNat", "PApp", "PLaw", "PPin", "PNamed", "PMutual", "PConstrained", "POpTag", "PPrim",
            "PReject"]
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


# --- Constraint forms the self-host refuses (AUDIT.md D14a) -------------
#
# The self-host has no type checker and picks every constraint's instance
# from the call's first argument, so it cannot compile what the bootstrap
# compiles by type evidence when more than one type variable is
# constrained.  It refuses such a let: the binding is a ``PReject`` (which
# both emitters print as ``!``) instead of a law.

_CLS2 = ('class MyEq a {\n  my_eq : a → a → Nat\n}\n'
         'class MyOrd a {\n  my_lt : a → a → Nat\n}\n')

_REFUSED = {
    "two variables, one class":
        _CLS2 + 'let both : ∀ a b. MyEq a => MyEq b => a → b → Nat\n'
                '  = λ x y → my_eq y y\n',
    "two variables, two classes":
        _CLS2 + 'let w2 : ∀ a b. MyEq a => MyOrd b => a → b → Nat\n'
                '  = λ x y → my_lt y y\n',
    "grouped constraints":
        _CLS2 + 'let gg : ∀ a b. (MyEq a, MyOrd b) => a → b → Nat\n'
                '  = λ x y → my_lt y y\n',
    "multi-argument":
        'class Rel a b {\n  rel : a → b → Nat\n}\n'
        'let ma : ∀ a b. Rel a b => a → b → Nat\n  = λ x y → rel x y\n',
    "grouped, one variable":
        _CLS2 + 'let g1 : ∀ a. (MyEq a, MyOrd a) => a → a → Nat\n'
                '  = λ x y → my_lt x y\n',
}


def _raw_bindings(src: str, dialect: int = 0) -> dict[str, str]:
    """The self-host's bindings for ``src`` as name -> PlanVal constructor."""
    bc = compile_module_bplan()
    toks = A(A(A(A(bc["Compiler.lex"], _bytes(src)), N(0)), N(1)), N(1))
    rt = A(bc["Compiler.collect_record_types"], toks)
    decls = A(A(bc["Compiler.parse_program"], rt), toks)
    decls = A(A(bc["Compiler.resolve_program"], decls), N(NN_COMPILER))
    out = A(A(A(bc["Compiler.compile_program_in"], N(dialect)), decls), N(NN_COMPILER))
    found = {}
    for pair in _gls_list(out):
        _, (name, val) = _spine(pair)
        head, _ = _spine(val)
        found[_name(_n(name))] = _PLANVAL[_n(head)]
    return found


@pytest.mark.parametrize("dialect", list(DIALECTS))
@pytest.mark.parametrize("case", list(_REFUSED))
def test_multi_variable_constraint_refused(dialect, case):
    src = _REFUSED[case]
    let_name = src.split("let ", 1)[1].split(" ", 1)[0]
    assert _raw_bindings(src, dialect)[f"Compiler.{let_name}"] == "PReject"


_REFUSED_INSTANCES = {
    "applied head, two variables":
        _CLS2 + 'type Two a b = | Lft a | Rgt b\n'
                'instance MyEq a, MyEq b => MyEq (Two a b) {\n  my_eq = λ x y → 1\n}\n',
    "applied head, one variable":
        _CLS2 + 'type Box a = | MkBox a\n'
                'instance MyEq a => MyEq (Box a) {\n  my_eq = λ x y → 1\n}\n',
    "bare head":
        _CLS2 + 'type Box a = | MkBox a\n'
                'instance MyEq a => MyEq Box {\n  my_eq = λ x y → 1\n}\n',
}


@pytest.mark.parametrize("dialect", list(DIALECTS))
@pytest.mark.parametrize("case", list(_REFUSED_INSTANCES))
def test_constrained_instance_refused(dialect, case):
    """The self-host binds no instance context, so it refuses any
    constrained instance; it used to read the context as the head
    (``inst_MyEq_a``) and compile the body by guess."""
    got = _raw_bindings(_REFUSED_INSTANCES[case], dialect)
    inst = [k for k in got if ".inst_" in k]
    assert inst and all(got[k] == "PReject" for k in inst), got
    assert "Compiler.inst_MyEq_a" not in got
    head = "Two" if "Two" in case or "two" in case else "Box"
    assert f"Compiler.inst_MyEq_{head}" in got


@pytest.mark.parametrize("dialect", list(DIALECTS))
def test_unconstrained_instance_still_compiles(dialect):
    got = _raw_bindings(_CLS2 + 'instance MyEq Nat {\n  my_eq = λ x y → 1\n}\n'
                        'let after = 5\n', dialect)
    assert got["Compiler.inst_MyEq_Nat_my_eq"] == "PLaw"
    assert got["Compiler.after"] == "PNat"


@pytest.mark.parametrize("dialect", list(DIALECTS))
def test_one_variable_constraints_still_compile(dialect):
    """Two classes on one variable is still the supported form."""
    src = _CLS2 + ('let both : ∀ a. MyEq a => MyOrd a => a → a → Nat\n'
                   '  = λ x y → my_lt x y\n')
    assert _raw_bindings(src, dialect)["Compiler.both"] == "PLaw"


@pytest.mark.parametrize("dialect", list(DIALECTS))
def test_fat_arrow_in_a_contract_is_not_a_constraint(dialect):
    src = 'let ff : Nat → Nat\n  | pre Proven (True => True)\n  = λ x → x\n'
    assert _raw_bindings(src, dialect)["Compiler.ff"] == "PLaw"


@pytest.mark.parametrize("dialect", list(DIALECTS))
def test_concrete_first_argument_constraint_refused(dialect):
    src = ('class Rel a b {\n  rel : a → b → Nat\n}\n'
           'let mc : ∀ a. Rel Nat a => a → Nat\n  = λ x → rel 0 x\n')
    assert _raw_bindings(src, dialect)["Compiler.mc"] == "PReject"


@pytest.mark.parametrize("dialect", list(DIALECTS))
def test_unconstrained_applied_head_instance_refused(dialect):
    src = _CLS2 + 'type Box a = | MkBox a\ninstance MyEq (Box a) {\n  my_eq = λ x y → 1\n}\n'
    got = _raw_bindings(src, dialect)
    assert got.get("Compiler.inst_MyEq_Box") == "PReject", got


def _calls_reject(src, name, dialect):
    """1 if binding `name`'s tree contains a PReject (an unresolved dict)."""
    bc = compile_module_bplan()
    toks = A(A(A(A(bc["Compiler.lex"], _bytes(src)), N(0)), N(1)), N(1))
    rt = A(bc["Compiler.collect_record_types"], toks)
    decls = A(A(bc["Compiler.parse_program"], rt), toks)
    decls = A(A(bc["Compiler.resolve_program"], decls), N(NN_COMPILER))
    out = A(A(A(bc["Compiler.compile_program_in"], N(dialect)), decls), N(NN_COMPILER))
    for pair in _gls_list(out):
        _, (nm, val) = _spine(pair)
        if _name(_n(nm)) == name:
            try:
                decode(val)
                return False
            except ValueError as e:
                return "PReject" in str(e)
    raise KeyError(name)


@pytest.mark.parametrize("dialect", list(DIALECTS))
def test_unresolved_dictionary_is_refused(dialect):
    """A call whose first argument is a global: the self-host cannot read
    its type, and used to pass dictionary 0."""
    src = (_CLS2 + 'instance MyEq Nat {\n  my_eq = λ x y → 1\n}\n'
           'let same : ∀ a. MyEq a => a → a → Nat\n  = λ x y → my_eq x y\n'
           'let nn : Nat = 4\nlet tt = same nn nn\nlet ok = same 4 4\n')
    assert _calls_reject(src, "Compiler.tt", dialect)
    assert not _calls_reject(src, "Compiler.ok", dialect)
