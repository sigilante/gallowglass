"""bootstrap.emit_v1: lowering to PLAN v1, seeds and .plan text.

Needs marduk-plan 0.3.0 or later (``marduk.v1``); CI installs it from
``vendor/marduk`` at the revision in ``vendor.lock``.
"""

import hashlib
import sys
import unittest

from bootstrap.lexer import lex
from bootstrap.parser import parse
from bootstrap.scope import resolve
from bootstrap.codegen import compile_program
from bootstrap import emit_v1
from bootstrap.emit_v1 import Lowerer, Untranslatable, lower, seeds, plan_text
from dev.harness.plan import P, L, A
from marduk.v1 import core, notation
from marduk.v1.core import PIN, LAW

sys.setrecursionlimit(max(sys.getrecursionlimit(), 50_000))


def _nm(s):
    return int.from_bytes(s.encode(), 'little')


def _compile(src, module='Test'):
    prog = parse(lex(src, '<test>'), '<test>')
    resolved, _ = resolve(prog, module, {}, '<test>')
    return compile_program(resolved, module)


def _show(x):
    return notation.show_value(x)


_PRELUDE = None


def _prelude():
    global _PRELUDE
    if _PRELUDE is None:
        import tests.prelude.test_full_prelude as T
        compiled = T._build_full_prelude()
        _PRELUDE = compiled, lower(compiled)
    return _PRELUDE


def _apply(f, *xs):
    return core.norm(core._thunks(f, list(xs)))


class TestBodies(unittest.TestCase):
    """The body rules (module docstring), on hand-built legacy bodies."""

    def test_variable(self):
        self.assertEqual(_show(Lowerer().body(1, 2)), '1')

    def test_natural_above_depth_is_quoted(self):
        self.assertEqual(_show(Lowerer().body(5, 2)), '[5]')

    def test_bare_pin_is_quoted_not_a_selector(self):
        # A bare pin as a whole v1 body is a selector; a legacy bare pin is
        # a constant, so it must come out quoted.
        self.assertEqual(_show(Lowerer().body(P(7), 1)), '[#7]')

    def test_bare_law_is_quoted(self):
        b = Lowerer().body(L(1, _nm('f'), 1), 1)
        self.assertEqual(_show(b), '[{1 "f" 1}]')

    def test_call_chain_flattened(self):
        # (0 (0 f x) y) with f, x, y variables 1, 2, 3
        b = A(A(0, A(A(0, 1), 2)), 3)
        self.assertEqual(_show(Lowerer().body(b, 3)), '[1 2 3]')

    def test_let_chain_becomes_one_table(self):
        # (1 v (1 w r)): two lets, then the result, variable 4
        b = A(A(1, 2), A(A(1, 3), 4))
        self.assertEqual(_show(Lowerer().body(b, 2)), '1[2 3 4]')

    def test_rplan_call_is_untranslatable(self):
        b = A(A(0, A(0, P(82))), A(0, 5))
        with self.assertRaises(Untranslatable):
            Lowerer().body(b, 1)


class TestSnippet(unittest.TestCase):

    def test_top_level_laws_are_pinned_and_named(self):
        low = lower(_compile('let double = λ n → n\nlet main = double 5'))
        d = core.deref(low['Test.double'])
        self.assertEqual(d.k, PIN)
        self.assertEqual(core.deref(d.x).k, LAW)
        self.assertEqual(core.deref(d.x).y, _nm('Test.double'))

    def test_computation_is_normalised(self):
        low = lower(_compile('let id = λ n → n\nlet main = id 42'))
        self.assertEqual(low['Test.main'], 42)


class TestPrelude(unittest.TestCase):

    def test_every_value_is_normal(self):
        _, low = _prelude()
        for fq, v in low.items():
            v = core.deref(v)
            with self.subTest(fq=fq):
                self.assertTrue(type(v) is int or v.k == PIN,
                                f'{fq} is neither a natural nor a pin')

    def test_pinned_laws_carry_an_fq_name(self):
        compiled, low = _prelude()
        fqs = {_nm(fq) for fq in compiled}
        for fq, v in low.items():
            v = core.deref(v)
            if type(v) is int:
                continue
            x = core.deref(v.x)
            if type(x) is not int and x.k == LAW and fq != 'Core.PLAN.inc':
                with self.subTest(fq=fq):
                    self.assertIn(x.y, fqs)

    def test_lowering_is_deterministic(self):
        import tests.prelude.test_full_prelude as T
        compiled, low = _prelude()
        again = lower(T._build_full_prelude())
        self.assertEqual(seeds(low)[0], seeds(again)[0])

    def test_silo_is_keyed_by_seed_hash(self):
        _, low = _prelude()
        manifest, silo = seeds(low)
        for h, s in silo.items():
            self.assertEqual(h, hashlib.sha256(s).digest())
        for fq, h in manifest.items():
            self.assertIn(h, silo, fq)

    def test_plan_text_reads_back_to_the_same_hashes(self):
        _, low = _prelude()
        text = plan_text(low)
        r = notation.run_text(text)
        self.assertFalse(r.failures, r.failures[:3])
        self.assertEqual(r.passed, len(seeds(low)[0]))

    def test_evaluation(self):
        _, low = _prelude()
        Cons, Nil = low['Core.List.Cons'], low['Core.List.Nil']
        lst = core._thunks(Cons, [1, core._thunks(Cons, [2, core._thunks(Cons, [3, Nil])])])
        cases = [
            (('Core.Nat.add', 3, 4), '7'),
            (('Core.Nat.sub', 3, 7), '0'),
            (('Core.Nat.div_nat', 17, 5), '3'),
            (('Core.Text.show_nat', 7), '1["7"]'),
            (('Core.List.length', lst), '3'),
            (('Core.List.foldl', low['Core.Nat.add'], 0, lst), '6'),
        ]
        for (fq, *args), want in cases:
            with self.subTest(fq=fq):
                self.assertEqual(_show(_apply(low[fq], *args)), want)


if __name__ == '__main__':
    unittest.main()
