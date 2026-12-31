"""
Glass IR fragments (spec/01-glass-ir.md §2, §3.2, §6) and their round trip.

A fragment shows one definition — a `let`, a mutually recursive group of
lets, an instance, a type, an effect or a class — with everything needed to
compile it again and nothing else:

    -- Snapshot: pin#<focus hash>
    -- Source: <focus QualName>:<line>:<col>
    -- Budget: <n> tokens

    @![pin#<hash>] Q.name : τ            ← one per global value the focus uses
    …
    type / eff / class declarations       ← those its constructors, operations,
    …                                       dictionaries or instance need
    <the focus, elaborated>

Pins are written as 16-hex-digit prefixes of the PinId (the BLAKE3-256 hash
of the value's seed under Reaver, the v1 pin hash under PLAN v1), resolved
in a `PinStore` built from the corpus.  Recompiling a fragment binds every
pin-declared name to the store's value *for that hash*, so a wrong hash
binds a different value and the recompiled PLAN differs.
"""

from __future__ import annotations

import dataclasses
import math
from dataclasses import dataclass, field
from typing import Any

from bootstrap import ast as A
from bootstrap.codegen import Compiler
from bootstrap.glass_ir_elab import Elaborator, ElaboratedLet, GirInstance, qualifiers
from bootstrap.glass_ir_text import Printer, render_scheme

PIN_PREFIX = 16          # hex digits shown for a PinId
DEFAULT_BUDGET = 4096    # tokens (spec/01-glass-ir.md §7.2)


def count_tokens(text: str) -> int:
    """The reference token count of spec/01-glass-ir.md §7.2: one token per
    four bytes of UTF-8, rounded up.  Deterministic and offline; close to
    BPE counts for code, and never below them by much."""
    return math.ceil(len(text.encode('utf-8')) / 4)


# ---------------------------------------------------------------------------
# Pin store
# ---------------------------------------------------------------------------

class PinStore:
    """Content-addressed values: PinId (hex) ↔ PLAN value, plus the name
    each value had in the corpus."""

    def __init__(self, values: dict[str, Any]):
        from bootstrap import pin as _pin
        self.unhashable: dict[str, str] = {}   # fq → why it has no PinId
        self.by_name: dict[str, str] = self._ids(_pin, dict(values))
        self.values: dict[str, Any] = {}
        for fq, h in self.by_name.items():
            self.values.setdefault(h, values[fq])

    def _ids(self, _pin, values: dict) -> dict[str, str]:
        """PinIds of `values`.  Under PLAN v1 a PinId is computed after
        linking, which evaluates every top-level computation
        (bootstrap/pin.py); a binding whose evaluation fails has no v1
        PinId.  It is recorded in `unhashable` and left out of the link."""
        from bootstrap import target
        if target.current().name != 'v1':
            return _pin.pin_ids(values)
        from marduk.v1 import jets as v1jets
        if not v1jets._REGISTRY:
            v1jets.install_intrinsic_jets()
        while True:
            try:
                return _pin.pin_ids(values)
            except Exception as e:
                fq = str(e).split(':', 1)[0]
                if fq not in values:
                    raise
                self.unhashable[fq] = f'{type(e).__name__}: {e}'
                del values[fq]

    def hash_of(self, fq: str) -> str:
        return self.by_name[fq]

    def snapshot(self) -> str:
        """The heap state the fragments are rendered from: SHA-256 of the
        store's sorted `name PinId` lines.  It is what a fragment's
        `-- Snapshot:` line shows (spec/01-glass-ir.md §3.1)."""
        import hashlib
        lines = ''.join(f'{n} {h}\n' for n, h in sorted(self.by_name.items()))
        return hashlib.sha256(lines.encode()).hexdigest()

    def resolve(self, prefix: str) -> tuple[str, Any]:
        """The (full hash, value) a hash prefix names; it must be unique."""
        hits = [h for h in self.values if h.startswith(prefix.lower())]
        if len(hits) != 1:
            raise KeyError(f'pin#{prefix}: {len(hits)} pins match')
        return hits[0], self.values[hits[0]]


# ---------------------------------------------------------------------------
# What a declaration refers to
# ---------------------------------------------------------------------------

@dataclass
class Refs:
    values: set = field(default_factory=set)        # global value FQs
    constructors: set = field(default_factory=set)  # constructor FQs
    ops: set = field(default_factory=set)           # effect op FQs
    classes: set = field(default_factory=set)       # class FQs
    bundles: set = field(default_factory=set)       # X.inst_C_T


def collect_refs(node: Any, refs: Refs) -> Refs:
    if isinstance(node, A.ExprVar):
        refs.values.add('.'.join(node.name.parts))
    elif isinstance(node, A.ExprDictArg):
        # `[X.inst_C_T [sub]…]` names an instance (and its context's
        # dictionaries); `[d]` names a dictionary parameter, not a global.
        e = node.expr
        while isinstance(e, A.ExprApp):
            collect_refs(e.arg, refs)
            e = e.fun
        if isinstance(e, A.ExprVar) and len(e.name.parts) > 1:
            refs.bundles.add('.'.join(e.name.parts))
        return refs
    elif isinstance(node, A.PatCon):
        refs.constructors.add('.'.join(node.name.parts))
    elif isinstance(node, A.HandlerOp):
        refs.ops.add(node.op_name)
    elif isinstance(node, A.TyDict):
        refs.classes.add(node.class_name)
    if isinstance(node, (list, tuple)):
        for x in node:
            collect_refs(x, refs)
    elif dataclasses.is_dataclass(node) and not isinstance(node, type):
        for f in dataclasses.fields(node):
            if f.name != 'loc':
                collect_refs(getattr(node, f.name), refs)
    return refs


# ---------------------------------------------------------------------------
# Fragments
# ---------------------------------------------------------------------------

@dataclass
class Fragment:
    focus: str                 # FQ of the focus (first member for a group)
    module: str
    text: str
    values: list[str]          # FQs whose PLAN the focus produces
    elided: bool = False       # pins written as pin#h (budget, spec §7.3)
    stub: bool = False         # over budget even so: no body (spec §7.4)
    parts: list = field(default_factory=list)   # body split (spec §7.3(3))

    def full_text(self) -> str:
        """The fragment to compile: its parts reassembled, in order."""
        return join_parts(self.parts) if self.parts else self.text


class FragmentRenderer:
    """Renders the fragments of a corpus (glass_ir_roundtrip.build_corpus)."""

    def __init__(self, corpus: list, store: PinStore, budget: int = DEFAULT_BUDGET):
        self.corpus = corpus
        self.store = store
        self.budget = budget
        self.by_module = {mb.module: mb for mb in corpus}
        # every declaration of the corpus, by what it declares
        self.type_of_con: dict[str, tuple[str, Any]] = {}
        self.eff_of_op: dict[str, tuple[str, Any]] = {}
        self.class_decl: dict[str, tuple[str, Any]] = {}
        self.ext_of_name: dict[str, tuple[str, Any]] = {}
        for mb in corpus:
            for d in mb.resolved.decls:
                if isinstance(d, A.DeclType):
                    for c in d.constructors:
                        self.type_of_con[f'{mb.module}.{c.name}'] = (mb.module, d)
                elif isinstance(d, A.DeclEff):
                    for o in d.ops:
                        self.eff_of_op[f'{mb.module}.{d.name}.{o.name}'] = (mb.module, d)
                elif isinstance(d, A.DeclClass):
                    self.class_decl[f'{mb.module}.{d.name}'] = (mb.module, d)
        self.type_env: dict = {}
        for mb in corpus:
            if mb.type_env:
                self.type_env.update(mb.type_env)
        shorts: dict[str, list[str]] = {}
        for op_fq in self.eff_of_op:
            eff_fq = op_fq.rsplit('.', 1)[0]
            shorts.setdefault(eff_fq.rsplit('.', 1)[1], []).append(eff_fq)
        self.qualify_effect = lambda n: (sorted(set(shorts[n]))[0]
                                         if len(set(shorts.get(n, []))) == 1 else n)

    # -- the units ------------------------------------------------------------

    def units(self, mb) -> list[tuple[str, list]]:
        """(focus FQ, declarations) for each fragment of a module."""
        groups = {fq: g for g in mb.compiler.scc_groups for fq in g}
        out, seen = [], set()
        for d in mb.resolved.decls:
            if isinstance(d, A.DeclLet):
                fq = f'{mb.module}.{d.name}'
                if fq in seen:
                    continue
                if fq in groups:
                    names = groups[fq]
                    members = [x for x in mb.resolved.decls
                               if isinstance(x, A.DeclLet) and f'{mb.module}.{x.name}' in names]
                    seen.update(names)
                    out.append((fq, members))
                else:
                    seen.add(fq)
                    out.append((fq, [d]))
            elif isinstance(d, A.DeclInst):
                out.append((self._inst_bundle(mb, d), [d]))
            elif isinstance(d, (A.DeclType, A.DeclEff, A.DeclClass, A.DeclExt)):
                name = getattr(d, 'name', None) or '.'.join(d.module_path)
                out.append((f'{mb.module}.{name}', [d]))
        return out

    def _inst_bundle(self, mb, d) -> str:
        tk = mb.compiler._typearg_key(d.type_args[0]) if d.type_args else 'Unknown'
        return f'{mb.module}.inst_{d.class_name}_{tk}'

    # -- values a unit produces -------------------------------------------------

    def unit_values(self, mb, decls: list) -> list[str]:
        out = []
        for d in decls:
            if isinstance(d, A.DeclLet):
                out.append(f'{mb.module}.{d.name}')
            elif isinstance(d, A.DeclInst):
                b = self._inst_bundle(mb, d)
                out += sorted(k for k in mb.compiled if k == b or k.startswith(b + '_'))
            elif isinstance(d, A.DeclType):
                out += [f'{mb.module}.{c.name}' for c in d.constructors
                        if f'{mb.module}.{c.name}' in mb.compiled]
            elif isinstance(d, A.DeclEff):
                out += [f'{mb.module}.{d.name}.{o.name}' for o in d.ops]
        return out

    # -- rendering ------------------------------------------------------------

    def render(self, mb, focus: str, decls: list) -> Fragment:
        qt, qc = qualifiers(mb.module, mb.scope_env)
        pr = Printer(mb.module, qualify_type=qt, qualify_class=qc)
        defined = {**mb.context['pre_compiled'], **mb.compiled}
        elab = Elaborator(mb.compiler, mb.module, defined)
        eds = [elab.decl(d) for d in decls]
        own = set(self.unit_values(mb, decls))

        refs = Refs()
        for ed in eds:
            collect_refs(ed, refs)
            for g in getattr(ed, 'dicts', []) or []:
                refs.classes.add(g.class_fq)
        # instance: its class (and the defaults it may compile)
        support: list[tuple[str, Any]] = []
        for d in decls:
            if isinstance(d, A.DeclInst):
                refs.classes.add(mb.compiler._resolve_class_fq(d.class_name))
            if isinstance(d, (A.DeclInst, A.DeclLet)):
                for c, _args in getattr(d, 'constraints', []) or []:
                    refs.classes.add(mb.compiler._resolve_class_fq(c))
        for b in refs.bundles:
            short = b.rsplit('.', 1)[1].split('_')
            refs.classes.add(mb.compiler._resolve_class_fq(short[1]))
            for k in defined:
                if k == b or k.startswith(b + '_'):
                    refs.values.add(k)
        # superclasses, and what class defaults refer to
        todo = list(refs.classes)
        while todo:
            cfq = todo.pop()
            if cfq not in self.class_decl:
                continue
            _m, cd = self.class_decl[cfq]
            for sup, _a in cd.constraints or []:
                sfq = self._class_fq(_m, sup)
                if sfq not in refs.classes:
                    refs.classes.add(sfq)
                    todo.append(sfq)
            if any(isinstance(d, A.DeclInst) for d in decls):
                for m in cd.members:
                    if isinstance(m, A.ClassMember) and m.default is not None:
                        collect_refs(m.default, refs)
        # types of constructors used, effects of ops used
        type_decls, eff_decls, class_decls = {}, {}, {}
        for c in refs.constructors | {v for v in refs.values if v in self.type_of_con}:
            if c in self.type_of_con:
                m, d = self.type_of_con[c]
                type_decls[(m, d.name)] = (m, d)
        uses_ops = bool(refs.ops) or any(v in self.eff_of_op for v in refs.values)
        # Op tags are numbered across the module in declaration order, so a
        # use of an op needs every effect of the module, and an effect
        # declaration needs the ones before it.
        all_effs = [d2 for d2 in mb.resolved.decls if isinstance(d2, A.DeclEff)]
        own_effs = [d2 for d2 in decls if isinstance(d2, A.DeclEff)]
        if uses_ops:
            needed = all_effs
        elif own_effs:
            needed = all_effs[:min(all_effs.index(d2) for d2 in own_effs)]
        else:
            needed = []
        for d2 in needed:
            eff_decls[(mb.module, d2.name)] = (mb.module, d2)
        for cfq in refs.classes:
            if cfq in self.class_decl:
                class_decls[cfq] = self.class_decl[cfq]
        # the focus's own declarations are not support
        for d in decls:
            if isinstance(d, A.DeclType):
                type_decls.pop((mb.module, d.name), None)
            if isinstance(d, A.DeclEff):
                eff_decls.pop((mb.module, d.name), None)
            if isinstance(d, A.DeclClass):
                class_decls.pop(f'{mb.module}.{d.name}', None)

        # pin section: global values used (not locals, not the focus itself,
        # not constructors or ops whose declarations are included)
        covered = set()
        for (m, d) in type_decls.values():
            covered |= {f'{m}.{c.name}' for c in d.constructors}
        for (m, d) in eff_decls.values():
            covered |= {f'{m}.{d.name}.{o.name}' for o in d.ops}
        pins = sorted(v for v in refs.values
                      if v in defined and v not in own and v not in covered
                      and v in self.store.by_name)

        frag = self._text(mb, focus, decls, eds, pins, type_decls, eff_decls,
                          class_decls, own, pr, elide=False)
        if count_tokens(frag.text) <= self.budget:
            return frag
        frag = self._text(mb, focus, decls, eds, pins, type_decls, eff_decls,
                          class_decls, own, pr, elide=True)
        if count_tokens(frag.text) <= self.budget:
            return frag
        parts = split_parts(frag.text, self.budget)
        if parts is not None:
            frag.parts = parts
            frag.text = parts[0]
            return frag
        return self._stub(mb, focus, decls, own)

    def _stub(self, mb, focus, decls, own) -> Fragment:
        loc = getattr(decls[0], 'loc', None)
        text = (f'-- Snapshot: pin#{self.store.snapshot()[:PIN_PREFIX]}\n'
                f'-- Source: {focus}:{getattr(loc, "line", 1)}:{getattr(loc, "col", 1)}\n'
                f'-- Budget: {self.budget} tokens\n'
                f'-- (definition too large; request sub-fragments by pin)\n')
        return Fragment(focus, mb.module, text, sorted(own), elided=True, stub=True)

    def _text(self, mb, focus, decls, eds, pins, type_decls, eff_decls,
              class_decls, own, pr, elide: bool) -> Fragment:
        if elide:
            hashes = {v: self.store.hash_of(v)[:PIN_PREFIX] for v in pins}
            eds = [_elide(ed, hashes) for ed in eds]
            pins = []
        lines = []
        loc = getattr(decls[0], 'loc', None)
        lines.append(f'-- Snapshot: pin#{self.store.snapshot()[:PIN_PREFIX]}')
        lines.append(f'-- Source: {focus}:{getattr(loc, "line", 1)}:{getattr(loc, "col", 1)}')
        lines.append(f'-- Budget: {self.budget} tokens')
        lines.append('')
        for v in pins:
            h = self.store.hash_of(v)[:PIN_PREFIX]
            sch = self.type_env.get(v)
            ty = f' : {render_scheme(sch, self.qualify_effect)}' if sch is not None else ''
            lines.append(f'@![pin#{h}] {v}{ty}')
        if pins:
            lines.append('')
        support_text = []
        for (m, d) in list(type_decls.values()) + list(eff_decls.values()) + list(class_decls.values()):
            spr = pr if m == mb.module else Printer(m, *qualifiers(m, self.by_module[m].scope_env))
            if isinstance(d, A.DeclClass):
                Elaborator(self.by_module[m].compiler, m).check_class_defaults(d)
            support_text.append(spr.decl(d))
        body_text = []
        for d, ed in zip(decls, eds):
            tt = None
            pin = None
            if isinstance(d, A.DeclLet):
                fq = f'{mb.module}.{d.name}'
                sch = self.type_env.get(fq)
                tt = render_scheme(sch, self.qualify_effect) if sch is not None else None
                if fq in self.store.by_name:
                    pin = self.store.hash_of(fq)[:PIN_PREFIX]
            body_text.append(pr.decl(ed, type_text=tt, pin=pin))
        text = '\n'.join(lines) + '\n'
        if support_text:
            text += '\n\n'.join(support_text) + '\n\n'
        text += '\n\n'.join(body_text) + '\n'
        return Fragment(focus, mb.module, text, sorted(own), elided=elide)

    def verify(self, text: str | list[str]) -> 'FragmentCheck':
        """Check a fragment handed back as text (or as its split parts):
        it must be the canonical fragment for the focus its `Source` line
        names, up to layout and comments, and recompile to the same PLAN.

        PLAN forgets types, contracts, class and type bodies, headers and
        pin-line types, so the PLAN check alone cannot see a lie in them;
        comparing with the canonical rendering can (spec §6.3a).  The
        comparison is exact: renaming a local is a difference.  An edited
        fragment is a proposal, which this does not judge."""
        from bootstrap.glass_ir_parse import read_meta
        if isinstance(text, list):
            text = join_parts(text)
        meta = read_meta(text)
        mb = max((m for m in self.by_module.values()
                  if meta.source.startswith(m.module + '.')),
                 key=lambda m: len(m.module), default=None)
        if mb is None:
            raise KeyError(f'no module for {meta.source}')
        units = dict(self.units(mb))
        if meta.source not in units:
            raise KeyError(f'{meta.source} is not a fragment of {mb.module}')
        canon = self.render(mb, meta.source, units[meta.source])
        given = Fragment(canon.focus, canon.module, text, canon.values,
                         elided=canon.elided, stub=canon.stub)
        if canon.stub:
            return FragmentCheck(given, [], [], None,
                                 unchecked=['the canonical fragment is a stub'])
        chk = check_fragment(given, mb, self.store)
        if chk.error is None:
            chk.canonical_difference = canonical_difference(text, canon.full_text())
        return chk

    def _class_fq(self, module: str, short: str) -> str:
        local = f'{module}.{short}'
        if local in self.class_decl:
            return local
        for fq in self.class_decl:
            if fq.rsplit('.', 1)[-1] == short:
                return fq
        return local



def _elide(node: Any, hashes: dict) -> Any:
    """Replace references to the names in `hashes` by `pin#h` references."""
    if isinstance(node, A.ExprVar):
        fq = '.'.join(node.name.parts)
        if fq in hashes:
            return A.ExprPinRef(hashes[fq], node.loc)
        return node
    if isinstance(node, A.ExprDictArg):
        return node                       # a bundle names an instance, not a pin
    if isinstance(node, list):
        return [_elide(x, hashes) for x in node]
    if isinstance(node, tuple):
        return tuple(_elide(x, hashes) for x in node)
    if dataclasses.is_dataclass(node) and not isinstance(node, type):
        changes = {}
        for f in dataclasses.fields(node):
            if f.name == 'loc':
                continue
            v = getattr(node, f.name)
            nv = _elide(v, hashes)
            if nv is not v:
                changes[f.name] = nv
        return dataclasses.replace(node, **changes) if changes else node
    return node


# ---------------------------------------------------------------------------
# Body splitting (spec/01-glass-ir.md §7.3, strategy 3)
# ---------------------------------------------------------------------------
#
# Codegen does not pin match arms or let bindings, so a split part cannot
# reference the others by pin hash as §7.3 describes.  A split fragment is a
# sequence of parts instead: each repeats the header with a
# `-- Part: i of n` line and carries the next run of lines, cut where an
# arm, a binding or a declaration starts when it can be; reassembled in
# order they are the fragment, which is what the round trip compiles.

def _header(text: str) -> list[str]:
    out = []
    for line in text.splitlines():
        if line.startswith('-- Snapshot:') or line.startswith('-- Source:') \
                or line.startswith('-- Budget:'):
            out.append(line)
        else:
            break
    return out


def split_parts(text: str, budget: int) -> list[str] | None:
    """Split `text` into parts that each fit `budget`, or None if one line
    alone (with the header and the part line) does not fit."""
    header = _header(text)
    body = text.splitlines()[len(header):]
    natural = ('|', 'let ', 'type ', 'eff ', 'class ', 'instance ', '@![', 'match ', 'in')

    def part(i, n, lines):
        return '\n'.join(header + [f'-- Part: {i} of {n}'] + lines) + '\n'

    # greedy: fill each part, preferring to cut before a natural boundary
    chunks, cur = [], []
    for line in body:
        trial = cur + [line]
        if count_tokens(part(99, 99, trial)) <= budget:
            cur = trial
            continue
        if not cur:
            return None
        cut = len(cur)
        for k in range(len(cur) - 1, 0, -1):
            if cur[k].lstrip().startswith(natural):
                cut = k
                break
        if count_tokens(part(99, 99, cur[cut:] + [line])) > budget:
            cut = len(cur)            # carrying the tail over would not fit
        chunks.append(cur[:cut])
        cur = cur[cut:] + [line]
        if count_tokens(part(99, 99, cur)) > budget:
            return None
    chunks.append(cur)
    n = len(chunks)
    return [part(i + 1, n, c) for i, c in enumerate(chunks)]


def join_parts(parts: list[str]) -> str:
    """Reassemble a split fragment: the first part's header, then every
    part's lines in order.  Every part must repeat the header and carry
    `-- Part: i of n` with i = 1…n in order, n the number of parts."""
    header = _header(parts[0])
    lines = list(header)
    n = len(parts)
    for i, p in enumerate(parts, 1):
        ls = p.splitlines()
        k = len(_header(p))
        if _header(p) != header:
            raise ValueError(f'part {i} of {n}: its header differs from part 1')
        if k >= len(ls) or ls[k] != f'-- Part: {i} of {n}':
            raise ValueError(f'part {i} of {n}: expected "-- Part: {i} of {n}"')
        lines += ls[k + 1:]
    return '\n'.join(lines) + '\n'


# ---------------------------------------------------------------------------
# Fragment round trip
# ---------------------------------------------------------------------------

@dataclass
class FragmentCheck:
    """`status` is `ok`, `fail`, or `unchecked` (nothing was compiled:
    a stub).  `unchecked` also lists the checks that could not run, such
    as types for a module that does not typecheck."""
    fragment: Fragment
    plan_differences: list[str]
    pin_errors: list[str]
    error: str | None = None
    canonical_difference: str | None = None
    unchecked: list[str] = field(default_factory=list)

    @property
    def status(self) -> str:
        if self.error or self.plan_differences or self.pin_errors \
                or self.canonical_difference:
            return 'fail'
        return 'unchecked' if self.fragment.stub else 'ok'

    @property
    def ok(self) -> bool:
        return self.status == 'ok'


def compile_fragment(text: str, store: PinStore) -> tuple[dict, list[str], Any]:
    """Compile a fragment from its text and the pin store alone.

    Returns (compiled values, pin errors, parsed document).  Every
    `@![pin#h] Q.name` binds Q.name to the store's value for `h`; a label
    that is not the PinId of the value the corpus gave `Q.name` is a pin
    error (checked against the store's name table).
    """
    from bootstrap.glass_ir_parse import parse_glass_ir
    doc = parse_glass_ir(text, f'<fragment {text.splitlines()[1][11:]}>')
    pin_errors = []
    pre: dict[str, Any] = {}
    for p in doc.pins:
        try:
            full, val = store.resolve(p.pin)
        except KeyError as e:
            pin_errors.append(str(e))
            continue
        if store.by_name.get(p.name, '').startswith(p.pin.lower()) is False:
            pin_errors.append(f'pin#{p.pin} is not the PinId of {p.name}')
        pre[p.name] = val
    for name in _pin_ref_names(doc.program):
        try:
            _full, val = store.resolve(name[4:])
        except KeyError as e:
            pin_errors.append(str(e))
            continue
        pre[name] = val
    # supporting declarations from other modules: compile them in their own
    # module, for their constructors, class tables and values
    by_mod: dict[str, list] = {}
    for d in doc.program.decls:
        by_mod.setdefault(doc.decl_modules.get(id(d), doc.module), []).append(d)
    class_methods: dict = {}
    defaults: dict = {}
    constraints: dict = {}
    con_info: dict = {}
    for m, ds in by_mod.items():
        if m == doc.module:
            continue
        c = Compiler(module=m, explicit_dicts=True, pre_compiled=dict(pre))
        pre.update(c.compile(A.Program(ds, doc.program.loc)))
        for cfq, methods in c._class_methods.items():
            mod = cfq.rsplit('.', 1)[0]
            class_methods[cfq] = {f'{mod}.{x}' for x in methods}
        defaults.update(c._class_defaults)
        constraints.update(c._class_constraints)
        con_info.update(c.con_info)
    home = Compiler(module=doc.module, explicit_dicts=True, pre_compiled=pre,
                    pre_class_methods=class_methods, pre_class_defaults=defaults,
                    pre_class_constraints=constraints, pre_con_info=con_info)
    compiled = home.compile(A.Program(by_mod.get(doc.module, []), doc.program.loc))
    return compiled, pin_errors, doc


def check_fragment(fr: Fragment, mb, store: PinStore) -> FragmentCheck:
    """The PLAN layer: compile the text against the store, and check the
    labels, statuses and types it shows.  `FragmentRenderer.verify` adds
    the comparison with the canonical fragment, which sees the slots PLAN
    forgets."""
    if fr.stub:                                  # nothing to compile (spec §7.4)
        return FragmentCheck(fr, [], [], None, unchecked=['stub'])
    try:
        if fr.parts and fr.text != fr.parts[0]:
            raise ValueError('the fragment text is not its first part')
        compiled, pin_errors, doc = compile_fragment(fr.full_text(), store)
    except Exception as e:
        return FragmentCheck(fr, [], [], f'{type(e).__name__}: {e}')
    for name, label in doc.pin_labels.items():
        fq = f'{doc.module}.{name}'
        if not store.by_name.get(fq, '').startswith(label.lower()):
            pin_errors.append(f'[pin#{label}] is not the PinId of {fq}')
    bad = [v for v in fr.values if compiled.get(v) != mb.compiled.get(v)]
    pin_errors += check_statuses(doc)
    unchecked = []
    if mb.type_env:
        pin_errors += check_types(doc, mb.type_env)
    else:
        unchecked.append(f'types: {mb.module} does not typecheck')
    return FragmentCheck(fr, bad, pin_errors, unchecked=unchecked)


def canonical_difference(given: str, canonical: str) -> str | None:
    """Where `given` differs from `canonical` once both are parsed and
    locations dropped (layout and comments do not count), or None."""
    from bootstrap.glass_ir_parse import parse_glass_ir
    from bootstrap.glass_ir_roundtrip import strip_locs, first_difference

    def norm(text):
        doc = parse_glass_ir(text)
        return (strip_locs(doc.meta), strip_locs(doc.pins), sorted(doc.pin_labels.items()),
                [(doc.decl_modules.get(id(d)), strip_locs(d)) for d in doc.program.decls],
                doc.written_names)        # qualifiers the AST drops
    try:
        g = norm(given)
    except Exception as e:
        return f'does not parse: {e}'
    return first_difference(g, norm(canonical), 'fragment')


# ---------------------------------------------------------------------------
# Checks beyond PLAN: proof statuses and types
# ---------------------------------------------------------------------------

def check_statuses(doc) -> list[str]:
    """Every contract clause must show the status the bootstrap computes
    (`BOOTSTRAP_PROOF_STATUS`): Glass IR must not claim `Proven` for a
    clause nothing discharged (spec/01-glass-ir.md §6.2)."""
    from bootstrap.glass_ir_text import BOOTSTRAP_PROOF_STATUS
    out = []
    for d in doc.program.decls:
        if isinstance(d, A.DeclLet):
            for c in d.contracts or []:
                if c.status != BOOTSTRAP_PROOF_STATUS:
                    out.append(f'{doc.module}.{d.name}: contract {c.kind} shows '
                               f'{c.status}, the bootstrap computes '
                               f'{BOOTSTRAP_PROOF_STATUS}')
    return out


def check_types(doc, type_env: dict) -> list[str]:
    """Each `let`'s type, read back from the text, must be the type the
    checker inferred (constraints aside: Glass IR shows them as dictionary
    parameters, which lowering turns back into constraints)."""
    from bootstrap.typecheck import TypeChecker, Scheme
    tc = TypeChecker(doc.module, '<glass-ir>')
    out = []
    for d in doc.program.decls:
        if not isinstance(d, A.DeclLet) or d.type_ann is None:
            continue
        fq = f'{doc.module}.{d.name}'
        orig = type_env.get(fq)
        if orig is None:
            continue
        try:
            got = tc.ast_to_scheme(d.type_ann)
        except Exception as e:
            out.append(f'{fq}: type does not read back: {e}')
            continue
        a = render_scheme(Scheme(got.vars, got.body))
        b = render_scheme(Scheme(orig.vars, orig.body))
        if a != b:
            out.append(f'{fq}: Glass IR type {a!r}, checker {b!r}')
    return out


def _pin_ref_names(node: Any, out: set | None = None) -> set:
    out = set() if out is None else out
    if isinstance(node, A.ExprVar) and node.name.parts[0].startswith('pin#'):
        out.add(node.name.parts[0])
    elif isinstance(node, (list, tuple)):
        for x in node:
            _pin_ref_names(x, out)
    elif dataclasses.is_dataclass(node) and not isinstance(node, type):
        for f in dataclasses.fields(node):
            if f.name != 'loc':
                _pin_ref_names(getattr(node, f.name), out)
    return out
