"""bootstrap.target_v1: codegen spelling PLAN v1 directly.

The oracle is bootstrap.emit_v1, which lowers Reaver output to v1 after
codegen: compiling under the v1 target must give the same seeds.
"""

import os
import sys
import unittest

from bootstrap import target
from bootstrap.build import build_modules
from bootstrap.codegen import compile_program
from bootstrap.emit_v1 import build_silo, link as link_reaver
from bootstrap.lexer import lex
from bootstrap.parser import parse
from bootstrap.scope import resolve
from bootstrap.target_v1 import V1, link as link_v1, _Reader
from dev.harness.plan import N
from marduk.v1 import core, notation

sys.setrecursionlimit(max(sys.getrecursionlimit(), 50_000))


def _show(x):
    return notation.show_value(x)


def _body(b, n=3):
    """A body built under V1, read as a law body with n variables."""
    return _show(_Reader({}, set()).body(b, n))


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
    """(silo via Reaver codegen + emit_v1.link, silo via the v1 target)."""
    a = build_silo(link_reaver(build()))
    with target.using(V1):
        b = build_silo(link_v1(build()))
    return a, b


class TestShapes(unittest.TestCase):
    """The v1 body spellings (bootstrap/target_v1.py docstring)."""

    def test_calls_are_flat(self):
        self.assertEqual(_body(V1.call(V1.call(N(1), N(2)), N(3))), '[1 2 3]')

    def test_call_arguments_that_are_calls_are_shared(self):
        self.assertEqual(_body(V1.call(N(1), V1.call(N(2), N(3)))), '[1 1[[2 3]]]')

    def test_lets_are_one_table(self):
        b = V1.let(V1.call(N(1), N(1)), V1.let(N(2), N(3)))
        self.assertEqual(_body(b), '1[1[[1 1]] 2 3]')

    def test_literals_are_quoted(self):
        self.assertEqual(_body(V1.lit(7, 1), 1), '[7]')

    def test_target_is_scoped(self):
        with target.using(V1):
            self.assertIs(target.current(), V1)
        self.assertIs(target.current(), target.REAVER)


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
        from bootstrap.emit_v1 import Lowerer, link_policy, Untranslatable
        from bootstrap.target_v1 import _Reader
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

        rc = build()
        hv1.register_jets(rc)
        a, bad_a = lenient(rc, lambda n, p: Lowerer(names=n, pinned=p))
        with target.using(V1):
            b, bad_b = lenient(build(), _Reader)
        self.assertEqual(bad_a, bad_b)
        self.assertGreater(len(a), 700)
        self.assertEqual(build_silo(a).root, build_silo(b).root)

    def test_snippets(self):
        srcs = [
            'let main = 42',
            'let add2 = λ a b → a\nlet main = add2 1 2',
            'type T = | Aa | Bb Nat | Cc Nat Nat\n'
            'let pick = λ t → match t { | Aa → 0 | Bb n → n | Cc a b → b }\n'
            'let main = pick (Cc 1 2)',
            'let chain = λ n → let m = n in let k = m in k\nlet main = chain 5',
        ]
        for src in srcs:
            with self.subTest(src=src):
                a, b = _both(lambda: _compile(src))
                self.assertEqual(a.root, b.root)

    def test_evaluation(self):
        with target.using(V1):
            low = link_v1(build_modules(_prelude_sources()))
        r = core.norm(core._thunks(low['Core.Nat.mul'], [6, 7]))
        self.assertEqual(r, 42)


if __name__ == '__main__':
    unittest.main()
