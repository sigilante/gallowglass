"""tests/bootstrap/v1_oracle.py: the Reaver->v1 lowering used as the
oracle for the v1 codegen target, on hand-built Reaver bodies."""

import sys
import unittest

from dev.harness.plan import P, L, A, N
from marduk.v1 import core, notation
from marduk.v1.core import LAW

from tests.bootstrap.v1_oracle import Lowerer, Untranslatable

sys.setrecursionlimit(max(sys.getrecursionlimit(), 50_000))


def _nm(s):
    return int.from_bytes(s.encode(), 'little')


def _show(x):
    return notation.show_value(x)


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

    def test_let_binding_call_is_by_need(self):
        # (1 (0 f x) r): a call bound by a let is shared, as in Reaver
        b = A(A(1, A(A(0, 1), 1)), 2)
        self.assertEqual(_show(Lowerer().body(b, 1)), '1[1[[1 1]] 2]')

    def test_call_argument_call_is_by_need(self):
        # (0 f (0 g x)): an argument that is a call is shared
        b = A(A(0, 1), A(A(0, 1), 1))
        self.assertEqual(_show(Lowerer().body(b, 1)), '[1 1[[1 1]]]')

    def test_atomic_arguments_are_not_memoised(self):
        b = A(A(0, 1), A(0, 7))
        self.assertEqual(_show(Lowerer().body(b, 1)), '[1 [7]]')

    def test_pinned_naturals_are_data(self):
        # P(0..2) were opcode pins once; codegen no longer emits them, and a
        # pin-wrapped nullary constructor is P(0), so they are data.
        lo = Lowerer()
        self.assertEqual(_show(lo.value(P(0))), '#0')
        self.assertEqual(_show(lo.value(P(2))), '#2')

    def test_bplan_law_has_reavers_arity(self):
        # Plan.hs: op 66 ["Law", a, m, b] = L (nat a + 1) m b
        call = A(P(66), A(A(A(_nm('Law'), 1), _nm('f')), 1))
        law = core.deref(core.norm(Lowerer().value(call)))
        self.assertEqual(law.k, LAW)
        self.assertEqual(law.x, 2)

    def test_rplan_call_is_untranslatable(self):
        b = A(A(0, A(0, P(82))), A(0, 5))
        with self.assertRaises(Untranslatable):
            Lowerer().body(b, 1)


if __name__ == '__main__':
    unittest.main()
