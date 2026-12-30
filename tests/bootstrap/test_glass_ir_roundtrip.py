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

import contextlib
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
    PinStore, FragmentRenderer, Fragment, check_fragment, count_tokens)
from bootstrap import glass_ir_text


DIALECTS = ['reaver', 'v1']


def _using(dialect):
    return target.using(V1) if dialect == 'v1' else contextlib.nullcontext()


def _corpora():
    return ([('prelude', build_corpus(prelude_sources()))] +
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
                    failures.append(f'{label}/{mb.module}: {rt.error or rt.plan_differences}')
        assert n == 8 + 37
        assert not failures, failures


@pytest.mark.parametrize('dialect', DIALECTS)
def test_fragments_round_trip(dialect):
    with _using(dialect):
        failures, n = [], 0
        for label, corpus in _corpora():
            store = _store(corpus)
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
    assert 'eq = λ xs ys → Core.List.list_eq_go eq_a.eq xs ys' in frag.text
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
