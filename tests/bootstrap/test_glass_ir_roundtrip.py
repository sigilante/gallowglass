"""
The Glass IR round trip (spec/01-glass-ir.md §6), on the core prelude and
the Phase G3 fixtures, under both PLAN dialects:

* whole modules: render, parse in Glass IR mode, recompile, compare PLAN;
* fragments: each definition with its pin namespace and supporting
  declarations, recompiled from the text and the pin store alone, with
  pin labels, proof statuses and types checked as well.

The mutation tests are the evidence that the check can fail: each edits a
fragment (or breaks the renderer) the way a lying renderer would, and the
round trip must reject it.
"""

from __future__ import annotations

import re
import sys

import pytest

sys.setrecursionlimit(20000)

from bootstrap import target
from bootstrap.target_v1 import V1
from bootstrap.parser import ParseError
from bootstrap.glass_ir_parse import parse_glass_ir, is_glass_ir
from bootstrap.glass_ir_roundtrip import (
    build_corpus, prelude_sources, g3_fixtures, roundtrip_module)
from bootstrap.glass_ir_fragment import (
    PinStore, FragmentRenderer, Fragment, check_fragment, count_tokens,
    split_parts, join_parts)
from bootstrap.glass_ir_elab import ElaborationError
from bootstrap import glass_ir_text


DIALECTS = ['reaver', 'v1']


def _using(dialect):
    """The dialect explicitly, so GALLOWGLASS_BACKEND does not change what
    the `reaver` cases run."""
    return target.using(V1 if dialect == 'v1' else target.REAVER)


# Slots the prelude and the G3 fixtures barely exercise: contracts (they
# have none), an effect, a class with instances, a multi-field type.
REVIEW = '''external mod Reaver.BPLAN {
  eq : Nat → Nat → Nat
}
type Shape =
  | Dot
  | Box Nat
  | Pair Nat Shape
eff Counter {
  tick : Nat → Nat
}
class Measure a {
  size : a → Nat
}
instance Measure Nat {
  size = λ n → n
}
let area : Shape → Nat
  | pre Proven (1 > 0)
  | post Deferred(NoSolver) (((2 + 3) * 4) ≥ 1)
  | post Deferred(NoSolver) (5 ≠ 6)
  = λ s → match s { | Dot → 0 | Box n → n | Pair n t → n }
let comp = xx ← tick 1 in tick xx
let measure : ∀ a. Measure a => a → Nat = λ x → size x
let measured : Nat = measure 3
'''


def _corpora():
    return ([('prelude', build_corpus(prelude_sources())),
             ('review', build_corpus([('Compiler', REVIEW)]))] +
            [(name, build_corpus([('Compiler', src)])) for name, src in g3_fixtures()])


def _store(corpus):
    return PinStore({k: v for mb in corpus for k, v in mb.compiled.items()})


# ---------------------------------------------------------------------------
# The round trip on the corpus
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('dialect', DIALECTS)
def test_modules_round_trip(dialect):
    with _using(dialect):
        failures, n = [], 0
        for label, corpus in _corpora():
            for mb in corpus:
                rt = roundtrip_module(mb)
                n += 1
                if not rt.ok:
                    failures.append(f'{label}/{mb.module}: '
                                    f'{rt.error or rt.plan_differences or rt.slot_difference}')
        assert n == 8 + 1 + 37
        assert not failures, failures


@pytest.mark.parametrize('dialect', DIALECTS)
def test_fragments_round_trip(dialect):
    with _using(dialect):
        failures, n, unhashable = [], 0, []
        for label, corpus in _corpora():
            store = _store(corpus)
            unhashable += [f'{label}/{fq}' for fq in store.unhashable]
            fr = FragmentRenderer(corpus, store)
            for mb in corpus:
                for focus, decls in fr.units(mb):
                    frag = fr.render(mb, focus, decls)
                    assert not frag.stub
                    chk = check_fragment(frag, mb, store)
                    n += 1
                    if not chk.ok:
                        failures.append(f'{focus}: {chk.error} {chk.plan_differences} '
                                        f'{chk.pin_errors}')
        assert n >= 190
        assert not failures, failures
        # Only the one binding with no normal form lacks a v1 PinId (spec §3.4).
        assert unhashable == ([] if dialect == 'reaver' else
                              ['test_nat_dispatch_first_tag_positive/Compiler.main'])


@pytest.mark.parametrize('dialect', DIALECTS)
@pytest.mark.parametrize('budget', [120, 60])
def test_budget_is_enforced(dialect, budget):
    """A small budget forces pin elision (pin#h references), then body
    splitting into parts; a stub is left only when one line alone exceeds
    the budget.  No part exceeds its budget, and every elided or split
    fragment still round-trips."""
    with _using(dialect):
        corpus = build_corpus(prelude_sources())
        store = _store(corpus)
        fr = FragmentRenderer(corpus, store, budget=budget)
        elided = split = stubs = 0
        for mb in corpus:
            for focus, decls in fr.units(mb):
                frag = fr.render(mb, focus, decls)
                for part in frag.parts or [frag.text]:
                    assert count_tokens(part) <= budget, focus
                elided += frag.elided and not frag.stub
                split += bool(frag.parts)
                stubs += frag.stub
                if frag.stub:
                    assert 'definition too large' in frag.text
                else:
                    assert check_fragment(frag, mb, store).ok, focus
                if frag.parts:
                    n = len(frag.parts)
                    assert all(f'-- Part: {i + 1} of {n}' in p
                               for i, p in enumerate(frag.parts))
        assert elided > 0 and split > 0
        if budget == 120:
            assert stubs == 0


# ---------------------------------------------------------------------------
# What the text shows
# ---------------------------------------------------------------------------

TWO_INSTANCES = '''class MyEq a {
  myeq : a → a → Nat
}
instance MyEq Nat {
  myeq = λ x y → 1
}
instance MyEq Bool {
  myeq = λ x y → 2
}
let same : ∀ a. MyEq a => a → a → Nat
  = λ x y → myeq x y
let main : Nat = same 7 7
'''

CONTRACT = '''let inc : Nat → Nat
  | pre Proven (1 > 0)
  = λ x → x
'''


def _fragments(src):
    corpus = build_corpus([('Compiler', src)])
    store = _store(corpus)
    fr = FragmentRenderer(corpus, store)
    mb = corpus[0]
    frags = {f: fr.render(mb, f, d) for f, d in fr.units(mb)}
    return mb, store, frags


def test_dictionaries_are_explicit():
    mb, store, frags = _fragments(TWO_INSTANCES)
    same = frags['Compiler.same'].text
    assert '(my_eq_a : Compiler.MyEq a) → a → a → Nat' in same
    assert 'λ my_eq_a x y → my_eq_a.myeq x y' in same
    assert '=>' not in same.split('let Compiler.same')[1]
    main = frags['Compiler.main'].text
    assert 'Compiler.same [Compiler.inst_MyEq_Nat] 7 7' in main
    assert '@![pin#' in main and 'Compiler.inst_MyEq_Nat_myeq' in main


def test_instance_heads_and_class_members_render():
    corpus = build_corpus(prelude_sources())
    store = _store(corpus)
    fr = FragmentRenderer(corpus, store)
    mb = next(m for m in corpus if m.module == 'Core.List')
    frag = fr.render(mb, 'Core.List.inst_Eq_List',
                     dict(fr.units(mb))['Core.List.inst_Eq_List'])
    assert 'instance (eq_a : Core.Nat.Eq a) => Core.Nat.Eq Core.List.List {' in frag.text
    assert 'eq = (λ xs ys → Core.List.list_eq_go eq_a.eq xs ys)' in frag.text
    assert '  eq : a → a → Bool' in frag.text          # class member with its type
    assert 'TyCon(' not in frag.text and 'QualName(' not in frag.text
    # the legacy display renderer is fixed too
    from bootstrap.glass_ir import render_decl
    inst = next(d for d in mb.resolved.decls if type(d).__name__ == 'DeclInst')
    text = render_decl(inst, 'Core.List')
    assert 'TyCon(' not in text and text.startswith('instance ')


def test_proof_status_is_the_computed_one():
    mb, store, frags = _fragments(CONTRACT)
    text = frags['Compiler.inc'].text
    assert '| pre Deferred(NoSolver) (1 > 0)' in text
    assert 'Proven' not in text
    assert check_fragment(frags['Compiler.inc'], mb, store).ok


# ---------------------------------------------------------------------------
# Mutations: a lying fragment must fail the round trip
# ---------------------------------------------------------------------------

def _rejects(frag, mb, store, old, new):
    assert old in frag.text, old
    bad = Fragment(frag.focus, frag.module, frag.text.replace(old, new, 1), frag.values)
    chk = check_fragment(bad, mb, store)
    assert not chk.ok, f'mutation survived: {old!r} -> {new!r}'
    return chk


@pytest.mark.parametrize('dialect', DIALECTS)
def test_dropped_dictionary_is_rejected(dialect):
    with _using(dialect):
        mb, store, frags = _fragments(TWO_INSTANCES)
        _rejects(frags['Compiler.main'], mb, store, '[Compiler.inst_MyEq_Nat] ', '')


@pytest.mark.parametrize('dialect', DIALECTS)
def test_swapped_dictionary_is_rejected(dialect):
    with _using(dialect):
        mb, store, frags = _fragments(TWO_INSTANCES)
        frag = frags['Compiler.main']
        h = store.hash_of('Compiler.inst_MyEq_Bool_myeq')[:16]
        text = frag.text.replace('[Compiler.inst_MyEq_Nat]', '[Compiler.inst_MyEq_Bool]')
        text = text.replace('\n\nlet ', f'\n@![pin#{h}] Compiler.inst_MyEq_Bool_myeq\n\nlet ', 1)
        chk = check_fragment(Fragment(frag.focus, frag.module, text, frag.values), mb, store)
        assert chk.error is None and chk.plan_differences == ['Compiler.main']


def _concat_list(dialect):
    corpus = build_corpus(prelude_sources())
    store = _store(corpus)
    fr = FragmentRenderer(corpus, store)
    mb = next(m for m in corpus if m.module == 'Core.List')
    frag = fr.render(mb, 'Core.List.concat_list',
                     dict(fr.units(mb))['Core.List.concat_list'])
    return corpus, store, mb, frag


@pytest.mark.parametrize('dialect', DIALECTS)
def test_misqualified_name_is_rejected(dialect):
    with _using(dialect):
        corpus, store, mb, frag = _concat_list(dialect)
        _rejects(frag, mb, store, '→ Core.List.append x', '→ Core.Lists.append x')


@pytest.mark.parametrize('dialect', DIALECTS)
def test_wrong_pin_hash_is_rejected(dialect):
    with _using(dialect):
        corpus, store, mb, frag = _concat_list(dialect)
        right = store.hash_of('Core.List.append')[:16]
        wrong = store.hash_of('Core.List.length')[:16]
        chk = _rejects(frag, mb, store, f'pin#{right}] Core.List.append',
                       f'pin#{wrong}] Core.List.append')
        assert chk.pin_errors and chk.plan_differences


@pytest.mark.parametrize('dialect', DIALECTS)
def test_wrong_focus_label_is_rejected(dialect):
    with _using(dialect):
        corpus, store, mb, frag = _concat_list(dialect)
        right = store.hash_of('Core.List.concat_list')[:16]
        wrong = store.hash_of('Core.List.length')[:16]
        chk = _rejects(frag, mb, store, f'concat_list [pin#{right}]',
                       f'concat_list [pin#{wrong}]')
        assert chk.pin_errors


def test_claimed_proof_is_rejected():
    mb, store, frags = _fragments(CONTRACT)
    chk = _rejects(frags['Compiler.inc'], mb, store, 'Deferred(NoSolver)', 'Proven')
    assert any('Proven' in e for e in chk.pin_errors)


def test_wrong_type_is_rejected():
    mb, store, frags = _fragments(CONTRACT)
    chk = _rejects(frags['Compiler.inc'], mb, store, ': Nat → Nat', ': Nat → Text')
    assert any('type' in e for e in chk.pin_errors)


def test_broken_renderers_fail_the_module_round_trip(monkeypatch):
    """A renderer that drops dictionaries, or one that misqualifies names,
    fails the whole-module round trip."""
    mb = build_corpus([('Compiler', TWO_INSTANCES)])[0]
    assert roundtrip_module(mb).ok
    real_arg = glass_ir_text.Printer.arg

    def drop_dicts(self, e, ind):
        if isinstance(e, glass_ir_text.A.ExprDictArg):
            return ''
        return real_arg(self, e, ind)
    monkeypatch.setattr(glass_ir_text.Printer, 'arg', drop_dicts)
    assert not roundtrip_module(mb).ok
    monkeypatch.setattr(glass_ir_text.Printer, 'arg', real_arg)

    real_expr = glass_ir_text.Printer.expr

    def short_names(self, e, ind=0):
        if isinstance(e, glass_ir_text.A.ExprVar) and len(e.name.parts) > 1:
            return e.name.parts[-1]
        return real_expr(self, e, ind)
    monkeypatch.setattr(glass_ir_text.Printer, 'expr', short_names)
    assert not roundtrip_module(build_corpus(prelude_sources())[6]).ok


# ---------------------------------------------------------------------------
# Glass IR mode (spec/01-glass-ir.md §8)
# ---------------------------------------------------------------------------

HEAD = '-- Snapshot: pin#00\n-- Source: M.x:1:1\n'


def test_header_selects_glass_ir_mode():
    assert is_glass_ir(HEAD + 'let M.x : Nat = 1\n')
    assert not is_glass_ir('let x : Nat = 1\n')
    doc = parse_glass_ir(HEAD + '-- Budget: 64 tokens\nlet M.x : Nat = 1\n')
    assert doc.module == 'M' and doc.meta.budget == 64
    assert doc.program.decls[0].name == 'x'
    with pytest.raises(ParseError):
        parse_glass_ir('let M.x : Nat = 1\n')


@pytest.mark.parametrize('text', [
    'use Core.Nat\nlet M.x : Nat = 1\n',
    'mod M.Inner {\n  let M.x : Nat = 1\n}\n',
    'let x : Nat = 1\n',                                   # not qualified
    'let M.f : ∀ a. Eq a => a → Nat = λ x → 1\n',          # implicit constraint
    'instance Eq a => M.Eq M.T {\n  eq = λ x y → 1\n}\n',  # unnamed dictionary
])
def test_source_only_constructs_are_rejected(text):
    with pytest.raises(ParseError):
        parse_glass_ir(HEAD + text)


# ---------------------------------------------------------------------------
# Verifying text handed back (FragmentRenderer.verify, spec §6.3a)
# ---------------------------------------------------------------------------
#
# PLAN forgets types, contracts, class and type bodies, headers and pin-line
# types, so the PLAN check cannot see a lie there.  `verify` also compares
# the text with the canonical fragment.  Each case below is a lie a review
# found the PLAN check accepted.

SLOTS = TWO_INSTANCES + '''type Shape =
  | Dot
  | Box Nat
let area : Shape → Nat
  | pre Proven (1 > 0)
  = λ s → match s { | Dot → 0 | Box n → n }
let helper : Nat → Nat = λ n → area (Box n)
'''

TWO_CLASSES = '''class MyEq a {
  myeq : a → a → Nat
}
class Other a {
  oth : a → Nat
}
instance MyEq Nat {
  myeq = λ x y → 1
}
instance Other Nat {
  oth = λ x → 2
}
let ff : ∀ a. MyEq a => Other a => a → a → Nat = λ x y → myeq x y
'''


def _verifier(src):
    corpus = build_corpus([('Compiler', src)])
    store = _store(corpus)
    fr = FragmentRenderer(corpus, store)
    mb = corpus[0]
    return fr, {f: fr.render(mb, f, d) for f, d in fr.units(mb)}


def _sub(text, old, new):
    assert re.search(old, text), old
    return re.sub(old, new, text, count=1)


LIES = [
    ('Compiler.area', r'\(1 > 0\)', '(9 < 0)'),                     # contract predicate
    ('Compiler.area', r'\n  \| pre [^\n]*', ''),                     # contract dropped
    ('Compiler.area', r'(\n  = λ s)', r'\n  | post Deferred(NoSolver) (1 > 0)\1'),  # added
    ('Compiler.area', r'\n  : Compiler.Shape → Nat', ''),            # let type dropped
    ('Compiler.helper', r'(@!\[pin#\w+\] Compiler.area) : [^\n]*', r'\1 : Nat → Nat'),
    ('Compiler.helper', r'(Compiler.helper) \[pin#\w+\]', r'\1'),     # focus label dropped
    ('Compiler.helper', r'pin#(\w\w)\w+\] Compiler.area', r'pin#\1] Compiler.area'),
    ('Compiler.helper', r'Snapshot: pin#\w+', 'Snapshot: pin#deadbeef'),
    ('Compiler.helper', r'(Source: Compiler.helper):\d+', r'\1:999'),
    ('Compiler.helper', r'\n(let Compiler.helper)', r'\nlet Compiler.helper : Nat → Nat = λ n → 0\n\n\1'),
    ('Compiler.helper', r'\Z', '\nlet Compiler.evil : Nat = 666\n'),
    ('Compiler.MyEq', r'myeq : a → a → Nat', 'myeq : Text → Text → Nat'),
    ('Compiler.MyEq', r'\n  myeq : a → a → Nat', ''),
    ('Compiler.Shape', r'Compiler.Box Nat', 'Compiler.Box Text'),
    ('Compiler.same', r'\(my_eq_a : Compiler.MyEq a\)', '(my_eq_a : Compiler.MyEq Text)'),
]


@pytest.mark.parametrize('dialect', DIALECTS)
@pytest.mark.parametrize('focus,old,new', LIES)
def test_verify_rejects_lies(dialect, focus, old, new):
    with _using(dialect):
        fr, frags = _verifier(SLOTS)
        text = frags[focus].full_text()
        assert fr.verify(text).ok
        chk = fr.verify(_sub(text, old, new))
        assert chk.status == 'fail', f'lie survived: {old!r} -> {new!r}'


def test_verify_ignores_layout_and_comments():
    fr, frags = _verifier(SLOTS)
    text = frags['Compiler.area'].full_text()
    edited = text.replace('\nlet ', '\n-- a comment\n\nlet ', 1).replace(' → 0', '  →  0')
    assert fr.verify(edited).ok


@pytest.mark.parametrize('dialect', DIALECTS)
def test_verify_accepts_every_canonical_fragment(dialect):
    with _using(dialect):
        for label, corpus in _corpora():
            store = _store(corpus)
            fr = FragmentRenderer(corpus, store)
            for mb in corpus:
                for focus, decls in fr.units(mb):
                    chk = fr.verify(fr.render(mb, focus, decls).full_text())
                    assert chk.ok, (focus, chk.error, chk.canonical_difference,
                                    chk.plan_differences, chk.pin_errors)


def test_types_skipped_are_reported_and_verify_still_sees_type_lies():
    src = dict(g3_fixtures())['test_guard_pattern']
    corpus = build_corpus([('Compiler', src)])
    assert corpus[0].type_env is None            # the module does not typecheck
    store = _store(corpus)
    fr = FragmentRenderer(corpus, store)
    mb = corpus[0]
    focus, decls = next((f, d) for f, d in fr.units(mb) if d and type(d[0]).__name__ == 'DeclLet')
    frag = fr.render(mb, focus, decls)
    chk = check_fragment(frag, mb, store)
    assert chk.ok and any('types' in u for u in chk.unchecked)


def test_projection_from_the_wrong_dictionary_is_rejected():
    fr, frags = _verifier(TWO_CLASSES)
    text = frags['Compiler.ff'].full_text()
    assert 'my_eq_a.myeq' in text and 'other_a' in text
    chk = fr.verify(text.replace('my_eq_a.myeq', 'other_a.myeq'))
    assert chk.status == 'fail' and 'has no method' in chk.error


def test_stub_is_unchecked_not_ok():
    corpus = build_corpus(prelude_sources())
    store = _store(corpus)
    fr = FragmentRenderer(corpus, store, budget=30)
    mb = next(m for m in corpus if m.module == 'Core.List')
    focus, decls = fr.units(mb)[-1]
    frag = fr.render(mb, focus, decls)
    assert frag.stub
    chk = check_fragment(frag, mb, store)
    assert chk.status == 'unchecked' and not chk.ok
    assert fr.verify(frag.text).status == 'unchecked'


def test_split_parts_are_checked():
    corpus = build_corpus(prelude_sources())
    store = _store(corpus)
    fr = FragmentRenderer(corpus, store, budget=120)
    frag = next(f for mb in corpus for f in (fr.render(mb, x, d) for x, d in fr.units(mb))
                if f.parts)
    mb = next(m for m in corpus if m.module == frag.module)
    assert fr.verify(frag.parts).ok
    stale = Fragment(frag.focus, frag.module, 'garbage', frag.values, parts=frag.parts)
    assert check_fragment(stale, mb, store).status == 'fail'
    renumbered = [p.replace('-- Part: 1 of', '-- Part: 9 of') for p in frag.parts]
    with pytest.raises(ValueError):
        join_parts(renumbered)
    with pytest.raises(ValueError):
        join_parts(frag.parts[::-1])


def test_split_cuts_without_carrying_an_overflowing_tail():
    head = '-- Snapshot: pin#0\n-- Source: M.x:1:1\n-- Budget: 40 tokens\n'
    body = ['a' * 4, '| ' + 'b' * 40, 'c' * 60]
    parts = split_parts(head + '\n'.join(body) + '\n', 40)
    assert parts is not None and all(count_tokens(p) <= 40 for p in parts)
    assert join_parts(parts).splitlines()[3:] == body


# ---------------------------------------------------------------------------
# Rendering cases a review found
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('dialect', DIALECTS)
@pytest.mark.parametrize('src', [
    # an effect's op tags count the module's earlier effects
    '''eff Aa {
  op1 : () → Nat
}
eff Bb {
  op2 : Nat → Nat
}
let comp = xx ← op2 3 in op1 ()
''',
    # a lambda member followed by another member reparses
    '''class D a {
  dv : a → Nat
  dz : Nat
}
instance D Nat {
  dv = (λ x → 0)
  dz = 0
}
''',
])
def test_review_cases_round_trip(dialect, src):
    with _using(dialect):
        corpus = build_corpus([('Compiler', src)])
        mb, store = corpus[0], _store(corpus)
        assert roundtrip_module(mb).ok
        fr = FragmentRenderer(corpus, store)
        for focus, decls in fr.units(mb):
            assert check_fragment(fr.render(mb, focus, decls), mb, store).ok, focus


def test_dictionary_names_do_not_capture_user_variables():
    src = TWO_INSTANCES.replace('= λ x y → myeq x y', '= λ my_eq_a y → myeq my_eq_a y')
    fr, frags = _verifier(src)
    text = frags['Compiler.same'].text
    assert 'λ my_eq_a2 my_eq_a y → my_eq_a2.myeq my_eq_a y' in text


def test_class_default_needing_a_dictionary_is_refused():
    src = '''class Sh a {
  sh : a → Nat
}
instance Sh Nat {
  sh = λ x → x
}
let use_it : ∀ a. Sh a => a → Nat = λ x → sh x
class Q a {
  base : a → Nat
  extra : a → Nat
    = λ x → use_it 3
}
instance Q Nat {
  base = λ x → x
}
'''
    corpus = build_corpus([('Compiler', src)])
    fr = FragmentRenderer(corpus, _store(corpus))
    mb = corpus[0]
    units = dict(fr.units(mb))
    with pytest.raises(ElaborationError, match='use_it'):
        fr.render(mb, 'Compiler.inst_Q_Nat', units['Compiler.inst_Q_Nat'])
    assert not roundtrip_module(mb).ok


# ---------------------------------------------------------------------------
# A renderer that lies where PLAN cannot see (spec §6.3a)
# ---------------------------------------------------------------------------

def _lie_in(kind, old, new):
    """Wrap Printer.decl so declarations of `kind` print `new` for `old`."""
    real = glass_ir_text.Printer.decl

    def decl(self, d, *a, **k):
        out = real(self, d, *a, **k)
        return out.replace(old, new) if type(d).__name__ == kind else out
    return decl


@pytest.mark.parametrize('dialect', DIALECTS)
@pytest.mark.parametrize('kind,old,new', [
    ('DeclLet', '| post', '| pre'),                       # contract kind
    ('DeclLet', ') ≥ 1)', ') ≤ 1)'),                      # contract predicate
    ('DeclEff', 'tick : Nat', 'tick : Text'),             # effect op type
    ('DeclType', 'Compiler.Box Nat', 'Compiler.Box Text'),  # constructor field
    ('DeclType', 'Compiler.Pair Nat Compiler.Shape', 'Compiler.Pair Nat Evil.Shape'),
    ('DeclClass', 'size : a → Nat', 'size : a → Text'),   # class member type
    ('GirInstance', 'Compiler.Measure Nat', 'Evil.Measure Nat'),  # instance class
    ('DeclExt', 'eq : Nat → Nat → Nat', 'eq : Text → Nat → Nat'),  # external op type
])
def test_lying_renderer_fails_the_slot_check(monkeypatch, dialect, kind, old, new):
    with _using(dialect):
        mb = build_corpus([('Compiler', REVIEW)])[0]
        assert roundtrip_module(mb).ok
        assert old in roundtrip_module(mb).text
        monkeypatch.setattr(glass_ir_text.Printer, 'decl', _lie_in(kind, old, new))
        rt = roundtrip_module(mb)
        assert new in rt.text
        assert rt.plan_differences == [] and rt.slot_difference, rt
        assert not rt.ok


@pytest.mark.parametrize('dialect', DIALECTS)
@pytest.mark.parametrize('module,focus,old,new', [
    ('Core.List', 'Core.List.List', 'Cons a (Core.List.List a)', 'Cons a (Evil.Bogus.List a)'),
    ('Core.List', 'Core.List.concat_list', 'Cons a (Core.List.List a)', 'Cons a (Evil.Bogus.List a)'),
    ('Core.List', 'Core.List.inst_Eq_List', '=> Core.Nat.Eq Core.List.List', '=> Bogus.Eq Core.List.List'),
    ('Core.List', 'Core.List.inst_Eq_List', '=> Core.Nat.Eq Core.List.List', '=> Core.Nat.Eq Evil.List'),
    ('Core.List', 'Core.List.inst_Eq_List', '  eq : a → a → Bool', '  eq : a → a → Evil.Bool'),
])
def test_verify_rejects_misqualified_names(dialect, module, focus, old, new):
    with _using(dialect):
        corpus = build_corpus(prelude_sources())
        fr = FragmentRenderer(corpus, _store(corpus))
        mb = next(m for m in corpus if m.module == module)
        text = fr.render(mb, focus, dict(fr.units(mb))[focus]).full_text()
        assert fr.verify(text).ok
        assert old in text, old
        assert fr.verify(text.replace(old, new, 1)).status == 'fail'


def test_verify_rejects_a_misqualified_effect_op_type():
    fr, frags = _verifier(REVIEW)
    text = frags['Compiler.Counter'].full_text()
    assert fr.verify(text).ok
    assert fr.verify(text.replace('tick : Nat', 'tick : Evil.Nat', 1)).status == 'fail'


# ---------------------------------------------------------------------------
# Dictionaries chosen by type (#133)
# ---------------------------------------------------------------------------

DICT_SHAPES = '''type Flag = | Off | On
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
instance Weight Flag {
  weight = λ f → 20
}
let second : ∀ a b. Size a => Size b => a → b → Nat = λ x y → size y
let outer : ∀ a b. Size a => Size b => a → b → Nat = λ x y → second x y
let w2 : ∀ a b. Size a => Weight b => a → b → Nat = λ x y → weight y
let fixed : ∀ a. Size a => a → Nat = λ x → size 0
let lifted : ∀ a b. Size a => Size b => a → b → Nat = λ x y → (λ z → size z) y
let measure : ∀ a. Size a => a → Nat = λ x → size x
let at_on : (Flag → Nat) → Nat = λ f → f On
let t1 : Nat = second 0 On
let t2 : Nat = outer On 0
let t3 : Nat = w2 0 On
let t4 : Nat = size On
let t5 : Nat = at_on measure
let apf : (Nat → Nat) → Nat = λ f → f 0
let via_lambda : ∀ a. Size a => a → Nat = λ x → apf (λ n → measure x)
let rec_go : ∀ a. Size a => Nat → a → Nat = λ n x → match n { | 0 → size x | k → rec_go k x }
'''

NESTED = '''use Core.Nat unqualified { Eq, eq, Ord, lt }
use Core.List unqualified { List, Nil, Cons }
use Core.Option unqualified { Option, Some, None }
let same : ∀ a. Eq a => a → a → Bool = λ x y → eq x y
let tt : Bool = same (Cons 1 Nil) (Cons 1 Nil)
let is : ∀ a. Eq a => a → Option a → Bool = λ x o → match o { | None → False | Some v → eq v x }
type Box a = | MkBox a
instance Eq a => Eq Box {
  eq = λ p q → match p { | MkBox v → eq 0 1 }
}
instance Ord a => Ord Box {
  lt = λ p q → match p { | MkBox x → match q { | MkBox y → lt x y } }
}
'''


@pytest.mark.parametrize('dialect', DIALECTS)
def test_dictionaries_chosen_by_type_round_trip(dialect):
    with _using(dialect):
        corpus = build_corpus([('Compiler', DICT_SHAPES)])
        mb, store = corpus[0], _store(corpus)
        rt = roundtrip_module(mb)
        assert rt.ok, rt
        # Two dictionaries of one class, each projected by its own name.
        assert 'size_b.size y' in rt.text
        assert 'Compiler.second [size_a] [size_b]' in rt.text
        fr = FragmentRenderer(corpus, store)
        for focus, decls in fr.units(mb):
            assert check_fragment(fr.render(mb, focus, decls), mb, store).ok, focus


@pytest.mark.parametrize('dialect', DIALECTS)
def test_nested_instance_dictionary_round_trips(dialect):
    with _using(dialect):
        corpus = build_corpus(prelude_sources() + [('Compiler', NESTED)])
        mb = corpus[-1]
        rt = roundtrip_module(mb)
        assert rt.ok, rt
        assert '[Core.List.inst_Eq_List [Core.Nat.inst_Eq_Nat]]' in rt.text


TWO_VAR_INSTANCES = DICT_SHAPES + '''instance Weight Nat {
  weight = λ n → 10
}
type Two a b = | Lft a | Rgt b
instance Size a, Weight b => Size (Two a b) {
  size = λ t → match t { | Lft x → size x | Rgt y → weight y }
}
instance Size a, Size b => Weight (Two a b) {
  weight = λ t → match t { | Lft x → size x | Rgt y → (λ z → size z) y }
}
let v2 : Two Nat Flag = Rgt On
let t6 : Nat = size v2
let t7 : Nat = weight v2
let gen : ∀ a b. Size a => Weight b => Two a b → Nat = λ t → size t
'''


@pytest.mark.parametrize('dialect', DIALECTS)
def test_two_variable_instance_contexts_round_trip(dialect):
    with _using(dialect):
        corpus = build_corpus([('Compiler', TWO_VAR_INSTANCES)])
        mb, store = corpus[0], _store(corpus)
        rt = roundtrip_module(mb)
        assert rt.ok, rt
        # Each field projects the dictionary of its own type variable.
        assert ('instance (size_a : Compiler.Size a), (size_b : Compiler.Size b)'
                ' => Compiler.Weight (Compiler.Two a b)') in rt.text
        assert 'Compiler.Lft x → size_a.size x' in rt.text
        assert ('Compiler.inst_Size_Two_size [Compiler.inst_Size_Nat] '
                '[Compiler.inst_Weight_Flag] Compiler.v2') in rt.text
        fr = FragmentRenderer(corpus, store)
        for focus, decls in fr.units(mb):
            assert check_fragment(fr.render(mb, focus, decls), mb, store).ok, focus


@pytest.mark.parametrize('dialect', DIALECTS)
def test_two_variable_instance_with_swapped_dictionaries_is_rejected(dialect):
    with _using(dialect):
        mb, store, frags = _fragments(TWO_VAR_INSTANCES)
        frag = frags['Compiler.inst_Weight_Two']
        _rejects(frag, mb, store, 'Compiler.Lft x → size_a.size x',
                 'Compiler.Lft x → size_b.size x')
