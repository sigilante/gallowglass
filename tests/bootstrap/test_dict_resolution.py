"""Dictionary resolution by type (#133).

Which dictionary a constrained function or a class method receives is a
fact about types: the instantiation of the callee's type variables at that
use. These tests pin the cases the old heuristics got wrong (one
dictionary per class, every instance chosen from the type of the first
argument, no dictionaries for a constrained instance's own context) and
the cases they got right, which must keep their PLAN.

Every program here type-checks: the build is the one `bootstrap.build`
runs, and each test asserts the typecheck passed.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..'))

import pytest

from bootstrap.glass_ir_roundtrip import build_corpus, prelude_sources
from dev.harness.eval import bevaluate as evaluate, apply


CLASSES = '''\
type Flag = | Off | On
class Size a {
  size : a → Nat
}
class Weight a {
  weight : a → Nat
}
instance Size Nat {
  size = λ n → 1
}
instance Size Flag {
  size = λ f → 2
}
instance Weight Nat {
  weight = λ n → 10
}
instance Weight Flag {
  weight = λ f → 20
}
'''


def build(src, prelude=False, module='Test'):
    """Compile `src` as module `module` (after the prelude, if asked) and
    return its compiled values.  Fails if any module did not type-check."""
    sources = (prelude_sources() if prelude else []) + [(module, src)]
    corpus = build_corpus(sources)
    for mb in corpus:
        assert mb.type_env is not None, f'{mb.module} did not type-check'
    return corpus[-1].compiled


def value(src, name, prelude=False):
    return evaluate(build(src, prelude)[f'Test.{name}'])


# ---------------------------------------------------------------------------
# What the heuristics got wrong
# ---------------------------------------------------------------------------

@pytest.mark.xfail(strict=True, reason="#133: heuristic dictionary choice")
def test_two_constraints_on_one_class_get_two_dictionaries():
    src = CLASSES + '''\
let second : ∀ a b. Size a => Size b => a → b → Nat = λ x y → size y
let t1 : Nat = second 0 On
let t2 : Nat = second On 0
'''
    assert value(src, 't1') == 2
    assert value(src, 't2') == 1


@pytest.mark.xfail(strict=True, reason="#133: heuristic dictionary choice")
def test_constraints_on_different_variables_take_their_own_instances():
    src = CLASSES + '''\
let w2 : ∀ a b. Size a => Weight b => a → b → Nat = λ x y → weight y
let tt : Nat = w2 0 On
'''
    assert value(src, 'tt') == 20


@pytest.mark.xfail(strict=True, reason="#133: heuristic dictionary choice")
def test_constrained_variable_need_not_be_the_first_argument():
    src = CLASSES + '''\
let sz2 : ∀ a. Size a => Nat → a → Nat = λ n x → size x
let tt : Nat = sz2 0 On
'''
    assert value(src, 'tt') == 2


@pytest.mark.xfail(strict=True, reason="#133: heuristic dictionary choice")
def test_constrained_function_passes_its_dictionaries_on():
    src = CLASSES + '''\
let second : ∀ a b. Size a => Size b => a → b → Nat = λ x y → size y
let outer : ∀ a b. Size a => Size b => a → b → Nat = λ x y → second x y
let tt : Nat = outer 0 On
'''
    assert value(src, 'tt') == 2


@pytest.mark.xfail(strict=True, reason="#133: heuristic dictionary choice")
def test_constrained_instance_receives_its_context():
    src = '''\
use Core.Nat unqualified { Eq, eq }
use Core.List unqualified { List, Nil, Cons }
let same : ∀ a. Eq a => a → a → Bool = λ x y → eq x y
let t1 : Bool = same (Cons 1 Nil) (Cons 1 Nil)
let t2 : Bool = same (Cons 1 Nil) (Cons 2 Nil)
'''
    assert value(src, 't1', prelude=True) == 1
    assert value(src, 't2', prelude=True) == 0


@pytest.mark.xfail(strict=True, reason="#133: heuristic dictionary choice")
def test_single_constraint_passed_on():
    src = CLASSES + '''\
let m1 : ∀ a. Size a => a → Nat = λ x → size x
let m2 : ∀ a. Size a => a → Nat = λ x → m1 x
let tt : Nat = m2 On
'''
    assert value(src, 'tt') == 2


# ---------------------------------------------------------------------------
# What they got right, and must keep
# ---------------------------------------------------------------------------

def test_single_constraint_call():
    src = CLASSES + '''\
let measure : ∀ a. Size a => a → Nat = λ x → size x
let t1 : Nat = measure 0
let t2 : Nat = measure On
'''
    assert value(src, 't1') == 1
    assert value(src, 't2') == 2


SUPER = '''\
class Eqn a {
  eqn : a → a → Nat
}
class Eqn a => Ordn a {
  ltn : a → a → Nat
}
instance Eqn Nat {
  eqn = λ x y → 7
}
instance Ordn Nat {
  ltn = λ x y → 8
}
'''


def test_superclass_beside_its_subclass_is_one_dictionary():
    src = SUPER + '''\
let le : ∀ a. Ordn a => Eqn a => a → a → Nat = λ x y → eqn x y
let tt : Nat = le 3 4
'''
    compiled = build(src)
    # One Eqn method, one Ordn method, two arguments.
    assert compiled['Test.le'].arity == 4
    assert evaluate(compiled['Test.tt']) == 7


def test_constrained_instance_inside_constrained_function():
    src = '''\
use Core.Nat unqualified { Eq, eq }
let same : ∀ a. Eq a => a → a → Bool = λ x y → eq x y
let tt : Bool = same 4 4
'''
    assert value(src, 'tt', prelude=True) == 1
