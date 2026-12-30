"""bootstrap.target_v1: codegen spelling PLAN v1 directly.

The oracle is tests/bootstrap/v1_oracle.py, which lowers Reaver output to
v1 after codegen: compiling under the v1 target must give the same seeds.
"""

import os
import sys
import unittest

from bootstrap import target
from bootstrap.build import build_modules
from bootstrap.codegen import compile_program
from bootstrap.emit_v1 import build_silo, link as link_v1, read, Reader
from tests.bootstrap.v1_oracle import link as link_reaver
from bootstrap.lexer import lex
from bootstrap.parser import parse
from bootstrap.scope import resolve
from bootstrap.target_v1 import V1, _NoV1
from dev.harness.plan import N
from marduk.v1 import core, jets as v1jets, notation

sys.setrecursionlimit(max(sys.getrecursionlimit(), 50_000))


def _show(x):
    return notation.show_value(x)


def _body(b, n=3):
    """A body built under V1, read as a law body with n variables."""
    return _show(Reader().body(b, n))


def _compile(src, module='Test'):
    prog = parse(lex(src, '<test>'), '<test>')
    resolved, _ = resolve(prog, module, {}, '<test>')
    return compile_program(resolved, module)


def _prelude_sources():
    import tests.prelude.test_full_prelude as T
    out = []
    for mod in T.MODULES:
        with open(os.path.join(T.CORE_DIR, mod.split('.')[-1] + '.gls')) as f:
            out.append((mod, f.read()))
    return out


def _both(build):
    """(silo via Reaver codegen + the oracle, silo via the v1 target)."""
    with target.using(target.REAVER):
        a = build_silo(link_reaver(build()))
    with target.using(V1):
        b = build_silo(link_v1(build()))
    return a, b


_EFF = ('eff Yield {\n  yield_val : Nat → Nat\n}\n'
        'let comp = xx ← yield_val 10 in yield_val xx\n'
        'let idf = λ q → q\nlet app = λ g x → g x\n')
# resume in head, argument, passed-as-function and let positions; deep
# and once.
_HANDLERS = {
    'head': 'let result = handle comp {\n  | return rr → rr\n  | yield_val vv kk → kk 99\n}',
    'arg': 'let result = handle comp {\n  | return rr → rr\n  | yield_val vv kk → idf (kk 99)\n}',
    'passed': 'let result = handle comp {\n  | return rr → rr\n  | yield_val vv kk → app kk 99\n}',
    'once': 'let result = handle comp {\n  | return rr → rr\n  | once yield_val vv kk → kk 99\n}',
    'let': 'let result = handle comp {\n  | return rr → rr\n  | yield_val vv kk → let j = kk in j 3\n}',
    'let2': 'let result = handle comp {\n  | return rr → rr\n  | yield_val vv kk → let j = kk in let i = j in i 4\n}',
}


def _run_cps(comp):
    """A handled computation's result: applied to the null dispatch and the
    identity continuation, as tests/bootstrap/test_codegen.py's run_cps."""
    from dev.harness.plan import L, P
    nd = read(L(3, 0, P(N(0))))
    io = read(L(2, 0, N(2)))
    return core.norm(core._thunks(comp, [nd, io]))


class TestShapes(unittest.TestCase):
    """The v1 body spellings (bootstrap/target_v1.py docstring)."""

    def test_calls_are_flat(self):
        self.assertEqual(_body(V1.call(V1.call(N(1), N(2)), N(3))), '[1 2 3]')

    def test_call_arguments_that_are_calls_are_shared(self):
        self.assertEqual(_body(V1.call(N(1), V1.call(N(2), N(3)))), '[1 1[[2 3]]]')

    def test_lets_are_one_table(self):
        b = V1.let(V1.call(N(1), N(1)), V1.let(N(2), N(3)))
        self.assertEqual(_body(b), '1[1[[1 1]] 2 3]')

    def test_subst_respells(self):
        k = V1.call(N(1), N(2))
        # head: flattened; argument and binding: shared; quote: untouched.
        self.assertEqual(_body(V1.subst(V1.call(N(9), N(3)), 9, k)), '[1 2 3]')
        self.assertEqual(_body(V1.subst(V1.call(N(3), N(9)), 9, k)), '[3 1[[1 2]]]')
        self.assertEqual(_body(V1.subst(V1.let(N(9), N(3)), 9, k)), '1[1[[1 2]] 3]')
        self.assertEqual(_body(V1.subst(V1.quote(N(9)), 9, k)), '[9]')

    def test_literals_are_quoted(self):
        self.assertEqual(_body(V1.lit(7, 1), 1), '[7]')

    def test_target_is_scoped(self):
        before = target.current()
        with target.using(V1):
            self.assertIs(target.current(), V1)
            with target.using(target.REAVER):
                self.assertIs(target.current(), target.REAVER)
            self.assertIs(target.current(), V1)
        self.assertIs(target.current(), before)

    def test_default_applies_in_other_threads(self):
        import threading
        before = target.current()
        seen = []
        target.set_default(V1)
        try:
            t = threading.Thread(target=lambda: seen.append(target.current()))
            t.start(); t.join()
        finally:
            target.set_default(target.REAVER if before is target.REAVER else before)
        self.assertEqual(seen, [V1])


class TestAgainstEmitV1(unittest.TestCase):
    """Same seeds as lowering the Reaver output."""

    def test_prelude(self):
        a, b = _both(lambda: build_modules(_prelude_sources()))
        self.assertEqual(a.manifest, b.manifest)
        self.assertEqual(a.root, b.root)

    def test_compiler_gls(self):
        # The self-hosting compiler.  Its top-level computations are run by
        # the harness's Python jets (on both sides alike; law bodies are
        # still compared seed for seed), and the bindings that use Reaver's
        # RPLAN I/O have no v1 translation: they must be the same on both.
        from bootstrap.emit_v1 import link_policy, Untranslatable
        from tests.bootstrap.v1_oracle import Lowerer
        from dev.harness import v1 as hv1
        from tests.compiler.test_selfhost import SRC_PATH, MODULE

        def build():
            src = open(SRC_PATH).read()
            prog = parse(lex(src, SRC_PATH), SRC_PATH)
            resolved, _ = resolve(prog, MODULE, {}, SRC_PATH)
            return compile_program(resolved, MODULE)

        def lenient(compiled, make):
            names, pinned, keep = {}, set(), []
            link_policy(compiled, names, pinned, keep)
            rd = make(names, pinned)
            out, bad = {}, set()
            for fq, v in compiled.items():
                try:
                    out[fq] = core.norm(rd.value(v))
                except Untranslatable:
                    bad.add(fq)
            return out, bad

        saved = dict(v1jets._REGISTRY)
        self.addCleanup(self._restore_jets, saved)
        with target.using(target.REAVER):
            rc = build()
        hv1.register_jets(rc)
        a, bad_a = lenient(rc, lambda n, p: Lowerer(names=n, pinned=p))
        with target.using(V1):
            b, bad_b = lenient(build(), Reader)
        self.assertEqual(bad_a, bad_b)
        self.assertGreater(len(a), 700)
        self.assertEqual(build_silo(a).root, build_silo(b).root)

    @staticmethod
    def _restore_jets(saved):
        v1jets.clear_jets()
        for (name, arity), fn in saved.items():
            v1jets.register_jet(name, arity, fn)

    def test_global_tuple(self):
        src = 'let tup = (3, 4, 5)\nlet fget = λ x → tup\nlet main = fget 0'
        with target.using(V1):
            v = link_v1(_compile(src))
        self.assertEqual(_show(v['Test.main']), _show(v['Test.tup']))

    def test_top_level_match(self):
        for k, want in ((0, 10), (3, 20)):
            with self.subTest(k=k), target.using(V1):
                v = link_v1(_compile(f'let main = match {k} {{ | 0 → 10 | _ → 20 }}'))
                self.assertEqual(v['Test.main'], want)

    def test_prim_arity(self):
        self.assertNotIsInstance(V1.prim('Add', 2), _NoV1)
        self.assertIsInstance(V1.prim('Add', 3), _NoV1)
        self.assertIsInstance(V1.prim('Add', 2, rplan=True), _NoV1)

    def test_snippets(self):
        srcs = [
            'let main = 42',
            'let add2 = λ a b → a\nlet main = add2 1 2',
            'type T = | Aa | Bb Nat | Cc Nat Nat\n'
            'let pick = λ t → match t { | Aa → 0 | Bb n → n | Cc a b → b }\n'
            'let main = pick (Cc 1 2)',
            'let chain = λ n → let m = n in let k = m in k\nlet main = chain 5',
            # Global values placed in a body are constants (bconst).
            'let txt = "ab"\nlet fget = λ x → txt\nlet main = fget 0',
            'type P = | MkP Nat Nat\nlet tup = MkP 1 2\nlet fget = λ x → tup\nlet main = fget 0',
            'let tup = (3, 4, 5)\nlet fget = λ x → tup\nlet main = fget 0',
            # Top-level matches (elim_top).
            'let main = match 0 { | 0 → 10 | _ → 20 }',
            'let main = match 3 { | 0 → 10 | _ → 20 }',
        ] + [_EFF + h for h in _HANDLERS.values()]
        for src in srcs:
            with self.subTest(src=src):
                a, b = _both(lambda: _compile(src))
                self.assertEqual(a.root, b.root)

    def test_one_byte_text_global(self):
        # "a" is (1 97): raw in a v1 body it would read as a memo of 97.
        src = 'let txt = "a"\nlet fget = λ x → txt\nlet main = fget 0'
        with target.using(V1):
            v = link_v1(_compile(src))
        self.assertEqual(_show(v['Test.main']), _show(v['Test.txt']))

    def test_handlers(self):
        # resume is substituted after the arm body is spelled (subst).
        want = {'head': 99, 'arg': 99, 'passed': 99, 'once': 0, 'let': 3, 'let2': 4}
        outer = ('\nlet result2 = handle result {\n  | return rr → rr\n'
                 '  | yield_val vv kk → kk 0\n}')
        for k, h in _HANDLERS.items():
            with self.subTest(k):
                src = _EFF + h + (outer if k == 'once' else '')
                with target.using(V1):
                    v = link_v1(_compile(src))
                got = v['Test.result2' if k == 'once' else 'Test.result']
                self.assertEqual(_run_cps(got), want[k])

    def test_evaluation(self):
        with target.using(V1):
            low = link_v1(build_modules(_prelude_sources()))
        r = core.norm(core._thunks(low['Core.Nat.mul'], [6, 7]))
        self.assertEqual(r, 42)


if __name__ == '__main__':
    unittest.main()
