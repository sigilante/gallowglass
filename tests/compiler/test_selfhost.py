#!/usr/bin/env python3
"""
M8.8 Self-hosting validation tests (compiler/src/Compiler.gls).

Goal
----
Verify that the GLS compiler written in Gallowglass (Compiler.gls) can
process its own source and produce valid Plan Assembler output equivalent
to the Python bootstrap compiler.

Two paths:

  Path B  (harness-level, always runs):
    Python bootstrap → compile Compiler.gls → compiled dict of PLAN values
    plan2pv bridge  → convert each PLAN value to GLS PlanVal ADT
    GLS emit_program (run as GLS code) → Plan Assembler bytes
    Assertions: output starts with "@boot\n(#bind ", has one bind per
               definition, and equals bootstrap/emit_pla.py's emit_top for
               each binding with dedup off (_python_reference).

  Path A  (planvm-gated):
    Python bootstrap → emit Compiler.main seed
    planvm Compiler.main.seed < Compiler.gls → Plan Assembler bytes
    Assertion: bytes match Path B output exactly (byte-identical)

    NOTE: Path A requires planvm AND a cog-compatible entry point.
    The current Compiler.main is a Bytes → Bytes function, not a cog.
    Full Path A validation is deferred until cog infrastructure is added.
    Path A planvm tests here only verify seed loading.

Evaluation gap
--------------
Running GLS `main` via BPLAN (bevaluate) on the full Compiler.gls source
causes RecursionError even at limit 200,000 — the full lex→parse→resolve→
compile→emit pipeline exceeds Python's stack depth.  Path B bypasses this
by reusing the Python bootstrap's compiled output and only calling GLS
`emit_program`, run as GLS code (the jetted helpers are bytes and
arithmetic primitives, not the emitter).

Path B is the definitive harness-level M8.8 gate.  Path A (planvm functional)
is the definitive end-to-end gate and will be activated once cog wrapping
is in place.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..'))

from dev.harness.plan import A, P, L, N, is_nat, is_app, is_pin, is_law, evaluate

# The legacy evaluator recurses on every App and cannot run the GLS emitter
# on a whole binding (RecursionError even on a one-binding program); the
# small emit_pval / emit_body_val cases still run there.  These tests used
# to pass on legacy only because stale emit jets short-circuited the emitter.
from dev.harness import eval as _harness_eval
_SKIP_LEGACY = unittest.skipIf(
    _harness_eval._BACKEND_NAME == "legacy",
    "legacy evaluator cannot run the GLS emitter (RecursionError)")
from dev.harness.eval import bevaluate

MODULE = 'Compiler'
SRC_PATH = os.path.join(os.path.dirname(__file__), '..', '..',
                        'compiler', 'src', 'Compiler.gls')

# Module-level cache — Compiler.gls is large; compile once per process.
_COMPILED = None
_COMPILED_BPLAN = None


def compile_module():
    global _COMPILED
    if _COMPILED is not None:
        return _COMPILED
    from bootstrap.lexer import lex
    from bootstrap.parser import parse
    from bootstrap.scope import resolve
    from bootstrap.codegen import compile_program
    with open(SRC_PATH) as f:
        src = f.read()
    prog = parse(lex(src, SRC_PATH), SRC_PATH)
    resolved, _ = resolve(prog, MODULE, {}, SRC_PATH)
    _COMPILED = compile_program(resolved, MODULE)
    return _COMPILED


def compile_module_bplan():
    global _COMPILED_BPLAN
    if _COMPILED_BPLAN is not None:
        return _COMPILED_BPLAN
    from dev.harness.eval import register_jets
    compiled = compile_module()
    register_jets(compiled)
    _COMPILED_BPLAN = compiled
    return _COMPILED_BPLAN


def make_seed(name):
    from bootstrap.lexer import lex
    from bootstrap.parser import parse
    from bootstrap.scope import resolve
    from bootstrap.codegen import compile_program
    from bootstrap.emit_seed import emit
    with open(SRC_PATH) as f:
        src = f.read()
    prog = parse(lex(src, SRC_PATH), SRC_PATH)
    resolved, _ = resolve(prog, MODULE, {}, SRC_PATH)
    compiled = compile_program(resolved, MODULE)
    return emit(compiled, f'{MODULE}.{name}')


def eval_bplan(val, *args):
    """Evaluate with BPLAN jets; bump recursion limit to 100K."""
    old = sys.getrecursionlimit()
    sys.setrecursionlimit(max(old, 100000))
    try:
        result = val
        for arg in args:
            result = A(result, arg)
        return bevaluate(result)
    finally:
        sys.setrecursionlimit(old)


# ---------------------------------------------------------------------------
# plan2pv: Python PLAN value → GLS PlanVal ADT value
# ---------------------------------------------------------------------------

def plan2pv(val, bc, cache=None):
    """
    Convert a Python PLAN value to a GLS PlanVal ADT value.

    PlanVal constructors in Compiler.gls:
      PNat  : Nat → PlanVal           = A(bc['Compiler.PNat'], nat)
      PApp  : PlanVal → PlanVal → PlanVal = A(A(bc['Compiler.PApp'], f), x)
      PPin  : PlanVal → PlanVal       = A(bc['Compiler.PPin'], v)
      PLaw  : Nat → (Pair Nat PlanVal) → PlanVal
                                      = A(A(bc['Compiler.PLaw'], name_nat),
                                          MkPair(arity, body_pv))

    Cycles are impossible in a PLAN DAG; the cache avoids redundant work
    for shared sub-values.

    Each constructor call is forced to WHNF immediately so that sub-terms
    are fully reduced before being passed to parent constructors. Without
    this, WHNF-only backends (Marduk) leave inner applications unreduced
    — e.g. App(PNat_law, 3) instead of App(Nat(0), 3) — producing wrong
    ADT structure when the parent constructor builds its result.
    """
    from dev.harness.eval import bevaluate as _bev
    if cache is None:
        cache = {}
    key = id(val)
    if key in cache:
        return cache[key]

    if is_nat(val):
        r = _bev(A(bc['Compiler.PNat'], val))
    elif is_app(val):
        r = _bev(A(A(bc['Compiler.PApp'],
               plan2pv(val.head, bc, cache)),
              plan2pv(val.tail, bc, cache)))
    elif is_pin(val):
        r = _bev(A(bc['Compiler.PPin'], plan2pv(val.item, bc, cache)))
    elif is_law(val):
        body_pv = plan2pv(val.body, bc, cache)
        pair = _bev(A(A(bc['Compiler.MkPair'], val.arity), body_pv))
        r = _bev(A(A(bc['Compiler.PLaw'], val.name), pair))
    else:
        r = _bev(A(bc['Compiler.PNat'], 0))

    cache[key] = r
    return r


# ---------------------------------------------------------------------------
# gls_bytes_decode: GLS Bytes → Python bytes
# ---------------------------------------------------------------------------

def gls_bytes_decode(ev):
    """
    Decode a GLS Bytes value (MkPair len content_nat) to Python bytes.

    GLS Bytes = A(A(N(0), length_nat), content_nat)
    content_nat is the little-endian encoding of the byte sequence.
    Returns None if ev is not a valid Bytes value.
    """
    from dev.harness.plan import nat as _get_nat
    if (is_app(ev) and is_app(ev.head)
            and is_nat(ev.head.head) and ev.head.head == 0):
        length = ev.head.tail
        content = ev.tail
        if is_nat(length) and is_nat(content):
            length_int = _get_nat(length)
            content_int = _get_nat(content)
            if length_int == 0:
                return b''
            return content_int.to_bytes(length_int, 'little')
    return None


# ---------------------------------------------------------------------------
# run_path_b: Python bootstrap compiled dict → Plan Assembler bytes via GLS
# ---------------------------------------------------------------------------

def run_path_b(bc, compiled):
    """
    Convert a Python bootstrap compiled dict to Plan Assembler bytes
    using GLS emit_program.

    Algorithm:
      1. Iterate the compiled dict (insertion order = source order)
         backwards, Cons-prepending each (name_nat, pval) pair, so the
         GLS list is in source order.
      2. Call bevaluate(A(emit_program, lst)).  emit_program folds left,
         appending one (#bind ...) per element, so the output is in list
         order = source order, as bootstrap.emit_pla.emit_program's is.
      3. Return decoded bytes.

    plan2pv makes no PNamed references, so a value that refers to another
    top-level binding is written inline, where emit_pla would write that
    binding's symbol.  The Python reference to compare with is therefore
    emit_pla with its binding dedup off (see _python_reference).

    NOTE: pv is pre-evaluated as a performance optimisation (avoids repeated
    evaluation if the same value appears multiple times).  _bmatch now forces
    its scrutinee unconditionally, so pre-evaluation is no longer required for
    correctness.
    """
    nil_val = bevaluate(bc['Compiler.Nil'])
    lst = nil_val
    cache = {}
    for fq_name, plan_val in reversed(list(compiled.items())):
        nn = int.from_bytes(fq_name.encode('ascii'), 'little')
        pv = bevaluate(plan2pv(plan_val, bc, cache))   # pre-evaluate for performance
        pair = A(A(bc['Compiler.MkPair'], nn), pv)
        lst = A(A(bc['Compiler.Cons'], pair), lst)

    old = sys.getrecursionlimit()
    sys.setrecursionlimit(max(old, 100000))
    try:
        result = bevaluate(A(bc['Compiler.emit_program'], lst))
    finally:
        sys.setrecursionlimit(old)

    return gls_bytes_decode(result)


def _compile_for_plan_asm(resolved, module):
    """compile_program under the Reaver target: these inputs feed the Plan
    Assembler emitters (GLS emit_program and bootstrap.emit_pla), which print
    Reaver's PLAN only, whatever GALLOWGLASS_BACKEND selects."""
    from bootstrap import target as _target
    from bootstrap.codegen import compile_program
    with _target.using(_target.REAVER):
        return compile_program(resolved, module)


def _python_reference(compiled):
    """What run_path_b should produce: bootstrap.emit_pla's format, one
    (#bind Sym expr) per binding in source order after the @boot line,
    with each value written in full (emit_pla's binding dedup off, since
    plan2pv makes no PNamed references)."""
    from bootstrap.emit_pla import _fq_to_symbol, emit_top
    lines = [f'(#bind {_fq_to_symbol(fq)} {emit_top(v)})\n'
             for fq, v in compiled.items()]
    return ('@boot\n' + ''.join(lines)).encode('utf-8')


def _bind_needle(fq):
    """The start of fq's (#bind ...) line in Plan Assembler output."""
    from bootstrap.emit_pla import _fq_to_symbol
    return b'(#bind ' + _fq_to_symbol(fq).encode('ascii') + b' '


def _non_bind_top_lines(output):
    """Unindented non-empty lines other than the @boot header and
    (#bind ...) forms."""
    lines = output.split(b'\n')
    if lines and lines[0] == b'@boot':
        lines = lines[1:]
    return [ln for ln in lines
            if ln and not ln.startswith(b' ') and not ln.startswith(b'(#bind ')]


# ---------------------------------------------------------------------------
# TestSelfhostBridge: unit tests for plan2pv
# ---------------------------------------------------------------------------

class TestSelfhostBridge(unittest.TestCase):
    """
    Verify the plan2pv bridge converts Python PLAN values to GLS PlanVal ADT.

    Each test constructs a Python PLAN value, converts it with plan2pv,
    then evaluates it with the corresponding GLS constructor and asserts
    structural equivalence.
    """

    @classmethod
    def setUpClass(cls):
        cls.bc = compile_module_bplan()

    def _pnat(self, n):
        return eval_bplan(self.bc['Compiler.PNat'], n)

    def _papp(self, f, x):
        return eval_bplan(self.bc['Compiler.PApp'], f, x)

    def _ppin(self, v):
        return eval_bplan(self.bc['Compiler.PPin'], v)

    def _plaw(self, name_nat, arity, body_pv):
        pair = eval_bplan(self.bc['Compiler.MkPair'], arity, body_pv)
        return eval_bplan(self.bc['Compiler.PLaw'], name_nat, pair)

    def test_bridge_pnat(self):
        """plan2pv(N(42)) produces the same value as PNat 42."""
        converted = eval_bplan(plan2pv(42, self.bc))
        expected = self._pnat(42)
        self.assertEqual(converted, expected,
            f'plan2pv(N(42)): got {converted!r}, expected {expected!r}')

    def test_bridge_pnat_zero(self):
        """plan2pv(N(0)) → PNat 0."""
        converted = eval_bplan(plan2pv(0, self.bc))
        expected = self._pnat(0)
        self.assertEqual(converted, expected)

    def test_bridge_papp(self):
        """plan2pv(A(N(3), N(7))) → PApp(PNat 3)(PNat 7)."""
        python_val = A(3, 7)
        converted = eval_bplan(plan2pv(python_val, self.bc))
        expected = self._papp(self._pnat(3), self._pnat(7))
        self.assertEqual(converted, expected,
            f'plan2pv(A(N(3),N(7))): got {converted!r}, expected {expected!r}')

    def test_bridge_ppin(self):
        """plan2pv(P(N(5))) → PPin(PNat 5)."""
        python_val = P(5)
        converted = eval_bplan(plan2pv(python_val, self.bc))
        expected = self._ppin(self._pnat(5))
        self.assertEqual(converted, expected)

    def test_bridge_plaw(self):
        """plan2pv(L(1, 0, N(1))) → PLaw 0 (MkPair 1 (PNat 1)).

        Identity law: arity=1, name=0, body=N(1) (first argument).
        """
        python_val = L(1, 0, 1)
        converted = eval_bplan(plan2pv(python_val, self.bc))
        expected = self._plaw(0, 1, self._pnat(1))
        self.assertEqual(converted, expected,
            f'plan2pv(L(1,0,1)): got {converted!r}, expected {expected!r}')

    def test_bridge_nested_app(self):
        """plan2pv(A(A(N(0), N(3)), N(7))) — two-level nesting."""
        python_val = A(A(0, 3), 7)
        converted = eval_bplan(plan2pv(python_val, self.bc))
        inner = self._papp(self._pnat(0), self._pnat(3))
        expected = self._papp(inner, self._pnat(7))
        self.assertEqual(converted, expected)

    def test_bridge_cache_sharing(self):
        """plan2pv cache: same Python object id → same result, no duplicate work."""
        shared = A(1, 2)
        outer = A(shared, shared)
        cache = {}
        plan2pv(outer, self.bc, cache)
        # After one call, shared is in the cache exactly once
        self.assertIn(id(shared), cache)
        self.assertEqual(len([k for k in cache if k == id(shared)]), 1)


# ---------------------------------------------------------------------------
# TestSelfhostEmitProgram: M8.8 harness gate (Path B)
# ---------------------------------------------------------------------------

# Curated GLS module for TestSelfhostEmitProgram.
# Small enough to run quickly (< 1s), but covers all construct types:
#   DType with nullary, unary, binary constructors
#   DLet: nat literal (PNat), simple lambda (PLaw), pattern match (Case_),
#         external ref (Core.PLAN.inc), identity/main function.
_CURATED_GLS = """\
external mod Core.PLAN {
  inc : Nat → Nat
}

type Option a =
  | None
  | Some a

type Pair a b =
  | MkPair a b

let truth : Nat = 1

let succ : Nat → Nat
  = λ n → Core.PLAN.inc n

let pred : Nat → Nat
  = λ n → match n { | 0 → 0 | k → k }

let fst : Pair Nat Nat → Nat
  = λ p → match p { | MkPair a _ → a }

let main : Nat → Nat
  = λ x → x
"""
_CURATED_MODULE = 'Test'


class TestSelfhostBytesJets(unittest.TestCase):
    """The harness jets for ``Compiler.bytes_*`` agree with the GLS code
    when their ``MkPair len content`` arguments are not yet evaluated.

    On the Marduk backend the jet wrapper used to force arguments only to
    WHNF, so these jets read such an argument as length 0 and content 0:
    ``Reaver.`` ++ ``BPLAN`` gave ``BPLAN``, and the self-host registered
    ``external mod Reaver.BPLAN`` items as ``BPLAN.*``.  Regression tests
    for ``dev/harness/marduk.py``'s ``_wrap_legacy_jet`` forcing to normal
    form.
    """

    @classmethod
    def setUpClass(cls):
        cls.bc = compile_module_bplan()

    @staticmethod
    def _nat(v):
        from dev.harness.plan import nat
        return int(nat(eval_bplan(v)))

    @staticmethod
    def _name(s):
        return int.from_bytes(s.encode(), 'little')

    def _pair(self, a, b):
        return A(A(self.bc['Compiler.MkPair'], a), b)

    def _fields(self, v):
        v = eval_bplan(v)
        return self._nat(v.head.tail), self._nat(v.tail)

    def test_concat_of_unevaluated_pairs(self):
        bc = self.bc
        left = A(bc['Compiler.name_append_dot'], self._pair(6, self._name('Reaver')))
        right = A(A(bc['Compiler.bytes_concat'], self._pair(2, self._name('BP'))),
                  self._pair(3, self._name('LAN')))
        got = self._fields(A(A(bc['Compiler.bytes_concat'], left), right))
        self.assertEqual(got, (12, self._name('Reaver.BPLAN')))

    def test_length_and_content_of_unevaluated_pair(self):
        bc = self.bc
        lazy = A(bc['Compiler.name_append_dot'], self._pair(6, self._name('Reaver')))
        self.assertEqual(self._nat(A(bc['Compiler.bytes_length'], lazy)), 7)
        self.assertEqual(self._nat(A(bc['Compiler.bytes_content'], lazy)),
                         self._name('Reaver.'))

    def test_qualified_module_name(self):
        bc = self.bc
        src = b'Reaver.BPLAN {'
        text = A(A(0, len(src)), int.from_bytes(src, 'little'))
        toks = A(A(A(A(bc['Compiler.lex'], text), 0), 1), 1)
        name = eval_bplan(A(bc['Compiler.parse_qual_name'], toks)).head.tail
        self.assertEqual(self._nat(name), self._name('Reaver.BPLAN'))


@_SKIP_LEGACY
class TestSelfhostEmitProgram(unittest.TestCase):
    """
    M8.8 Path B: Python bootstrap output → GLS emit_program → Plan Assembler.

    Uses a small curated GLS module (_CURATED_GLS) instead of the full
    430-definition Compiler.gls to keep the test fast (< 1s).  The curated
    module exercises all PlanVal constructor types that emit_program must
    handle: PNat (nat literal), PLaw (lambda, pattern match), PApp, PPin.

    Structural properties verified:
    - output is non-empty GLS Bytes
    - each top-level line starts with (#bind "
    - bind count equals definition count
    - a (#bind for Test.main is present
    - byte-identical Path B output for a 2-definition snippet

    It does NOT verify byte-identity with planvm output (that is Path A,
    deferred until cog infrastructure exists).
    """

    @classmethod
    def setUpClass(cls):
        from bootstrap.lexer import lex
        from bootstrap.parser import parse
        from bootstrap.scope import resolve
        from bootstrap.codegen import compile_program
        prog = parse(lex(_CURATED_GLS, '<curated>'), '<curated>')
        resolved, _ = resolve(prog, _CURATED_MODULE, {}, '<curated>')
        cls.compiled = _compile_for_plan_asm(resolved, _CURATED_MODULE)
        cls.bc = compile_module_bplan()
        cls.output = run_path_b(cls.bc, cls.compiled)

    def test_output_is_not_none(self):
        """run_path_b returns non-None bytes."""
        self.assertIsNotNone(self.output,
            'run_path_b returned None — gls_bytes_decode failed')

    def test_output_is_bytes(self):
        """Output is a Python bytes object."""
        self.assertIsInstance(self.output, bytes)

    def test_output_nonempty(self):
        """Output has length > 0."""
        self.assertGreater(len(self.output), 0,
            'emit_program produced empty output')

    def test_output_starts_with_bind(self):
        """Output is the @boot line, then a (#bind form."""
        self.assertTrue(
            self.output.startswith(b'@boot\n(#bind '),
            f'Output does not start with @boot then (#bind: {self.output[:40]!r}'
        )

    def test_output_matches_python_emitter(self):
        """Byte-identical to bootstrap.emit_pla (dedup off) on the same input."""
        self.assertEqual(self.output, _python_reference(self.compiled))

    def test_output_ends_with_newline(self):
        """Output ends with a newline (last bind form)."""
        self.assertTrue(
            self.output.endswith(b'\n'),
            f'Output does not end with newline: {self.output[-20:]!r}'
        )

    def test_output_bind_count_matches_compiled(self):
        """Number of (#bind lines equals number of definitions in compiled module."""
        bind_count = self.output.count(b'(#bind ')
        expected = len(self.compiled)
        self.assertEqual(bind_count, expected,
            f'bind count: got {bind_count}, expected {expected} (= len(compiled))')

    def test_output_contains_main_binding(self):
        """Output contains a (#bind for Test.main (the curated module entry point)."""
        needle = _bind_needle(f'{_CURATED_MODULE}.main')
        self.assertIn(needle, self.output,
            f'{_CURATED_MODULE}.main binding {needle!r} not found in output')

    def test_output_top_level_lines_are_bind_forms(self):
        """After the @boot header, every unindented non-empty line is a
        (#bind ...) form."""
        bad = _non_bind_top_lines(self.output)
        self.assertEqual(bad, [],
            f'Non-bind top-level lines found: {bad[:3]!r}')

    def test_output_nonempty_content(self):
        """Output is at least 200 bytes (9 defs × ~100 bytes each minimum)."""
        self.assertGreater(len(self.output), 200,
            f'Output suspiciously small: {len(self.output)} bytes')

    def test_tiny_snippet_path_b(self):
        """Path B on a 2-definition snippet produces correct Plan Assembler text.

        This is the unit-level version of the full self-hosting test.
        We compile a tiny GLS snippet with the Python bootstrap, run Path B,
        and check the exact output.
        """
        from bootstrap.lexer import lex
        from bootstrap.parser import parse
        from bootstrap.scope import resolve
        from bootstrap.codegen import compile_program

        src = 'let answer : Nat = 42\nlet double : Nat\n  = answer\n'
        prog = parse(lex(src, '<snippet>'), '<snippet>')
        resolved, _ = resolve(prog, 'Test', {}, '<snippet>')
        snippet_compiled = _compile_for_plan_asm(resolved, 'Test')

        bc = self.bc
        output = run_path_b(bc, snippet_compiled)
        self.assertIsNotNone(output, 'Path B snippet produced None')
        self.assertEqual(output.count(b'(#bind '), 2,
            f'Expected 2 bind forms for 2-def snippet, got: {output!r}')
        self.assertEqual(output,
            b'@boot\n(#bind Test_answer 42)\n(#bind Test_double 42)\n')


# ---------------------------------------------------------------------------
# Mixed-arity type: behavioral and emit tests (M8.8 revisit)
# ---------------------------------------------------------------------------

# GLS module with a 3-constructor mixed-arity type:
#   Leaf Nat    — unary, tag=0 → outer Case_ z fires
#   Node Nat Nat — binary, tag=1 → outer Case_ app fires
#   Wrap Nat    — unary, tag=2 → outer Case_ m fires (non-zero unary tag)
#
# Wrap exercises the non-zero-unary-tag path fixed in cg_build_unary_m_body
# and cg_build_tag_chain.
_MIXED_GLS = """\
type Tree =
  | Leaf Nat
  | Node Nat Nat
  | Wrap Nat

let tree_val : Tree → Nat
  = λ t → match t {
      | Leaf x   → x
      | Node l _ → l
      | Wrap w   → w
    }

let tree_tag : Tree → Nat
  = λ t → match t {
      | Leaf _   → 0
      | Node _ _ → 1
      | Wrap _   → 2
    }
"""
_MIXED_MODULE = 'Test'

# Module-level cache for the mixed-arity compiled dicts, by purpose.
_MIXED_COMPILED: dict = {}


def compile_mixed(for_plan_asm: bool = False):
    """The mixed-arity module, compiled for the current target (to evaluate),
    or for Reaver (``for_plan_asm``, to emit Plan Assembler)."""
    if for_plan_asm not in _MIXED_COMPILED:
        from bootstrap.lexer import lex
        from bootstrap.parser import parse
        from bootstrap.scope import resolve
        from bootstrap.codegen import compile_program
        prog = parse(lex(_MIXED_GLS, '<mixed>'), '<mixed>')
        resolved, _ = resolve(prog, _MIXED_MODULE, {}, '<mixed>')
        _MIXED_COMPILED[for_plan_asm] = (
            _compile_for_plan_asm(resolved, _MIXED_MODULE) if for_plan_asm
            else compile_program(resolved, _MIXED_MODULE))
    return _MIXED_COMPILED[for_plan_asm]


class TestMixedArityBehavioral(unittest.TestCase):
    """
    Behavioral correctness for mixed-arity type pattern matches
    (Python-bootstrap-compiled).

    Tree has three constructors:
      Leaf Nat     (unary, tag=0) — outer Case_ z fires
      Node Nat Nat (binary, tag=1) — outer Case_ app fires, inner dispatch
      Wrap Nat     (unary, tag=2) — outer Case_ m fires (non-zero unary tag)

    Before the M8.8 revisit fix, Wrap returned 0 instead of the field value.
    The fix: cg_build_unary_z_body / cg_build_unary_m_body + the
    cg_build_tag_chain non-zero first-tag branch.

    Note: these tests verify the PYTHON BOOTSTRAP codegen, which was also
    fixed with an equivalent patch (see tests/bootstrap/test_codegen.py).
    Testing the GLS self-hosting codegen requires planvm (Path A, deferred).
    """

    @classmethod
    def setUpClass(cls):
        cls.c = compile_mixed()

    def _make(self, con_name, *args):
        """Construct a Tree value (constructor applied to fields)."""
        val = self.c[f'{_MIXED_MODULE}.{con_name}']
        for arg in args:
            val = A(val, arg)
        return val

    def _call(self, fn_name, *args):
        fn = self.c[f'{_MIXED_MODULE}.{fn_name}']
        return eval_bplan(fn, *args)

    # --- tree_val: return the first (or only) field ---

    def test_tree_val_leaf(self):
        """tree_val (Leaf 42) = 42  [unary tag=0, outer-z path]."""
        self.assertEqual(self._call('tree_val', self._make('Leaf', 42)), 42)

    def test_tree_val_node(self):
        """tree_val (Node 7 99) = 7  [binary tag=1, app path]."""
        self.assertEqual(self._call('tree_val', self._make('Node', 7, 99)), 7)

    def test_tree_val_wrap(self):
        """tree_val (Wrap 55) = 55  [unary tag=2, non-zero outer-m path]."""
        self.assertEqual(self._call('tree_val', self._make('Wrap', 55)), 55)

    # --- tree_tag: return the constructor index ---

    def test_tree_tag_leaf(self):
        """tree_tag (Leaf 0) = 0."""
        self.assertEqual(self._call('tree_tag', self._make('Leaf', 0)), 0)

    def test_tree_tag_node(self):
        """tree_tag (Node 0 0) = 1."""
        self.assertEqual(self._call('tree_tag', self._make('Node', 0, 0)), 1)

    def test_tree_tag_wrap(self):
        """tree_tag (Wrap 0) = 2."""
        self.assertEqual(self._call('tree_tag', self._make('Wrap', 0)), 2)


@_SKIP_LEGACY
class TestMixedArityEmit(unittest.TestCase):
    """
    Path B for the mixed-arity module: GLS emit_program serializes the
    Python-bootstrap-compiled Tree functions to valid Plan Assembler text.

    This exercises emit_body_val / emit_bval_dispatch on the PlanVal IR
    produced from a mixed-arity match — in particular PNat and PPin values
    that arise from the unary constructor arms.
    """

    @classmethod
    def setUpClass(cls):
        cls.compiled = compile_mixed(for_plan_asm=True)
        cls.bc = compile_module_bplan()
        cls.output = run_path_b(cls.bc, cls.compiled)

    def test_output_not_none(self):
        self.assertIsNotNone(self.output,
            'run_path_b returned None for mixed-arity module')

    def test_output_is_bytes(self):
        self.assertIsInstance(self.output, bytes)

    def test_output_nonempty(self):
        self.assertGreater(len(self.output), 0)

    def test_output_bind_count(self):
        """Number of (#bind lines equals number of compiled definitions."""
        bind_count = self.output.count(b'(#bind ')
        self.assertEqual(bind_count, len(self.compiled),
            f'bind count: got {bind_count}, expected {len(self.compiled)}')

    def test_output_has_tree_val(self):
        """Output contains a (#bind for Test.tree_val."""
        needle = _bind_needle(f'{_MIXED_MODULE}.tree_val')
        self.assertIn(needle, self.output,
            f'{_MIXED_MODULE}.tree_val binding not found in output')

    def test_output_has_tree_tag(self):
        """Output contains a (#bind for Test.tree_tag."""
        needle = _bind_needle(f'{_MIXED_MODULE}.tree_tag')
        self.assertIn(needle, self.output,
            f'{_MIXED_MODULE}.tree_tag binding not found in output')

    def test_output_top_level_lines_are_bind_forms(self):
        """After the @boot header, every non-indented non-empty line is a
        (#bind ...) form."""
        bad = _non_bind_top_lines(self.output)
        self.assertEqual(bad, [],
            f'Non-bind top-level lines: {bad[:3]!r}')


# ---------------------------------------------------------------------------
# TestSelfhostGolden: byte-identity gate against checked-in goldens (AUDIT.md A4)
# ---------------------------------------------------------------------------
#
# With Path A skipped pending Phase G, byte-identity is the only correctness
# criterion for self-host emission.  `TestSelfhostEmitProgram` checks shape
# and, on the curated fixture, byte-identity with bootstrap.emit_pla; this
# class covers all three fixtures.
#
# This class compares Path B output with bootstrap.emit_pla (the oracle,
# see _python_reference) and with checked-in golden files.  We use
# three scopes:
#   - snippet: 52 bytes, two trivial bindings.  Smallest possible drift signal.
#   - curated: 1055 bytes, exercises PNat / PApp / PLaw / PPin via the same
#              fixture TestSelfhostEmitProgram already uses.
#   - mixed:   2828 bytes, mixed-arity (Leaf/Node/Wrap) constructor matching,
#              the codepath that hosted the F11 + AUDIT.md A1 bugs.
#
# Each is checked into `tests/compiler/golden/path_b_<label>.pla`.  The full
# Compiler.gls Path B run takes minutes (Path A territory) and is deferred to
# Phase G; these three small fixtures cover the same emit-layer logic in
# under a tenth of a second.
#
# When the goldens are intentionally outdated (e.g. an emit-format change),
# regenerate by running with `UPDATE_GOLDEN=1`:
#
#     UPDATE_GOLDEN=1 python3 -m pytest tests/compiler/test_selfhost.py \
#         -k TestSelfhostGolden
#
# Then inspect the diff with `git diff tests/compiler/golden/` and commit.
# ---------------------------------------------------------------------------

GOLDEN_DIR = os.path.join(os.path.dirname(__file__), 'golden')

# Snippet shared with TestSelfhostEmitProgram.test_tiny_snippet_path_b — keep
# in sync.  If you change one, change the other (and regenerate the golden).
_GOLDEN_SNIPPET_GLS = 'let answer : Nat = 42\nlet double : Nat\n  = answer\n'


@_SKIP_LEGACY
class TestSelfhostGolden(unittest.TestCase):
    """
    Path B byte-identity gate against checked-in golden files.

    See module-level comment for rationale and the UPDATE_GOLDEN workflow.
    """

    @classmethod
    def setUpClass(cls):
        cls.bc = compile_module_bplan()

    def _compile(self, src, module):
        from bootstrap.lexer import lex
        from bootstrap.parser import parse
        from bootstrap.scope import resolve
        from bootstrap.codegen import compile_program
        prog = parse(lex(src, '<golden>'), '<golden>')
        resolved, _ = resolve(prog, module, {}, '<golden>')
        return _compile_for_plan_asm(resolved, module)

    def _check_golden(self, label, src, module):
        compiled = self._compile(src, module)
        actual = run_path_b(self.bc, compiled)
        self.assertIsNotNone(actual,
            f'run_path_b returned None for {label!r} — gls_bytes_decode failed')
        # The golden is only a record; the Python emitter is the oracle.
        # Checked first, so UPDATE_GOLDEN cannot record wrong output.
        self.assertEqual(actual, _python_reference(compiled),
            f'Path B output for {label!r} differs from bootstrap.emit_pla')
        path = os.path.join(GOLDEN_DIR, f'path_b_{label}.pla')

        if os.environ.get('UPDATE_GOLDEN'):
            os.makedirs(GOLDEN_DIR, exist_ok=True)
            with open(path, 'wb') as f:
                f.write(actual)
            self.skipTest(f'UPDATE_GOLDEN: rewrote {path} ({len(actual)} bytes)')

        self.assertTrue(os.path.exists(path),
            f'Golden file missing: {path}\n'
            f'Generate with: UPDATE_GOLDEN=1 python3 -m pytest '
            f'tests/compiler/test_selfhost.py -k TestSelfhostGolden')
        with open(path, 'rb') as f:
            expected = f.read()
        if actual != expected:
            # Locate the first byte that diverges to make the failure readable.
            for i, (a, b) in enumerate(zip(actual, expected)):
                if a != b:
                    diverge_at = i
                    break
            else:
                diverge_at = min(len(actual), len(expected))
            ctx_lo = max(0, diverge_at - 20)
            ctx_hi = diverge_at + 40
            self.fail(
                f'Path B output for {label!r} drifted from golden.\n'
                f'  golden:  {len(expected)} bytes ({path})\n'
                f'  actual:  {len(actual)} bytes\n'
                f'  diverge at byte {diverge_at}:\n'
                f'    expected: {expected[ctx_lo:ctx_hi]!r}\n'
                f'    actual:   {actual[ctx_lo:ctx_hi]!r}\n'
                f'If this drift is intentional, regenerate with:\n'
                f'  UPDATE_GOLDEN=1 python3 -m pytest '
                f'tests/compiler/test_selfhost.py -k TestSelfhostGolden\n'
                f'then inspect `git diff tests/compiler/golden/` before committing.'
            )

    def test_golden_snippet(self):
        """Two-binding snippet: smallest drift signal."""
        self._check_golden('snippet', _GOLDEN_SNIPPET_GLS, 'Test')

    def test_golden_curated(self):
        """Curated GLS exercising PNat/PApp/PLaw/PPin shapes."""
        self._check_golden('curated', _CURATED_GLS, _CURATED_MODULE)

    def test_golden_mixed(self):
        """Mixed-arity (Leaf/Node/Wrap) — codepath that hosted F11 and A1."""
        self._check_golden('mixed', _MIXED_GLS, _MIXED_MODULE)


if __name__ == '__main__':
    unittest.main()
