"""
Glass IR mode front end (spec/01-glass-ir.md §2.3, §3.1, §8).

A text is in Glass IR mode when it begins with a `FragmentMeta` header:

    -- Snapshot: pin#<hex>
    -- Source: <QualName>:<line>:<col>
    -- Budget: <nat> tokens        (optional)

The lexer drops comments, so the header is read here, from the text,
before lexing.  The module of the fragment is the `Source` name without
its last component.  Every declared name is qualified; a supporting
declaration carries its own module, which is recorded per declaration
(`GlassIRDocument.decl_modules`) and need not be the focus's.  The
rest of the text is parsed by `bootstrap.parser.Parser` in Glass IR mode
into a resolved-form `Program` (the same shape `bootstrap.scope.resolve`
produces), so it goes straight to codegen.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from bootstrap.ast import Program
from bootstrap.lexer import lex, Loc
from bootstrap.parser import Parser, ParseError, GirPinDecl

_SNAPSHOT = re.compile(r'--\s*Snapshot:\s*pin#([0-9a-fA-F]+)\s*$')
_SOURCE = re.compile(r'--\s*Source:\s*([A-Za-z_][A-Za-z0-9_.]*):(\d+):(\d+)'
                     r'(?::(\d+):(\d+))?\s*$')
_BUDGET = re.compile(r'--\s*Budget:\s*(\d+)\s+tokens\s*$')


@dataclass
class FragmentMeta:
    snapshot: str            # hex
    source: str              # QualName of the focus
    line: int
    col: int
    budget: int | None


@dataclass
class GlassIRDocument:
    meta: FragmentMeta
    module: str
    program: Program                      # resolved form, no pin decls
    pins: list[GirPinDecl] = field(default_factory=list)
    pin_labels: dict[str, str] = field(default_factory=dict)  # let short name → hex
    decl_modules: dict = field(default_factory=dict)          # id(decl) → module
    written_names: list = field(default_factory=list)         # parser.written_names


def is_glass_ir(text: str) -> bool:
    """Whether `text` begins with a FragmentMeta header (§8.1)."""
    for line in text.splitlines():
        if line.strip():
            return bool(_SNAPSHOT.match(line.strip()))
    return False


def read_meta(text: str, filename: str = '<glass-ir>') -> FragmentMeta:
    lines = [l.strip() for l in text.splitlines()]
    lines = [l for l in lines if l]
    if not lines or not _SNAPSHOT.match(lines[0]):
        raise ParseError('Glass IR: missing "-- Snapshot: pin#…" header', Loc(filename, 1, 1))
    snap = _SNAPSHOT.match(lines[0]).group(1)
    if len(lines) < 2 or not _SOURCE.match(lines[1]):
        raise ParseError('Glass IR: missing "-- Source: Name:line:col" header', Loc(filename, 2, 1))
    m = _SOURCE.match(lines[1])
    budget = None
    if len(lines) > 2 and _BUDGET.match(lines[2]):
        budget = int(_BUDGET.match(lines[2]).group(1))
    return FragmentMeta(snap, m.group(1), int(m.group(2)), int(m.group(3)), budget)


def parse_glass_ir(text: str, filename: str = '<glass-ir>',
                   class_methods: dict | None = None) -> GlassIRDocument:
    """Parse a Glass IR fragment into its metadata, pins and program.

    `class_methods` (class FQ → method names) names the classes the text
    may use without declaring them; a class the text declares is read
    from its declaration.  A projection `d.m` must name a method of `d`'s
    class."""
    meta = read_meta(text, filename)
    if '.' not in meta.source:
        raise ParseError(f'Glass IR: Source {meta.source!r} is not qualified', Loc(filename, 2, 1))
    module = meta.source.rsplit('.', 1)[0]
    parser = Parser(lex(text, filename), filename, glass_ir=True, module=module)
    prog = parser.parse_program()
    pins = [d for d in prog.decls if isinstance(d, GirPinDecl)]
    decls = [d for d in prog.decls if not isinstance(d, GirPinDecl)]
    doc = GlassIRDocument(meta, module, Program(decls, prog.loc), pins,
                          dict(parser.pin_labels))
    doc.written_names = list(parser.written_names)
    lower_dictionaries(doc, parser, class_methods or {})
    doc.decl_modules = {id(new): parser.decl_modules.get(id(old), module)
                        for old, new in zip(decls, doc.program.decls)}
    return doc


# ---------------------------------------------------------------------------
# Lowering explicit dictionaries to the form codegen compiles
# ---------------------------------------------------------------------------
#
# Glass IR shows a constrained definition's dictionaries as named
# parameters `(d : C τ)`, its uses of their methods as `d.m` and its
# passing of them as `[d]`.  The bootstrap ABI passes one PLAN parameter
# per method of each constraint after superclass expansion: a let binds
# them per (class, type variable) as `C#v#m`, an instance binds its
# context by the method's FQ name (codegen `_compile_constrained_let`,
# `_compile_inst`).  Lowering rewrites the explicit form into the
# constrained form codegen compiles:
#
#   let f : ∀ a. (d : C a) → τ = λ d x… → … d.m … g [d] …
#     ⇒ let f : ∀ a. C a => τ = λ x… → … C#a#m … g [C#a] …
#   instance (d : C a) => D T { m = … d.m … g [d] … }
#     ⇒ instance C a => D T { m = … C_module.m … g [C#] … }
#   instance (d : C a), (e : C b) => D (T a b) { m = … d.m … [e] … }
#     ⇒ instance C a, C b => D (T a b) { m = … C#a#m … [C#b] … }
#
# and, inside an instance of D at T, a reference to that instance's own
# method global `X.inst_D_T_m` back to the class method `D_module.m`
# (codegen's self / sibling binding).  `[X.inst_C_T]` arguments are kept:
# `Compiler(explicit_dicts=True)` expands them (codegen.py).

import dataclasses as _dc

from bootstrap import ast as _A


def _lower_expr(e: Any, proj: dict, own: dict) -> Any:
    """`proj`: dict name → (class FQ, its methods, its type variable, or
    None for an instance's context); `own`: instance global → class
    method FQ."""
    if isinstance(e, _A.ExprDictProj):
        if e.dict_name not in proj:
            raise ParseError(f'Glass IR: {e.dict_name}.{e.method}: no dictionary '
                             f'parameter {e.dict_name!r}', e.loc)
        cfq, methods, var = proj[e.dict_name]
        if e.method not in methods:
            raise ParseError(f'Glass IR: {e.dict_name}.{e.method}: {cfq} has no '
                             f'method {e.method!r}', e.loc)
        if var is not None:
            fq = f'{cfq}#{var}#{e.method}'
        else:
            fq = f'{cfq.rsplit(".", 1)[0]}.{e.method}'
        return _A.ExprVar(_A.QualName(fq.split('.'), e.loc), e.loc)
    if (isinstance(e, _A.ExprDictArg) and isinstance(e.expr, _A.ExprVar)
            and len(e.expr.name.parts) == 1 and e.expr.name.parts[0] in proj):
        cfq, _methods, var = proj[e.expr.name.parts[0]]
        marker = f'{cfq}#{var or ""}'
        return _A.ExprDictArg(_A.ExprVar(_A.QualName(marker.split('.'), e.loc), e.loc),
                              e.loc)
    if isinstance(e, _A.ExprPinRef):
        return _A.ExprVar(_A.QualName([f'pin#{e.pin}'], e.loc), e.loc)
    if isinstance(e, _A.ExprVar):
        fq = '.'.join(e.name.parts)
        if fq in own:
            return _A.ExprVar(_A.QualName(own[fq].split('.'), e.name.loc), e.loc)
        return e
    if isinstance(e, list):
        return [_lower_expr(x, proj, own) for x in e]
    if isinstance(e, tuple):
        return tuple(_lower_expr(x, proj, own) for x in e)
    if _dc.is_dataclass(e) and not isinstance(e, type):
        changes = {}
        for f in _dc.fields(e):
            if f.name in ('loc', 'pattern', 'params', 'arg_pats', 'type_ann', 'type_'):
                continue
            v = getattr(e, f.name)
            nv = _lower_expr(v, proj, own)
            if nv is not v:
                changes[f.name] = nv
        return _dc.replace(e, **changes) if changes else e
    return e


def _split_dicts(ty: Any) -> tuple[list, Any]:
    """Leading `(d : C τ) →` parameters of a type, and the rest (under ∀)."""
    if isinstance(ty, _A.TyForall):
        ds, rest = _split_dicts(ty.body)
        return ds, _A.TyForall(ty.vars, rest, ty.loc)
    ds = []
    while isinstance(ty, _A.TyArr) and isinstance(ty.from_, _A.TyDict):
        ds.append(ty.from_)
        ty = ty.to_
    return ds, ty


def _constrain(ty: Any, ds: list) -> Any:
    cs = [(d.class_name.rsplit('.', 1)[-1], d.args) for d in ds]
    if isinstance(ty, _A.TyForall):
        return _A.TyForall(ty.vars, _A.TyConstrained(cs, ty.body, ty.loc), ty.loc)
    return _A.TyConstrained(cs, ty, getattr(ty, 'loc', None))


def lower_dictionaries(doc: GlassIRDocument, parser: Parser,
                       class_methods: dict) -> None:
    class_members = {k: set(v) for k, v in class_methods.items()}
    for d in doc.program.decls:
        if isinstance(d, _A.DeclClass):
            fq = f'{parser.decl_modules.get(id(d), doc.module)}.{d.name}'
            class_members[fq] = {m.name for m in d.members if hasattr(m, 'name')}

    def projections(dicts):
        """dict name → (class FQ, its methods, type variable or None)."""
        out = {}
        for name, cfq, var in dicts:
            if cfq not in class_members:
                raise ParseError(f'Glass IR: dictionary {name!r} has class {cfq!r}, '
                                 f'which is not declared', doc.program.loc)
            out[name] = (cfq, class_members[cfq], var)
        return out

    def dict_var(name, args):
        if len(args) == 1 and isinstance(args[0], _A.TyVar):
            return str(args[0].name)
        raise ParseError(f'Glass IR: dictionary {name!r} must constrain one '
                         f'type variable', doc.program.loc)

    decls = []
    for d in doc.program.decls:
        if isinstance(d, _A.DeclLet) and d.type_ann is not None:
            ds, rest = _split_dicts(d.type_ann)
            if ds:
                body = d.body
                names = [x.name for x in ds]
                if not (isinstance(body, _A.ExprLam) and
                        [getattr(p, 'name', None) for p in body.params[:len(ds)]] == names):
                    raise ParseError(f'Glass IR: {d.name} must bind its dictionaries '
                                     f'{names} first', d.loc)
                params = body.params[len(ds):]
                body = _A.ExprLam(params, body.body, body.loc) if params else body.body
                proj = projections([(x.name, x.class_name, dict_var(x.name, x.args))
                                    for x in ds])
                d = _dc.replace(d, type_ann=_constrain(rest, ds),
                                body=_lower_expr(body, proj, {}))
        elif isinstance(d, _A.DeclInst) and id(d) in parser.gir_inst_dicts:
            class_fq, dicts = parser.gir_inst_dicts[id(d)]
            # A context over one type variable is bound by method name; one
            # over several (an applied head) per (class, variable), as a
            # let's are (codegen `_compile_inst`).
            vs = {dict_var(name, args) for name, _cfq, args in dicts}
            proj = projections([(name, cfq, dict_var(name, args) if len(vs) > 1
                                 else None) for name, cfq, args in dicts])
            cmod = class_fq.rsplit('.', 1)[0]
            type_key = _type_key(d.type_args[0]) if d.type_args else 'Unknown'
            bundle = f'{parser.decl_modules.get(id(d), doc.module)}.inst_{d.class_name}_{type_key}'
            own = {f'{bundle}_{m.name}': f'{cmod}.{m.name}' for m in d.members}
            members = [_dc.replace(m, body=_lower_expr(m.body, proj, own))
                       for m in d.members]
            d = _dc.replace(d, members=members)
        if isinstance(d, _A.DeclLet):
            d = _dc.replace(d, body=_lower_expr(d.body, {}, {}))
        elif isinstance(d, _A.DeclInst):
            d = _dc.replace(d, members=[_dc.replace(m, body=_lower_expr(m.body, {}, {}))
                                        for m in d.members])
        decls.append(d)
    doc.program = Program(decls, doc.program.loc)


def _type_key(t: Any) -> str:
    if hasattr(t, 'fun'):
        return _type_key(t.fun)
    if hasattr(t, 'name'):
        n = t.name
        return n.parts[-1] if hasattr(n, 'parts') else str(n)
    return str(t)
