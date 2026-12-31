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

def test_two_constraints_on_one_class_get_two_dictionaries():
    src = CLASSES + '''\
let second : ∀ a b. Size a => Size b => a → b → Nat = λ x y → size y
let t1 : Nat = second 0 On
let t2 : Nat = second On 0
'''
    assert value(src, 't1') == 2
    assert value(src, 't2') == 1


def test_constraints_on_different_variables_take_their_own_instances():
    src = CLASSES + '''\
let w2 : ∀ a b. Size a => Weight b => a → b → Nat = λ x y → weight y
let tt : Nat = w2 0 On
'''
    assert value(src, 'tt') == 20


def test_constrained_variable_need_not_be_the_first_argument():
    src = CLASSES + '''\
let sz2 : ∀ a. Size a => Nat → a → Nat = λ n x → size x
let tt : Nat = sz2 0 On
'''
    assert value(src, 'tt') == 2


def test_constrained_function_passes_its_dictionaries_on():
    src = CLASSES + '''\
let second : ∀ a b. Size a => Size b => a → b → Nat = λ x y → size y
let outer : ∀ a b. Size a => Size b => a → b → Nat = λ x y → second x y
let tt : Nat = outer 0 On
'''
    assert value(src, 'tt') == 2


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


# ---------------------------------------------------------------------------
# What evidence makes possible, and what it refuses
# ---------------------------------------------------------------------------

def test_method_at_a_concrete_type_inside_a_constrained_function():
    # `size 0` is Size Nat whatever `a` is; the old binding by method name
    # gave it the `Size a` dictionary.
    src = CLASSES + '''\
let fixed : ∀ a. Size a => a → Nat = λ x → size 0
let tt : Nat = fixed On
'''
    assert value(src, 'tt') == 1


def test_method_at_a_concrete_type_outside_any_constraint():
    src = CLASSES + '''\
let tt : Nat = size On
'''
    assert value(src, 'tt') == 2


def test_constrained_function_passed_as_a_value():
    src = CLASSES + '''\
let measure : ∀ a. Size a => a → Nat = λ x → size x
let at_on : (Flag → Nat) → Nat = λ f → f On
let tt : Nat = at_on measure
'''
    assert value(src, 'tt') == 2


def test_constrained_function_from_another_module():
    lib = CLASSES + '''\
let measure : ∀ a. Size a => a → Nat = λ x → size x
'''
    user = '''\
use Lib unqualified { Flag, On, Off, measure }
let tt : Nat = measure On
'''
    corpus = build_corpus([('Lib', lib), ('Test', user)])
    assert all(mb.type_env is not None for mb in corpus)
    assert evaluate(corpus[-1].compiled['Test.tt']) == 2


def test_method_sharing_a_name_with_a_top_level_function():
    # The Core.Nat idiom (`class Add a { add }` beside `let add`, #128):
    # inside a function constrained by the class the name is the method.
    src = '''\
type Flag = | Off | On
let bump : Nat → Nat = λ n → 7
class Bump a {
  bump : a → Nat
}
instance Bump Nat {
  bump = bump
}
instance Bump Flag {
  bump = λ f → 9
}
let via : ∀ a. Bump a => a → Nat = λ x → bump x
let t1 : Nat = via 0
let t2 : Nat = via On
'''
    assert value(src, 't1') == 7
    assert value(src, 't2') == 9


def test_class_default_calling_a_constrained_function():
    src = CLASSES + '''\
let measure : ∀ a. Size a => a → Nat = λ x → size x
class Q a {
  base : a → Nat
  extra : a → Nat
    = λ x → measure On
}
instance Q Nat {
  base = λ x → x
}
'''
    compiled = build(src)
    assert evaluate(apply(compiled['Test.inst_Q_Nat_extra'], 5)) == 2


def test_prelude_result_needs_both_type_arguments_fixed():
    # Eq (Result a b) takes Eq a and Eq b; `Ok 1` leaves b open, so the
    # program must fix it (it used to borrow a's dictionary).
    from bootstrap.codegen import CodegenError
    src = '''\
use Core.Nat unqualified { Eq, eq }
use Core.Result unqualified { Result, Ok, Err }
let same : ∀ a. Eq a => a → a → Bool = λ x y → eq x y
let o1 : Result Nat Nat = Ok 1
let o2 : Result Nat Nat = Ok 2
let t1 : Bool = same o1 o1
let t2 : Bool = same o1 o2
'''
    assert value(src, 't1', prelude=True) == 1
    assert value(src, 't2', prelude=True) == 0
    open_b = src.replace('let t2 : Bool = same o1 o2', 'let t3 : Bool = same (Ok 1) (Ok 1)')
    with pytest.raises(CodegenError, match='cannot tell which Eq instance'):
        build(open_b, prelude=True)


def _typecheck(src):
    from bootstrap.lexer import lex
    from bootstrap.parser import parse
    from bootstrap.scope import resolve
    from bootstrap.typecheck import typecheck_with_evidence
    resolved, env = resolve(parse(lex(src, '<t>'), '<t>'), 'Test', {}, '<t>')
    return typecheck_with_evidence(resolved, env, 'Test', '<t>')


def test_a_constrained_variable_the_body_fixes_is_a_type_error():
    from bootstrap.typecheck import TypecheckError
    src = CLASSES + '''\
let bad : ∀ a. Size a => a → Nat = λ x → match x { | On → 1 | Off → 0 }
'''
    with pytest.raises(TypecheckError, match="'a' of 'bad' is not polymorphic"):
        _typecheck(src)


def test_constrained_variables_the_body_equates_are_a_type_error():
    from bootstrap.typecheck import TypecheckError
    src = CLASSES + '''\
let both : ∀ c. c → c → Nat = λ p q → 0
let bad : ∀ a b. Size a => Size b => a → b → Nat = λ x y → both x y
'''
    with pytest.raises(TypecheckError, match="'a' and 'b' of 'bad' are not independent"):
        _typecheck(src)


def test_ill_typed_constrained_code_reports_the_type_error():
    from bootstrap.codegen import CodegenError
    src = CLASSES + '''\
let measure : ∀ a. Size a => a → Nat = λ x → size x
let oops : Nat = measure 0 0
'''
    with pytest.raises(CodegenError, match="'Test.measure' needs dictionary "
                       "evidence .* type error: cannot unify"):
        build_corpus([('Test', src)])


def test_instance_context_over_two_variables_needs_an_applied_head():
    from bootstrap.codegen import CodegenError
    src = CLASSES + '''\
type Two a b = | MkTwo a b
instance Size a, Weight b => Size Two {
  size = λ t → 0
}
'''
    with pytest.raises(CodegenError, match=r'needs a head that names them, '
                       r'as in Size \(Two a b\)'):
        build(src)


# ---------------------------------------------------------------------------
# Instance contexts over several type variables (an applied head)
# ---------------------------------------------------------------------------

TWO = CLASSES + '''\
type Two a b = | Lft a | Rgt b
let v1 : Two Nat Flag = Lft 0
let v2 : Two Nat Flag = Rgt On
let v3 : Two Flag Nat = Lft On
let v4 : Two Flag Nat = Rgt 0
'''


def test_two_variable_context_takes_each_argument_its_own_dictionary():
    src = TWO + '''\
instance Size a, Weight b => Size (Two a b) {
  size = λ t → match t { | Lft x → size x | Rgt y → weight y }
}
let t1 : Nat = size v1
let t2 : Nat = size v2
let t3 : Nat = size v3
let t4 : Nat = size v4
'''
    assert [value(src, t) for t in ['t1', 't2', 't3', 't4']] == [1, 20, 2, 10]


def test_two_variable_context_on_one_class():
    # Size a and Size b are two dictionaries of one class.
    src = TWO + '''\
instance Size a, Size b => Weight (Two a b) {
  weight = λ t → match t { | Lft x → size x | Rgt y → size y }
}
let t1 : Nat = weight v1
let t2 : Nat = weight v2
let t3 : Nat = weight v3
let t4 : Nat = weight v4
'''
    assert [value(src, t) for t in ['t1', 't2', 't3', 't4']] == [1, 2, 2, 1]


def test_two_variable_context_from_a_constrained_function():
    src = TWO + '''\
instance Size a, Weight b => Size (Two a b) {
  size = λ t → match t { | Lft x → size x | Rgt y → weight y }
}
let gen : ∀ a b. Size a => Weight b => Two a b → Nat = λ t → size t
let t2 : Nat = gen v2
let t4 : Nat = gen v4
'''
    assert [value(src, t) for t in ['t2', 't4']] == [20, 10]


def test_two_variable_context_with_superclasses():
    # Big a, Big b expands to Size a, Size b, Big a, Big b.
    src = TWO + '''\
class Size a => Big a {
  big : a → Nat
}
instance Big Nat {
  big = λ n → 100
}
instance Big Flag {
  big = λ f → 200
}
instance Big a, Big b => Size (Two a b) {
  size = λ t → match t { | Lft x → size x | Rgt y → big y }
}
let t1 : Nat = size v1
let t2 : Nat = size v2
let t3 : Nat = size v3
let t4 : Nat = size v4
'''
    assert [value(src, t) for t in ['t1', 't2', 't3', 't4']] == [1, 200, 2, 100]


def test_two_variable_context_used_from_another_module():
    lib = TWO + '''\
instance Size a, Weight b => Size (Two a b) {
  size = λ t → match t { | Lft x → size x | Rgt y → weight y }
}
'''
    user = '''use Lib unqualified { Size, size, Two, Lft, Rgt, Flag, On, Off }
let w1 : Two Flag Nat = Rgt 0
let w2 : Two Nat Flag = Rgt On
let t1 : Nat = size w1
let t2 : Nat = size w2
'''
    corpus = build_corpus([('Lib', lib), ('User', user)])
    assert all(mb.type_env is not None for mb in corpus)
    got = [evaluate(corpus[-1].compiled[f'User.{t}']) for t in ['t1', 't2']]
    assert got == [10, 20]


def test_two_variable_context_at_an_unfixed_argument_is_refused():
    from bootstrap.codegen import CodegenError
    src = TWO + '''\
instance Size a, Weight b => Size (Two a b) {
  size = λ t → match t { | Lft x → size x | Rgt y → weight y }
}
let tt : Nat = size (Lft 0)
'''
    with pytest.raises(CodegenError, match='cannot tell which Weight instance'):
        build(src)


def test_instance_body_fixing_a_head_variable_is_a_type_error():
    from bootstrap.typecheck import TypecheckError
    src = TWO + '''\
let only_nat : Nat → Nat = λ n → n
instance Size a, Weight b => Size (Two a b) {
  size = λ t → match t { | Lft x → only_nat x | Rgt y → weight y }
}
'''
    with pytest.raises(TypecheckError, match="type variable 'a' is not polymorphic"):
        _typecheck(src)


def test_instance_body_equating_head_variables_is_a_type_error():
    from bootstrap.typecheck import TypecheckError
    src = TWO + '''\
let both : ∀ c. c → c → Nat = λ p q → 0
instance Size a, Weight b => Size (Two a b) {
  size = λ t → match t {
    | Lft x → match t { | Rgt y → both x y | Lft _ → 0 }
    | Rgt y → 0
  }
}
'''
    with pytest.raises(TypecheckError, match="'a' and 'b' are not independent"):
        _typecheck(src)


def test_applied_head_use_at_an_unconstrained_variable_is_refused():
    # A one-variable context on an applied head: the use at b must not
    # borrow a's dictionary (it gave Size Nat for Rgt On).
    from bootstrap.codegen import CodegenError
    src = TWO + '''\
instance Size a => Size (Two a b) {
  size = λ t → match t { | Lft x → size x | Rgt y → size y }
}
'''
    with pytest.raises(CodegenError, match='needs Size b, which the instance '
                       'context does not give'):
        build(src)
    ok = src.replace('| Rgt y → size y', '| Rgt y → 7') + 'let t3 : Nat = size v3\n'
    assert value(ok, 't3') == 2


def test_context_variable_missing_from_the_head_is_a_type_error():
    from bootstrap.typecheck import TypecheckError
    src = TWO + '''\
instance Size a, Weight c => Size (Two a b) {
  size = λ t → 0
}
'''
    with pytest.raises(TypecheckError, match="constrains 'c', which its head"):
        _typecheck(src)


def test_applied_head_with_the_wrong_parameter_count_is_a_type_error():
    from bootstrap.typecheck import TypecheckError
    src = TWO + '''\
type Box a = | MkBox a
instance Size a => Size (Box a b) {
  size = λ t → 0
}
'''
    with pytest.raises(TypecheckError, match='takes 1 parameter'):
        _typecheck(src)


def test_instance_assuming_equal_type_arguments_refuses_unequal_ones():
    from bootstrap.codegen import CodegenError
    src = '''\
use Core.Nat unqualified { Eq, eq }
type Two a b = | Lft a | Rgt b
instance Eq a => Eq Two {
  eq = λ p q → match p { | Lft x → match q { | Lft y → eq x y | Rgt _ → False }
                       | Rgt x → match q { | Rgt y → eq x y | Lft _ → False } }
}
let same : ∀ a. Eq a => a → a → Bool = λ x y → eq x y
let vv : Two Nat Bool = Lft 1
let tt : Bool = same vv vv
'''
    with pytest.raises(CodegenError, match='assumes its type arguments are one type'):
        build(src, prelude=True)


def test_prelude_result_and_pair_take_a_dictionary_per_field():
    src = '''\
use Core.Nat unqualified { Eq, eq }
use Core.Text unqualified { Show, show, Debug, debug }
use Core.Result unqualified { Result, Ok, Err }
use Core.Pair unqualified { Pair, MkPair }
let r1 : Result Nat Text = Ok 1
let r2 : Result Nat Text = Err "x"
let r3 : Result Nat Text = Err "x"
let e1 : Bool = eq r1 r2
let e2 : Bool = eq r2 r3
let e3 : Bool = eq r1 r1
let pp : Pair Text Nat = MkPair "a" 1
let s1 : Text = show pp
let s2 : Text = show r2
let pb : Pair Nat Bool = MkPair 1 True
let s3 : Text = debug pb
'''
    from bootstrap.value_render import _decode_text
    from dev.harness.eval import register_prelude_jets
    corpus = build_corpus(prelude_sources() + [('Test', src)])
    assert all(mb.type_env is not None for mb in corpus)
    register_prelude_jets({k: v for mb in corpus for k, v in mb.compiled.items()})
    got = {n: evaluate(corpus[-1].compiled[f'Test.{n}'])
           for n in ['e1', 'e2', 'e3', 's1', 's2', 's3']}
    assert [got[n] for n in ['e1', 'e2', 'e3']] == [0, 1, 1]
    assert [_decode_text(got[n]) for n in ['s1', 's2', 's3']] == [
        '("a", 1)', 'Err("x")', 'MkPair 1 True']


def test_compile_program_alone_resolves_a_bare_method_call():
    # No constrained let in the module: compile_program still type-checks
    # it, because it declares a class (the path CLAUDE.md shows).
    from bootstrap.lexer import lex
    from bootstrap.parser import parse
    from bootstrap.scope import resolve
    from bootstrap.codegen import compile_program
    src = CLASSES + '''\
let tt : Nat = size On
'''
    resolved, _ = resolve(parse(lex(src, '<t>'), '<t>'), 'Test', {}, '<t>')
    assert evaluate(compile_program(resolved, 'Test')['Test.tt']) == 2


def test_a_default_that_does_not_check_quotes_its_type_error():
    from bootstrap.codegen import CodegenError
    src = CLASSES + '''\
let measure : ∀ a. Size a => a → Nat = λ x → size x
class Q a {
  base : a → Nat
  extra : a → Nat
    = λ x → measure On On
}
instance Q Nat {
  base = λ x → x
}
'''
    with pytest.raises(CodegenError, match='for the default of Test.extra: .*type error'):
        build(src)


# ---------------------------------------------------------------------------
# Cases a review found (Gnome)
# ---------------------------------------------------------------------------

BOX = CLASSES + 'type Box a = | MkBox a\n'


def test_method_at_a_fixed_type_inside_a_constrained_instance():
    # `size 0` is Size Nat, not the instance's `Size a` context.
    src = BOX + '''\
instance Size a => Size Box {
  size = λ bx → size 0
}
let tt : Nat = size (MkBox On)
'''
    assert value(src, 'tt') == 1


def test_same_named_types_in_two_modules_take_their_own_instances():
    lib = CLASSES + '''\
type Tee = | Ta
instance Size Tee {
  size = λ t → 5
}
let mk : Tee = Ta
'''
    user = '''\
use Lib unqualified { Size, size, Tee, mk }
type Tee = | Ub
instance Size Tee {
  size = λ t → 6
}
let t1 : Nat = size mk
let t2 : Nat = size Ub
'''
    corpus = build_corpus([('Lib', lib), ('Test', user)])
    assert evaluate(corpus[-1].compiled['Test.t1']) == 5
    assert evaluate(corpus[-1].compiled['Test.t2']) == 6


@pytest.mark.parametrize('arms', ['| Aa → 0 | Bb → 0 | Cc n → size xx',
                                  '| Aa → 0 | _ → size xx'])
def test_dictionary_used_in_a_field_or_wildcard_arm(arms):
    src = CLASSES + f'''\
type TT = | Aa | Bb | Cc Nat
let go : ∀ a. Size a => a → TT → Nat = λ xx tq → match tq {{ {arms} }}
let tt : Nat = go On (Cc 3)
'''
    assert value(src, 'tt') == 2


def test_constrained_code_matching_on_an_imported_type():
    src = '''\
use Core.Nat unqualified { Eq, eq }
use Core.Option unqualified { Option, Some, None }
let is : ∀ a. Eq a => a → Option a → Nat = λ x o → match o { | None → 0 | Some v → 1 }
let tt : Nat = is 3 (Some 3)
'''
    assert value(src, 'tt', prelude=True) == 1


def test_dictionary_passed_on_from_a_lifted_lambda():
    src = CLASSES + '''\
let measure : ∀ a. Size a => a → Nat = λ x → size x
let apf : (Nat → Nat) → Nat = λ f → f 0
let go : ∀ a. Size a => a → Nat = λ x → apf (λ n → measure x)
let tt : Nat = go On
'''
    assert value(src, 'tt') == 2


def test_recursive_constrained_function_passes_its_dictionary():
    src = CLASSES + '''\
let go : ∀ a. Size a => Nat → a → Nat = λ n x → match n { | 0 → size x | k → go k x }
let tt : Nat = go 3 On
'''
    assert value(src, 'tt') == 2


def test_constrained_mutual_recursion_is_refused():
    from bootstrap.codegen import CodegenError
    src = CLASSES + '''\
let ev : ∀ a. Size a => Nat → a → Nat = λ n x → match n { | 0 → size x | k → od k x }
let od : ∀ a. Size a => Nat → a → Nat = λ n x → match n { | 0 → 0 | k → ev k x }
'''
    with pytest.raises(CodegenError, match='constrained mutual recursion is not supported'):
        build(src)


def test_constrained_instance_recursing_at_its_own_type_is_refused():
    from bootstrap.codegen import CodegenError
    src = CLASSES + '''\
type Ls a = | Ni | Co a (Ls a)
instance Size a => Size Ls {
  size = λ xs → match xs { | Ni → 100 | Co h tl → size tl }
}
'''
    with pytest.raises(CodegenError, match='cannot yet call its own method'):
        build(src)


def test_superclass_method_at_the_instance_type_inside_an_instance():
    # Instance bodies are checked at the instance's type, so `eqq p q`
    # on boxes is Eqq Box, not the element's Eqq Nat.
    src = BOX + '''\
class Eqq a {
  eqq : a → a → Nat
}
class Eqq a => Ordd a {
  ltt : a → a → Nat
}
instance Eqq Nat {
  eqq = λ x y → 1
}
instance Ordd Nat {
  ltt = λ x y → 2
}
instance Eqq Box {
  eqq = λ x y → 9
}
instance Ordd a => Ordd Box {
  ltt = λ p q → eqq p q
}
let tt : Nat = ltt (MkBox 0) (MkBox 0)
'''
    assert value(src, 'tt') == 9


def test_same_named_classes_in_two_modules_keep_their_instances():
    lib = '''class Size a {
  size : a → Nat
}
instance Size Nat {
  size = λ n → %d
}
let %s : ∀ a. Size a => a → Nat = λ x → size x
'''
    user = '''use A unqualified { m1 }
use B unqualified { m2 }
let t1 : Nat = m1 0
let t2 : Nat = m2 0
'''
    corpus = build_corpus([('A', lib % (1, 'm1')), ('B', lib % (2, 'm2')),
                           ('Test', user)])
    assert evaluate(corpus[-1].compiled['Test.t1']) == 1
    assert evaluate(corpus[-1].compiled['Test.t2']) == 2
    own = (lib % (2, 'mm')) + '''use A unqualified { m1 }
let tt : Nat = m1 0
'''
    corpus = build_corpus([('A', lib % (1, 'm1')), ('Test', own)])
    assert evaluate(corpus[-1].compiled['Test.tt']) == 1


# ---------------------------------------------------------------------------
# Cases the pre-merge review found (Witchhunter)
# ---------------------------------------------------------------------------

_A = '''type Flag = | Off | On
class Size a {
  size : a → Nat
}
instance Size Nat {
  size = λ n → 1
}
'''
_B = 'type Flag = | Lo | Hi\n'
_D = '''use A unqualified { Size, size, Flag }
instance Size Flag {
  size = λ f → 2
}
'''
_E = '''use A unqualified { Size, size }
use B unqualified { Flag, Lo, Hi }
instance Size Flag {
  size = λ f → 33
}
'''
_C = '''use A unqualified { Size, size, On }
use B unqualified { Hi }
use D
use E
let t1 : Nat = size On
let t2 : Nat = size Hi
let ms : ∀ a. Size a => a → Nat = λ x → size x
let t3 : Nat = ms Hi
let t4 : Nat = ms On
'''


@pytest.mark.parametrize('order', [['D', 'E'], ['E', 'D']])
def test_orphan_instances_for_same_named_types(order):
    mods = {'D': _D, 'E': _E}
    corpus = build_corpus([('A', _A), ('B', _B)] + [(m, mods[m]) for m in order]
                          + [('C', _C)])
    got = {k: evaluate(corpus[-1].compiled[f'C.{k}']) for k in ['t1', 't2', 't3', 't4']}
    assert got == {'t1': 2, 't2': 33, 't3': 33, 't4': 2}


def test_orphan_instance_for_another_type_is_not_taken():
    from bootstrap.codegen import CodegenError
    user = '''use A unqualified { Size, size, On }
use E
let t1 : Nat = size On
'''
    with pytest.raises(CodegenError, match='no instance Size Flag'):
        build_corpus([('A', _A), ('B', _B), ('E', _E), ('C', user)])


def test_instance_of_a_user_class_for_an_imported_type():
    src = '''\
use Core.List unqualified { List, Nil, Cons }
use Core.Option unqualified { Option, Some, None }
class Size a {
  size : a → Nat
}
instance Size Nat {
  size = λ n → 1
}
instance Size List {
  size = λ l → match l { | Nil → 0 | Cons h t → 5 }
}
instance Size Option {
  size = λ o → match o { | None → 0 | Some v → 6 }
}
let ff : ∀ a. Size a => a → Nat = λ x → size x
let t1 : Nat = ff (Cons 1 Nil)
let t2 : Nat = ff 0
let t3 : Nat = ff (Some 1)
'''
    assert [value(src, t, prelude=True) for t in ['t1', 't2', 't3']] == [5, 1, 6]


def test_kernel_class_method_on_prelude_lists():
    # The kernel's prelude used to pin nullary constructors (AUDIT D15).
    from bootstrap.jupyter_kernel import GallowglassEvaluator
    ev = GallowglassEvaluator()
    for cell in ['use Core.List unqualified { List, Nil, Cons }',
                 'use Core.Nat unqualified { Eq, eq }']:
        assert ev.eval_cell(cell).error is None
    assert ev.eval_cell('match Nil { | Nil → 7 | Cons _ _ → 8 }').value_text == '7'
    assert ev.eval_cell('eq (Cons 1 Nil) (Cons 1 Nil)').value_text == 'True'
    assert ev.eval_cell('eq (Cons 1 Nil) (Cons 2 Nil)').value_text == 'False'


def test_orphan_instance_from_a_module_that_did_not_type_check():
    # Its head type is unknown, so it is not taken for another module's type.
    from bootstrap.codegen import CodegenError
    broken = _E + 'let broken : Nat = Lo 5\n'
    user = '''use A unqualified { Size, size, On }
use E
let t1 : Nat = size On
'''
    with pytest.raises(CodegenError, match='no instance Size Flag'):
        build_corpus([('A', _A), ('B', _B), ('E', broken), ('C', user)])


def test_unconstrained_applied_head_must_stay_polymorphic():
    from bootstrap.typecheck import TypecheckError
    src = CLASSES + '''\
let only_nat : Nat → Nat = λ n → n
type Box a = | MkBox a
instance Size (Box a) {
  size = λ b → match b { | MkBox x → only_nat x }
}
'''
    with pytest.raises(TypecheckError, match="type variable 'a' is not polymorphic"):
        _typecheck(src)


# ---------------------------------------------------------------------------
# Class defaults inside instances (a default's own-class method is the
# instance's own method at the instance's type)
# ---------------------------------------------------------------------------

TWICE = '''\
class Twice a {
  one : a → Nat
  again : a → Nat = λ x → one x
}
instance Twice Nat {
  one = λ n → 3
}
'''

TWO_TWICE = '''\
type Two a b = | Lft a | Rgt b
instance Twice a, Twice b => Twice (Two a b) {
  one = λ t → match t { | Lft x → one x | Rgt y → 7 }
}
let vv : Two Nat Nat = Rgt 0
let vl : Two Nat Nat = Lft 0
let ra : Nat = again vv
let rl : Nat = again vl
'''


def test_default_in_a_two_variable_instance():
    assert [value(TWICE + TWO_TWICE, n) for n in ['ra', 'rl']] == [7, 3]


def test_default_in_a_two_variable_instance_of_an_imported_class():
    user = 'use Cc unqualified { Twice, one, again }\n' + TWO_TWICE
    corpus = build_corpus([('Cc', TWICE), ('Test', user)])
    assert all(mb.type_env is not None for mb in corpus)
    assert [evaluate(corpus[-1].compiled[f'Test.{n}']) for n in ['ra', 'rl']] == [7, 3]


def test_default_in_a_one_variable_instance():
    src = TWICE + '''\
type Box a = | MkBox a
instance Twice a => Twice Box {
  one = λ b → match b { | MkBox x → 7 }
}
let bb : Box Nat = MkBox 0
let rb : Nat = again bb
'''
    assert value(src, 'rb') == 7


def test_default_in_an_unconstrained_applied_head():
    src = TWICE + '''\
type Two a b = | Lft a | Rgt b
instance Twice (Two a b) {
  one = λ t → 7
}
let vv : Two Nat Nat = Rgt 0
let ra : Nat = again vv
'''
    assert value(src, 'ra') == 7


def test_prelude_neq_on_constrained_instances():
    # neq's default calls eq at the instance's own type; it used to take
    # the element's eq (Option, List) or the bare law (Result).
    src = '''use Core.Nat unqualified { Eq, eq, neq }
use Core.Option unqualified { Option, Some, None }
use Core.List unqualified { List, Nil, Cons }
use Core.Result unqualified { Result, Ok, Err }
let o1 : Option Nat = Some 1
let o2 : Option Nat = None
let l1 : List Nat = Cons 1 Nil
let l2 : List Nat = Cons 1 (Cons 2 Nil)
let r1 : Result Nat Nat = Ok 1
let r2 : Result Nat Nat = Err 1
let n1 : Bool = neq o1 o2
let n2 : Bool = neq o1 o1
let n3 : Bool = neq l1 l2
let n4 : Bool = neq l1 l1
let n5 : Bool = neq r1 r2
let n6 : Bool = neq r1 r1
'''
    got = [value(src, f'n{i}', prelude=True) for i in range(1, 7)]
    assert got == [1, 0, 1, 0, 1, 0]


TW = '''\
class Tw a {
  one : a → Nat
  again : a → Nat = λ x → one 0
}
instance Tw Nat {
  one = λ n → 3
}
type Box a = | MkBox a
instance Tw a => Tw Box {
  one = λ b → 7
}
let bb : Box Nat = MkBox 0
let rb : Nat = again bb
'''


def test_default_using_its_own_method_at_a_fixed_type():
    # `one 0` in the default is Tw Nat, not the instance's own method.
    assert value(TW, 'rb') == 3


def test_default_using_its_own_method_at_a_fixed_type_across_modules():
    cls, rest = TW.split('type Box a', 1)
    user = 'use Cc unqualified { Tw, one, again }\ntype Box a' + rest
    corpus = build_corpus([('Cc', cls), ('Test', user)])
    assert all(mb.type_env is not None for mb in corpus)
    assert evaluate(corpus[-1].compiled['Test.rb']) == 3


def test_default_without_evidence_in_a_constrained_instance_is_refused():
    from bootstrap.codegen import CodegenError
    bad = TW.replace('again : a → Nat = λ x → one 0',
                     'again : a → Nat = λ x → match True { | 0 → one x | _ → one x }')
    with pytest.raises(CodegenError, match="class default 'Test.again' calls "
                       "'Test.one', which needs dictionary evidence.*default of "
                       "Test.again"):
        build(bad)


@pytest.mark.parametrize('head', ['Two Nat Flag', 'Two a a', 'Two a Nat'])
def test_applied_head_at_particular_arguments_is_refused(head):
    from bootstrap.codegen import CodegenError
    src = TWO + f'''\
instance Size ({head}) {{
  size = λ t → 9
}}
'''
    with pytest.raises(CodegenError, match='an applied head must name distinct type variables'):
        build(src)


# ---------------------------------------------------------------------------
# Class defaults in an unconstrained instance (no by-name guess)
# ---------------------------------------------------------------------------

TWF = '''\
type Flag = | Off | On
class Tw a {
  one : a → Nat
  again : a → Nat = λ x → one 0
}
instance Tw Nat {
  one = λ n → 3
}
instance Tw Flag {
  one = λ b → 7
}
let rf : Nat = again On
'''


def test_default_at_a_fixed_type_in_an_unconstrained_instance():
    # `one 0` is Tw Nat, not the Flag instance's own method.
    assert value(TWF, 'rf') == 3


def test_default_at_a_fixed_type_in_an_unconstrained_instance_across_modules():
    cls, rest = TWF.split('instance Tw Flag', 1)
    user = ('use Cc unqualified { Flag, Off, On, Tw, one, again }\n'
            'instance Tw Flag' + rest)
    corpus = build_corpus([('Cc', cls.replace('let rf', '-- ')), ('Test', user)])
    assert all(mb.type_env is not None for mb in corpus)
    assert evaluate(corpus[-1].compiled['Test.rf']) == 3


def test_default_at_the_class_variable_in_an_unconstrained_instance():
    src = TWF.replace('λ x → one 0', 'λ x → one x')
    assert value(src, 'rf') == 7


def test_default_without_evidence_in_an_unconstrained_instance_is_refused():
    # The default does not type-check, so nothing says which `one` it
    # means; by name it would be Flag's (7), where `one 0` is Nat's (3).
    from bootstrap.codegen import CodegenError
    bad = TWF.replace('λ x → one 0',
                      'λ x → match True { | 0 → one 0 | _ → one 0 }')
    with pytest.raises(CodegenError, match="class default 'Test.again' calls "
                       "'Test.one', which needs dictionary evidence.*default of "
                       "Test.again"):
        build(bad)


# A class default's class variable is the instance's own type, so another
# class's method used there (a superclass's, or a constrained function's
# dictionary) is that class's instance at the instance's type.

UP = '''\
type Box a = | MkBox a
class Tw a {
  one : a → Nat
}
class Tw a => Up a {
  upp : a → Nat
  again : a → Nat = λ x → one x
}
'''
UP_INST = '''\
let k7 : ∀ a. a → Nat = λ b → 7
let k70 : ∀ a. a → Nat = λ b → 70
let k1 : ∀ a. a → Nat = λ b → 1
instance Tw Nat {
  one = k7
}
instance Tw a => Tw (Box a) {
  one = k70
}
instance Tw a => Up (Box a) {
  upp = k1
}
let res : Nat = again (MkBox 0)
'''


def test_default_calls_a_superclass_method_at_the_instance_type():
    # x : Box a, so `one x` is Tw (Box a) (70), not the context's Tw a (7).
    assert value(UP + UP_INST, 'res') == 70


def test_default_calls_a_superclass_method_at_the_instance_type_across_modules():
    user = 'use Cc unqualified { Box, MkBox, Tw, one, Up, upp, again }\n' + UP_INST
    corpus = build_corpus([('Cc', UP), ('Test', user)])
    assert all(mb.type_env is not None for mb in corpus)
    assert evaluate(corpus[-1].compiled['Test.res']) == 70


def test_default_calls_a_superclass_method_in_an_unconstrained_instance():
    src = UP + '''\
instance Tw Nat {
  one = λ n → 7
}
instance Up Nat {
  upp = λ n → 1
}
let res : Nat = again 0
'''
    assert value(src, 'res') == 7


GEN = CLASSES + '''\
let gen : ∀ a. Size a => a → Nat = λ x → size x
class Tw a {
  one : a → Nat
  viagen : a → Nat = λ x → gen x
  atnat : a → Nat = λ x → gen 0
}
instance Tw Flag {
  one = λ f → 5
}
let rg : Nat = viagen On
let rn : Nat = atnat On
'''


def test_default_calls_a_constrained_function():
    assert value(GEN, 'rg') == 2 and value(GEN, 'rn') == 1


def test_default_calls_a_constrained_function_across_modules():
    cls, rest = GEN.split('instance Tw Flag', 1)
    user = ('use Cc unqualified { Flag, Off, On, Size, size, Tw, one, viagen, atnat }\n'
            'instance Tw Flag' + rest)
    corpus = build_corpus([('Cc', cls), ('Test', user)])
    assert all(mb.type_env is not None for mb in corpus)
    got = corpus[-1].compiled
    assert evaluate(got['Test.rg']) == 2 and evaluate(got['Test.rn']) == 1


def test_default_from_a_checked_module_survives_a_type_error_elsewhere():
    # The class module's evidence for its default is carried over, so an
    # unrelated type error in the instancing module does not refuse it.
    cls = 'class Tw a {\n  one : a → Nat\n  again : a → Nat = λ x → one x\n}\n'
    user = ('use Cc unqualified { Tw, one, again }\n'
            'type F = | A | B\n'
            'instance Tw F {\n  one = λ b → 7\n}\n'
            'let bad : Nat = match True { | 0 → 1 | _ → 2 }\n'
            'let res : Nat = 5\n')
    corpus = build_corpus([('Cc', cls), ('Test', user)])
    assert corpus[-1].type_env is None
    assert evaluate(corpus[-1].compiled['Test.res']) == 5


# Second review (Gnome): the instance type is built from the head, not
# taken from the type checker (whose metas the instance's bodies solve);
# a default is as general as its type; carried evidence everywhere.

PIN = '''\
type Box a = | MkBox a
type Flag = | Off | On
class Tw a {
  one : a → Nat
}
instance Tw Nat {
  one = λ n → 7
}
instance Tw Flag {
  one = λ n → 9
}
instance Tw a => Tw (Box a) {
  one = λ b → match b { | MkBox v → one v }
}
class Tw a => Up a {
  upp : a → Nat
  again : a → Nat = λ x → one x
}
instance Tw a => Up Box {
  upp = λ b → match b { | MkBox v → match v { | 0 → 1 | _ → 2 } }
}
let res : Nat = again (MkBox On)
let resn : Nat = again (MkBox 0)
'''


def test_default_at_a_bare_head_whose_body_fixes_the_element():
    # upp's body matches the element against 0, solving the checker's
    # meta for it to Nat; the default must still take the context's Tw.
    assert value(PIN, 'res') == 9 and value(PIN, 'resn') == 7


TWOV = '''\
type Two a b = | MkTwo a b
class Size a {
  size : a → Nat
}
class Weight a {
  weight : a → Nat
}
instance Size Nat {
  size = λ n → 1
}
instance Weight Nat {
  weight = λ n → 100
}
class Size a => Up a {
  upp : a → Nat
  again : a → Nat = λ x → size x
}
instance Size a, Weight b => Size (Two a b) {
  size = λ p → match p { | MkTwo a b → match (size a) { | 0 → 0 | _ → weight b } }
}
instance Size a, Weight b => Up (Two a b) {
  upp = λ p → 0
}
let res : Nat = again (MkTwo 0 0)
'''


def test_default_at_a_two_variable_instance_type():
    assert value(TWOV, 'res') == 100


def test_prelude_superclass_defaults_on_a_user_type():
    src = '''use Core.Nat unqualified { Eq, eq, neq, Ord, lt, lte, gte, min, max }
type Box a = | MkBox a
instance Eq a => Eq (Box a) {
  eq = λ x y → match x { | MkBox a → match y { | MkBox b → eq a b } }
}
instance Ord a => Ord (Box a) {
  lt = λ x y → match x { | MkBox a → match y { | MkBox b → lt a b } }
}
class Ord a => Cl a {
  big : a → a → a = λ a b → match (lt a b) { | False → a | _ → b }
  same : a → a → Bool = λ a b → eq a b
  id_ : a → a
}
instance Ord a => Cl (Box a) {
  id_ = λ x → x
}
let r3 : Nat = match big (MkBox 3) (MkBox 2) { | MkBox v → v }
let r4 : Nat = match same (MkBox 3) (MkBox 3) { | True → 1 | False → 0 }
'''
    # Without jets: an earlier test registers the prelude's jets for the
    # whole process, and they evaluated the old miscompile to the right
    # answer (Witchhunter).
    from dev.harness.eval import evaluate_without_jets
    got = build(src, prelude=True)
    assert evaluate_without_jets(got['Test.r3']) == 3
    assert evaluate_without_jets(got['Test.r4']) == 1


def test_prelude_show_in_a_default_at_option():
    from bootstrap.value_render import _decode_text
    from dev.harness.eval import register_prelude_jets
    src = '''use Core.Text unqualified { Show, show }
use Core.Option unqualified { Option, Some, None }
class Show a => Lab a {
  lab : a → Text = λ x → show x
  tag : a → Nat
}
instance Show a => Lab (Option a) {
  tag = λ x → 1
}
let res : Text = lab (Some 1)
'''
    corpus = build_corpus(prelude_sources() + [('Test', src)])
    assert all(mb.type_env is not None for mb in corpus)
    register_prelude_jets({k: v for mb in corpus for k, v in mb.compiled.items()})
    assert _decode_text(evaluate(corpus[-1].compiled['Test.res'])) == 'Some(1)'


def test_default_less_general_than_its_type_is_refused():
    from bootstrap.codegen import CodegenError
    src = '''type Box a = | MkBox a
class Tw a {
  one : a → Nat
}
let same : ∀ c. c → c → Nat = λ a b → 0
class Tw a => Up a {
  upp : a → Nat
  again : ∀ b. a → b → Nat = λ x y → match (same x y) { | _ → one y }
}
instance Tw Nat {
  one = λ n → 7
}
instance Tw a => Tw (Box a) {
  one = λ n → 70
}
instance Tw a => Up (Box a) {
  upp = λ n → 1
}
let res : Nat = again (MkBox 0) 5
'''
    with pytest.raises(CodegenError, match='less general than its type'):
        build(src)


def test_default_method_at_an_unconstrained_variable_is_refused():
    from bootstrap.codegen import CodegenError
    src = '''type Box a = | MkBox a
class Tw a {
  one : a → Nat
}
class Tw a => Up a {
  upp : a → Nat
  again : ∀ b. a → b → Nat = λ x y → one y
}
instance Tw Nat {
  one = λ n → 7
}
instance Tw a => Tw (Box a) {
  one = λ n → 70
}
instance Tw a => Up (Box a) {
  upp = λ n → 1
}
let res : Nat = again (MkBox 0) 5
'''
    with pytest.raises(CodegenError, match='at a type variable other than the class variable'):
        build(src)


def test_constrained_function_as_a_value_in_a_default_without_own_evidence():
    # The instancing module has a type error; the class module's evidence
    # still gives `gen` its dictionary (it was an unapplied law).
    cls = '''class Size a {
  size : a → Nat
}
instance Size Nat {
  size = λ n → 1
}
let gen : ∀ a. Size a => a → Nat = λ x → size x
let ap : ∀ a. (a → Nat) → a → Nat = λ f x → f x
class Tw a {
  one : a → Nat
  asval : a → Nat = λ x → ap gen 0
}
'''
    user = '''use Cc unqualified { Size, size, Tw, one, asval }
type F = | FA
instance Tw F {
  one = λ b → 7
}
let bad : Nat = match True { | 0 → 1 | _ → 2 }
'''
    corpus = build_corpus([('Cc', cls), ('Test', user)])
    assert corpus[-1].type_env is None
    assert evaluate(apply(corpus[-1].compiled['Test.inst_Tw_F_asval'], 0)) == 1


def test_default_round_trips_through_glass_ir_across_modules():
    from bootstrap.glass_ir_roundtrip import roundtrip_module
    cls = '''class Size a {
  size : a → Nat
}
instance Size Nat {
  size = λ n → 1
}
let gen : ∀ a. Size a => a → Nat = λ x → size x
class Tw a {
  one : a → Nat
  atnat : a → Nat = λ x → gen 0
}
'''
    user = ('use Cc unqualified { Size, size, Tw, one, atnat }\n'
            'type F = | FA\ninstance Tw F {\n  one = λ b → 7\n}\n')
    corpus = build_corpus([('Cc', cls), ('Test', user)])
    r = roundtrip_module(corpus[-1])
    assert r.ok, (r.error, r.plan_differences)


def test_a_default_that_does_not_check_quotes_its_error_across_modules():
    # Cc type-checks as a module; only its default does not.  The instance
    # in Test is refused with the default's own type error, not a guess
    # at why Cc passed on no evidence.
    from bootstrap.codegen import CodegenError
    cls = ('class Tw a {\n  one : a → Nat\n'
           '  again : a → Nat = λ x → match True { | 0 → one x | _ → one x }\n}\n')
    user = ('use Cc unqualified { Tw, one, again }\ntype F = | A\n'
            'instance Tw F {\n  one = λ b → 7\n}\n')
    with pytest.raises(CodegenError, match="default of Cc.again: .*type error"):
        build_corpus([('Cc', cls), ('Test', user)])


def test_default_matching_bool_against_zero_is_now_refused():
    # A trade-off, not a fix: this ill-typed default (the prelude's style
    # before #133) compiled to the right answer by name at the class
    # variable; with no evidence it is now refused, with its type error.
    from bootstrap.codegen import CodegenError
    src = """type F = | A | B
class Eq2 a {
  eq2 : a → a → Bool
  neq2 : a → a → Bool = λ x y → match (eq2 x y) { | 0 → True | _ → False }
}
instance Eq2 F {
  eq2 = λ x y → True
}
let r1 : Bool = neq2 A B
"""
    with pytest.raises(CodegenError, match="default of Test.neq2: .*type error"):
        build(src)


def test_method_level_constraint_is_refused():
    # `Tw b` on ox's own type: no dictionary for it is ever passed, and an
    # instance body's `one y` took the instance's own method (7 for 3).
    from bootstrap.codegen import CodegenError
    src = """type F = | A | B
class Tw a {
  one : a → Nat
  ox : ∀ b. Tw b => a → b → Nat
}
instance Tw Nat {
  one = (λ b → 3)
  ox = (λ x y → 0)
}
instance Tw F {
  one = (λ b → 7)
  ox = λ x y → one y
}
let res : Nat = ox A 0
"""
    with pytest.raises(CodegenError, match="constraint in a method's own type is not supported"):
        build(src)


def test_unused_method_level_constraint_is_refused():
    # Compiled correctly before (nothing uses ox); refused now with the
    # class, as the docs say.
    from bootstrap.codegen import CodegenError
    src = """class Tw a {
  one : a → Nat
  ox : ∀ b. Tw b => a → b → Nat
}
let res : Nat = 1
"""
    with pytest.raises(CodegenError, match="constraint in a method's own type is not supported"):
        build(src)
