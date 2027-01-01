"""A global's value placed raw in a law body keeps its meaning after it is
forced.

The default codegen target places a global's value in a law body raw
(``ReaverTarget.const``); Reaver reads any body node that is not a natural,
call or quote as a constant.  A constructor constant such as ``MkSFP Neg 7``
is an unevaluated application there, and its value, ``(0 1 7)``, has the
shape of a call.  Marduk updates a forced node in place, so the harness must
not hand it the body's own node: when it did, forcing the constant in one law
made every later read of it in another law a call (``Neg`` gave 0, ``Pos``
a self-call that never ends).  Found as Lesson 06 cell 96 (``H|0⟩`` with
``x=+0.000`` for ``+0.998``).
"""

import sys

import pytest

from bootstrap.glass_ir_roundtrip import build_corpus
from dev.harness.eval import _BACKEND_NAME, bevaluate


def _compiled(sign):
    src = f'''type Sign = | Pos | Neg
type SFP = | MkSFP Sign Nat
let cc : SFP = MkSFP {sign} 7
let getn : SFP → Nat = λ s → match s {{ | MkSFP _ n → n }}
let gg : Nat → Nat = λ x → getn cc
let hh : Nat → Nat = λ x → match (getn cc) {{ | 0 → gg x | _ → gg x }}
let forced_first : Nat = hh 0
let alone : Nat = gg 0
'''
    return build_corpus([('Test', src)])[-1].compiled


_LEGACY_FAULT = pytest.mark.xfail(
    _BACKEND_NAME == 'legacy', strict=True,
    reason='the legacy evaluator normalises law bodies as values, the same '
           'fault by another route (AUDIT.md D17)')


@pytest.mark.parametrize('sign', ['Pos', 'Neg'])
@pytest.mark.parametrize('name', ['alone',
                                  pytest.param('forced_first', marks=_LEGACY_FAULT)])
def test_constant_read_after_another_law_forced_it(sign, name):
    old = sys.getrecursionlimit()
    sys.setrecursionlimit(max(old, 20000))
    try:
        assert bevaluate(_compiled(sign)[f'Test.{name}']) == 7
    finally:
        sys.setrecursionlimit(old)
