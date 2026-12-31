"""
Glass IR round trip (spec/01-glass-ir.md §6).

For each module of a corpus: compile it as the build does, render it as
Glass IR text, parse the text back in Glass IR mode, compile the parsed
program in the same context, and compare the PLAN of every definition.
The parsed program is also compared with the resolved one structurally
(source locations ignored); that difference is a diagnostic for finding
printer or parser bugs, and does not fail the round trip.

Two corpora are wired in: the core prelude (8 modules, compiled in build
order) and the Phase G3 fixtures (`tests/reaver/test_selfhost.py`,
single-module programs named `Compiler`).  Each runs under the target that
is current (`bootstrap.target.using`), so a caller checks both PLAN
dialects by running it twice.
"""

from __future__ import annotations

import dataclasses
import os
from dataclasses import dataclass, field
from typing import Any, Callable

from bootstrap import ast as A
from bootstrap.lexer import lex
from bootstrap.parser import parse
from bootstrap.scope import resolve
from bootstrap.typecheck import typecheck_with_evidence, TypecheckError
from bootstrap.codegen import Compiler

_HERE = os.path.dirname(os.path.abspath(__file__))
PRELUDE_DIR = os.path.join(_HERE, '..', 'prelude', 'src', 'Core')
PRELUDE_MODULES = ['Core.Combinators', 'Core.Nat', 'Core.Bool', 'Core.Text',
                   'Core.Pair', 'Core.Option', 'Core.List', 'Core.Result']


# ---------------------------------------------------------------------------
# Building a corpus, keeping what the renderer and the recompile need
# ---------------------------------------------------------------------------

@dataclass
class ModuleBuild:
    """One module as the build compiled it."""
    module: str
    resolved: A.Program
    scope_env: Any
    type_env: dict | None          # None if the module failed to type-check
    compiler: Compiler
    compiled: dict                 # this module's FQ → PLAN
    context: dict                  # Compiler kwargs (pre_*) it was built with


def build_corpus(sources: list[tuple[str, str]]) -> list[ModuleBuild]:
    """Compile `sources` in order, as `bootstrap.build.build_modules` does
    (no `use`-based reordering: the caller passes build order)."""
    module_envs: dict = {}
    all_compiled: dict = {}
    compilers: dict = {}
    type_env_acc: dict = {}
    type_cons_acc: dict = {}
    method_class_acc: dict = {}
    class_supers_acc: dict = {}
    out: list[ModuleBuild] = []
    for module, text in sources:
        filename = f'<{module}>'
        resolved, env = resolve(parse(lex(text, filename), filename),
                                module, module_envs, filename)
        module_envs[module] = env
        pre_class_methods: dict = {}
        for e in module_envs.values():
            pre_class_methods.update(e.class_methods)
        pre_class_defaults: dict = {}
        pre_class_constraints: dict = {}
        pre_con_info: dict = {}
        pre_constrained: dict = {}
        pre_inst_contexts: dict = {}
        pre_default_obligations: dict = {}
        for c in compilers.values():
            pre_default_obligations.update(c._default_obligations)
            pre_class_defaults.update(c._class_defaults)
            pre_class_constraints.update(c._class_constraints)
            pre_con_info.update(c.con_info)
            pre_constrained.update(c._constrained_vars)
            pre_inst_contexts.update(c._inst_contexts)
        evidence, no_evidence_reason = None, ''
        try:
            new_env, expr_types, evidence = typecheck_with_evidence(
                resolved, env, module, filename,
                prior_type_env=type_env_acc,
                prior_type_constructors=type_cons_acc,
                prior_method_class=method_class_acc,
                prior_class_supers=class_supers_acc,
                type_constructors_out=type_cons_acc)
            type_env_acc = new_env
            type_env = new_env
            method_class_acc.update(evidence.method_class)
            class_supers_acc.update(evidence.class_supers)
        except TypecheckError as e:
            expr_types, type_env = None, None
            no_evidence_reason = str(e)
        context = dict(pre_compiled=dict(all_compiled),
                       pre_class_methods=pre_class_methods,
                       pre_class_defaults=pre_class_defaults,
                       pre_class_constraints=pre_class_constraints,
                       pre_con_info=pre_con_info,
                       evidence=evidence,
                       pre_constrained=pre_constrained,
                       pre_inst_contexts=pre_inst_contexts,
                       no_evidence_reason=no_evidence_reason,
                       pre_default_obligations=pre_default_obligations)
        compiler = Compiler(module=module, expr_types=expr_types,
                            record_elaboration=True, **context)
        compiled = compiler.compile(resolved)
        compilers[module] = compiler
        all_compiled.update(compiled)
        out.append(ModuleBuild(module, resolved, env, type_env, compiler,
                               compiled, context))
    return out


def prelude_sources() -> list[tuple[str, str]]:
    out = []
    for m in PRELUDE_MODULES:
        with open(os.path.join(PRELUDE_DIR, m.split('.')[-1] + '.gls')) as f:
            out.append((m, f.read()))
    return out


def g3_fixtures() -> list[tuple[str, str]]:
    """The Phase G3 byte-identity fixtures, as (test name, source)."""
    from tests.reaver import test_selfhost as ts
    cls = ts.TestPhaseG3ByteIdentity
    out: list[tuple[str, str]] = []
    for name in sorted(n for n in dir(cls) if n.startswith('test_')):
        inst = cls(name)
        inst._assert_byte_identical = lambda s, _n=name: out.append((_n, s))
        getattr(inst, name)()
    return out


# ---------------------------------------------------------------------------
# Structural comparison
# ---------------------------------------------------------------------------

def strip_locs(x: Any) -> Any:
    """`x` as nested tuples, with every `loc` field (and token location)
    dropped, for structural comparison."""
    if isinstance(x, list):
        return [strip_locs(y) for y in x]
    if isinstance(x, tuple):
        return tuple(strip_locs(y) for y in x)
    if dataclasses.is_dataclass(x) and not isinstance(x, type):
        return (type(x).__name__,) + tuple(
            (f.name, strip_locs(getattr(x, f.name)))
            for f in dataclasses.fields(x) if f.name != 'loc')
    if hasattr(x, 'kind') and hasattr(x, 'value') and hasattr(x, 'loc'):
        return ('Token', x.kind, x.value)
    return x


def first_difference(a: Any, b: Any, path: str = '') -> str | None:
    if type(a) != type(b):
        return f'{path}: {_short(a)} vs {_short(b)}'
    if isinstance(a, (list, tuple)):
        if len(a) != len(b):
            return f'{path}: length {len(a)} vs {len(b)}: {_short(a)} vs {_short(b)}'
        for i, (x, y) in enumerate(zip(a, b)):
            d = first_difference(x, y, f'{path}[{i}]')
            if d:
                return d
        return None
    return None if a == b else f'{path}: {a!r} vs {b!r}'


def _short(x: Any) -> str:
    s = repr(x)
    return s if len(s) < 160 else s[:157] + '...'


# ---------------------------------------------------------------------------
# Whole-module round trip
# ---------------------------------------------------------------------------

def render_module_document(mb: ModuleBuild) -> str:
    """The whole module as one Glass IR document (every declaration)."""
    from bootstrap.glass_ir_text import Printer, render_scheme
    from bootstrap.glass_ir_elab import qualifiers
    qt, qc = qualifiers(mb.module, mb.scope_env)
    pr = Printer(mb.module, qualify_type=qt, qualify_class=qc)
    focus = next((d for d in mb.resolved.decls if isinstance(d, A.DeclLet)), None)
    focus_name = f'{mb.module}.{focus.name}' if focus else f'{mb.module}.module'
    loc = getattr(focus, 'loc', None)
    lines = ['-- Snapshot: pin#00',
             f'-- Source: {focus_name}:{getattr(loc, "line", 1)}:{getattr(loc, "col", 1)}',
             '']
    from bootstrap.glass_ir_elab import Elaborator
    elab = Elaborator(mb.compiler, mb.module,
                      {**mb.context['pre_compiled'], **mb.compiled})
    own_effects = {d.name for d in mb.resolved.decls if isinstance(d, A.DeclEff)}
    qualify_effect = (lambda n: f'{mb.module}.{n}' if n in own_effects else n)
    body = []
    for d in mb.resolved.decls:
        if isinstance(d, (A.DeclUse, A.DeclExport)):
            continue
        tt = None
        if isinstance(d, A.DeclLet) and mb.type_env:
            sch = mb.type_env.get(f'{mb.module}.{d.name}')
            if sch is not None:
                tt = render_scheme(sch, qualify_effect)
        body.append(pr.decl(elab.decl(d), type_text=tt))
    return '\n'.join(lines) + '\n\n'.join(body) + '\n'


@dataclass
class RoundTrip:
    module: str
    text: str
    ast_difference: str | None
    plan_differences: list[str]
    error: str | None = None
    slot_difference: str | None = None

    @property
    def ok(self) -> bool:
        """Byte-identical PLAN for every definition, and the slots PLAN
        forgets (`forgotten_slots`, `misqualified`) as the resolver made
        them.  `ast_difference` is a diagnostic only: elaboration rewrites
        expressions (explicit dictionaries, canonical instance names), so
        parsed and resolved bodies differ wherever codegen made a choice."""
        return (self.error is None and not self.plan_differences
                and self.slot_difference is None)


def roundtrip_module(mb: ModuleBuild,
                     render: Callable[[ModuleBuild], str] = render_module_document
                     ) -> RoundTrip:
    from bootstrap.glass_ir_parse import parse_glass_ir
    from bootstrap.glass_ir_elab import ElaborationError
    try:
        text = render(mb)
    except ElaborationError as e:          # the renderer refuses (spec §4.1)
        return RoundTrip(mb.module, '', None, [], f'render: {e}')
    try:
        doc = parse_glass_ir(text, f'<glass-ir {mb.module}>',
                             class_methods=mb.compiler._class_methods)
    except Exception as e:
        return RoundTrip(mb.module, text, None, [], f'parse: {e}')

    def norm(prog):
        out = []
        for d in prog.decls:
            if isinstance(d, (A.DeclUse, A.DeclExport)):
                continue
            if isinstance(d, A.DeclLet):
                d = dataclasses.replace(d, type_ann=None)
            out.append(strip_locs(d))
        return out

    diff = first_difference(norm(mb.resolved), norm(doc.program))
    expand = mb.compiler._expand_superclass_constraints
    slots = (first_difference(forgotten_slots(mb.resolved, expand),
                              forgotten_slots(doc.program, expand), 'slots')
             or misqualified(doc.written_names, mb))
    try:
        # The parsed text shows every dictionary; the build's evidence is
        # about the source AST's nodes, not these.
        context = dict(mb.context, evidence=None, no_evidence_reason='')
        compiler = Compiler(module=mb.module, explicit_dicts=True, **context)
        new = compiler.compile(doc.program)
    except Exception as e:
        return RoundTrip(mb.module, text, diff, [],
                         f'compile: {type(e).__name__}: {e}', slots)
    bad = [k for k in sorted(set(mb.compiled) | set(new))
           if mb.compiled.get(k) != new.get(k)]
    return RoundTrip(mb.module, text, diff, bad, None, slots)


def forgotten_slots(prog, expand=None) -> list:
    """What PLAN does not record, per declaration: contract kinds and
    predicates; type, effect, external
    and class declarations whole; instance heads.  Elaboration rewrites
    only expressions in bodies, so these must come back from the text
    exactly as the resolver produced them.

    `expand` (the compiler's superclass expansion) normalises an instance
    context: Glass IR names a dictionary for each superclass too
    (`(eq_a : Eq a), (ord_a : Ord a) =>` for `Ord a =>`), which reads back
    as the expanded context, the same instance."""
    out = []
    for d in prog.decls:
        if isinstance(d, A.DeclLet):
            # a clause's status is the computed one (checked by check_statuses),
            # not the source's claim, so only kind and predicate must survive
            out.append(('let', d.name, [(c.kind, strip_locs(c.pred))
                                        for c in d.contracts or []]))
        elif isinstance(d, (A.DeclType, A.DeclEff, A.DeclClass, A.DeclExt)):
            out.append(strip_locs(d))
        elif isinstance(d, A.DeclInst):
            cs = expand(d.constraints) if expand is not None else d.constraints
            out.append(('instance', d.class_name, strip_locs(d.type_args),
                        strip_locs(cs)))
    return out


def misqualified(written: list, mb: ModuleBuild) -> str | None:
    """The first type or class name the text qualifies differently from
    the compiler (the qualifier is dropped when the text is parsed, so the
    slot comparison cannot see it), or None.  Types are qualified by the
    module's scope; classes as codegen resolves them, which is how it names
    instance globals."""
    from bootstrap.glass_ir_elab import qualifiers
    qt, _qc = qualifiers(mb.module, mb.scope_env)
    for kind, name in written:
        short = name.rsplit('.', 1)[-1]
        want = qt(short) if kind == 'type' else mb.compiler._resolve_class_fq(short)
        if want != name:
            return f'{kind} {name!r}: the resolver qualifies it as {want!r}'
    return None
