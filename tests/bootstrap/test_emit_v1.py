"""bootstrap.emit_v1: reading v1 codegen output, linking, seeds and .plan text.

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
from bootstrap import target
from bootstrap.emit_v1 import Reader, Untranslatable, link, build_silo, plan_text
from bootstrap.target_v1 import V1
from dev.harness.plan import P, L, A, N
from marduk.v1 import core, notation
from marduk.v1.core import PIN, LAW
from marduk.v1.seed import seed as seed_of

sys.setrecursionlimit(max(sys.getrecursionlimit(), 50_000))


def _nm(s):
    return int.from_bytes(s.encode(), 'little')


def _compile(src, module='Test'):
    prog = parse(lex(src, '<test>'), '<test>')
    resolved, _ = resolve(prog, module, {}, '<test>')
    with target.using(V1):
        return compile_program(resolved, module)


def _show(x):
    return notation.show_value(x)


_PRELUDE = None


def _build_prelude():
    """The core prelude compiled afresh under V1 (not the cached build in
    tests/prelude, which registers jets on the active harness backend)."""
    import os
    import tests.prelude.test_full_prelude as T
    from bootstrap.build import build_modules
    sources = []
    for mod in T.MODULES:
        with open(os.path.join(T.CORE_DIR, mod.split('.')[-1] + '.gls')) as f:
            sources.append((mod, f.read()))
    with target.using(V1):
        return build_modules(sources)


def _prelude():
    global _PRELUDE
    if _PRELUDE is None:
        compiled = _build_prelude()
        _PRELUDE = compiled, link(compiled)
    return _PRELUDE


def _apply(f, *xs):
    return core.norm(core._thunks(f, list(xs)))


class TestReader(unittest.TestCase):
    """Reading v1 body syntax (module docstring)."""

    def test_variable_and_quoted_natural(self):
        self.assertEqual(_show(Reader().body(1, 2)), '1')
        self.assertEqual(_show(Reader().body(5, 2)), '[5]')

    def test_bare_pin_is_quoted_not_a_selector(self):
        self.assertEqual(_show(Reader().body(P(7), 1)), '[#7]')

    def test_pinned_naturals_are_data(self):
        self.assertEqual(_show(Reader().value(P(0))), '#0')
        self.assertEqual(_show(Reader().value(P(2))), '#2')

    def test_reaver_output_is_refused(self):
        # A Reaver-compiled program calls its ops through the <66> gateway.
        # (One that calls no op, and has no multi-argument call or let,
        # is spelled the same in both dialects.)
        import os
        import tests.prelude.test_full_prelude as T
        from bootstrap.build import build_modules
        with open(os.path.join(T.CORE_DIR, 'Nat.gls')) as f:
            src = f.read()
        with target.using(target.REAVER):
            compiled = build_modules([('Core.Nat', src)])
        with self.assertRaisesRegex(Untranslatable, 'compile under target_v1.V1'):
            link(compiled)


class TestSnippet(unittest.TestCase):

    def test_top_level_laws_are_pinned_and_named(self):
        low = link(_compile('let double = λ n → n\nlet main = double 5'))
        d = core.deref(low['Test.double'])
        self.assertEqual(d.k, PIN)
        self.assertEqual(core.deref(d.x).k, LAW)
        self.assertEqual(core.deref(d.x).y, _nm('Test.double'))

    def test_pin_wrapped_constants_stay_data(self):
        # build_modules(pin_wrap=True) wraps nullary constructors: P(0) etc.
        compiled = _compile('type T = | Aa | Bb | Cc\nlet xa = Aa\nlet xc = Cc')
        wrapped = {fq: P(v) if isinstance(v, int) else v for fq, v in compiled.items()}
        low = link(wrapped)
        self.assertEqual(_show(low['Test.xa']), '#0')
        self.assertEqual(_show(low['Test.xc']), '#2')

    def test_root_covers_non_pin_values(self):
        a = build_silo(link(_compile('let main = 42')))
        b = build_silo(link(_compile('let main = 43')))
        self.assertEqual(a.manifest, b.manifest)       # no pins at all
        self.assertNotEqual(a.root, b.root)

    def test_plan_text_long_text_and_odd_names(self):
        src = 'let caf\u00e9 = λ n → n\nlet big = "' + 'x' * 3000 + '"'
        low = link(_compile(src))
        r = notation.run_text(plan_text(low))
        self.assertFalse(r.failures, r.failures[:2])
        self.assertEqual(r.passed, len(build_silo(low).manifest) + 1)

    def test_errors_name_the_binding(self):
        with self.assertRaisesRegex(Untranslatable, 'Test.bad'):
            link({'Test.bad': P(82)})

    def test_computation_is_normalised(self):
        low = link(_compile('let id = λ n → n\nlet main = id 42'))
        self.assertEqual(low['Test.main'], 42)


class TestPinIds(unittest.TestCase):
    """bootstrap.pin under the v1 target: seed.md hashes."""

    def test_pin_ids_match_the_silo_manifest(self):
        from bootstrap import pin
        compiled, low = _prelude()
        with target.using(V1):
            ids = pin.pin_ids(compiled)
        manifest = build_silo(low).manifest
        for fq, h in manifest.items():
            self.assertEqual(ids[fq], h.hex(), fq)
        self.assertEqual(set(ids), set(compiled))

    def test_snippet_pin_ids_use_the_context(self):
        # The MCP server's snippet path: a snippet law refers to a prelude
        # law; linked with the prelude, the PinId is the one the whole
        # program's silo gives it.
        from bootstrap import mcp_server
        with target.using(V1):
            pre = mcp_server.load_prelude()
            snip = mcp_server._compile_snippet(
                'let twice : Nat → Nat = λ n → Core.Nat.add n n', 'Test', pre)
            whole = build_silo(link({**pre.compiled, **snip.compiled})).manifest
        self.assertEqual(snip.pin_ids['Test.twice'], whole['Test.twice'].hex())
        for fq in ('Core.Nat.add', 'Core.List.map'):
            self.assertEqual(pre.pin_ids[fq], whole[fq].hex(), fq)

    def test_mcp_reports_link_errors(self):
        # Under v1 a snippet's PinIds link it; RPLAN I/O has no v1 form,
        # and the server reports that as the user's error.
        from bootstrap import mcp_server
        src = ('external mod Reaver.RPLAN {\n  output : Nat → Nat\n}\n'
               'let say : Nat → Nat = λ x → Reaver.RPLAN.output x')
        with target.using(V1):
            r = mcp_server.tool_compile_snippet({'source': src, 'module': 'Test'})
        self.assertIn('error', r, r)
        self.assertEqual(r['error']['stage'], 'link')
        self.assertIn('Reaver.RPLAN.output', r['error']['message'])

    def test_compute_pin_id_is_the_seed_hash(self):
        from bootstrap import pin
        with target.using(V1):
            a = pin.compute_pin_id(L(1, _nm('f'), 1))
            b = pin.compute_pin_id(P(L(1, _nm('f'), 1)))
        want = hashlib.sha256(seed_of(core.pin(core.law(1, _nm('f'), 1)))).hexdigest()
        self.assertEqual(a, want)
        self.assertEqual(b, want)     # a non-pin gets the hash of its pin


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
        compiled, low = _prelude()
        again_c = _build_prelude()
        self.assertIsNot(again_c, compiled)
        again = link(again_c)
        self.assertEqual(build_silo(low).manifest, build_silo(again).manifest)

    def test_no_pin_directly_holds_a_pin(self):
        # Pinning a top-level law once: a reference to it is the same pin
        # as its manifest entry, not a pin of that pin.
        from bootstrap.emit_v1 import _pins_in_order
        _, low = _prelude()
        for p in _pins_in_order(low.values()):
            x = core.deref(p.x)
            self.assertFalse(type(x) is not int and x.k == PIN,
                             f'a pin holds a pin: {_show(p)[:80]}')

    def test_silo_is_keyed_by_seed_hash(self):
        _, low = _prelude()
        silo = build_silo(low)
        manifest, silo = silo.manifest, silo.seeds
        for h, s in silo.items():
            self.assertEqual(h, hashlib.sha256(s).digest())
        for fq, h in manifest.items():
            self.assertIn(h, silo, fq)

    def test_plan_text_reads_back_to_the_same_hashes(self):
        _, low = _prelude()
        text = plan_text(low)
        r = notation.run_text(text)
        self.assertFalse(r.failures, r.failures[:3])
        # one check per top-level pin, and one for the root
        self.assertEqual(r.passed, len(build_silo(low).manifest) + 1)

    def test_plan_text_defines_each_hash_once(self):
        _, low = _prelude()
        text = plan_text(low)
        defs = [ln for ln in text.splitlines() if '=(' in ln and not ln.startswith("'")]
        pins = [ln for ln in defs if '=(#' in ln]
        self.assertEqual(len(pins), len(build_silo(low).seeds) - 1)   # minus root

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
