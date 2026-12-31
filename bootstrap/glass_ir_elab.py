"""
Glass IR elaboration: turn what codegen decided into explicit syntax.

The resolved AST leaves some decisions implicit; codegen makes them while
it emits PLAN.  With `Compiler(record_elaboration=True)` it records them
in an `ElabLog` (bootstrap/codegen.py), and this module rewrites the
resolved AST so Glass IR shows them (spec/01-glass-ir.md §1.3, §4).
"""

from __future__ import annotations

from typing import Any, Callable

from bootstrap.scope import (BindingType, BindingExtType, BindingClass,
                             BindingCon)


def qualifiers(module: str, scope_env: Any) -> tuple[Callable[[str], str],
                                                      Callable[[str], str]]:
    """(qualify_type, qualify_class): map a short type / class name as it
    appears in a declaration slot the resolver leaves unresolved to its
    fully-qualified name, using the module's scope environment.  Names
    with no binding (builtins such as `Nat`, type variables) stay as they
    are."""
    types: dict[str, list[str]] = {}
    classes: dict[str, list[str]] = {}
    for fq, b in getattr(scope_env, 'bindings', {}).items():
        short = fq.rsplit('.', 1)[-1]
        if isinstance(b, (BindingType, BindingExtType)):
            types.setdefault(short, []).append(fq)
        elif isinstance(b, BindingClass):
            classes.setdefault(short, []).append(fq)

    def pick(table: dict, short: str) -> str:
        if '.' in short:
            return short
        cands = table.get(short, [])
        local = f'{module}.{short}'
        if local in cands:
            return local
        if len(cands) == 1:
            return cands[0]
        return short

    return (lambda s: pick(types, s)), (lambda s: pick(classes, s))


# ---------------------------------------------------------------------------
# Dictionary elaboration
# ---------------------------------------------------------------------------

import dataclasses
import re

from bootstrap import ast as A


class ElaborationError(Exception):
    """Codegen did something the Glass IR dictionary syntax cannot express
    truthfully; the renderer refuses rather than print a fiction."""



@dataclasses.dataclass
class GirDict:
    """One dictionary parameter: `(name : class_fq args…)`."""
    name: str
    class_fq: str
    args: list
    method_fqs: list          # the flat method parameters it stands for


@dataclasses.dataclass
class GirInstance:
    """An instance whose constraints are named dictionary parameters."""
    decl: Any                 # the (elaborated) DeclInst
    class_fq: str
    dicts: list               # [GirDict]


@dataclasses.dataclass
class ElaboratedLet:
    decl: Any                 # the elaborated DeclLet
    dicts: list               # [GirDict], in parameter order


def _snake(name: str) -> str:
    return re.sub(r'(?<!^)(?=[A-Z])', '_', name).lower()


def _local_names(node: Any, out: set | None = None) -> set:
    """Every variable name bound or used unqualified in `node`, so a
    generated dictionary name cannot shadow or be shadowed by one."""
    out = set() if out is None else out
    if isinstance(node, A.PatVar):
        out.add(node.name)
    elif isinstance(node, A.ExprVar) and len(node.name.parts) == 1:
        out.add(node.name.parts[0])
    elif isinstance(node, (list, tuple)):
        for x in node:
            _local_names(x, out)
    elif dataclasses.is_dataclass(node) and not isinstance(node, type):
        for f in dataclasses.fields(node):
            if f.name != 'loc':
                _local_names(getattr(node, f.name), out)
    return out


def _global_names(node: Any, out: set | None = None) -> set:
    """The qualified names `node` refers to."""
    out = set() if out is None else out
    if isinstance(node, A.ExprVar) and len(node.name.parts) > 1:
        out.add('.'.join(node.name.parts))
    elif isinstance(node, (list, tuple)):
        for x in node:
            _global_names(x, out)
    elif dataclasses.is_dataclass(node) and not isinstance(node, type):
        for f in dataclasses.fields(node):
            if f.name != 'loc':
                _global_names(getattr(node, f.name), out)
    return out


def _dict_names(entries, used: set) -> list:
    out = []
    for class_fq, type_args, method_fqs in entries:
        short = class_fq.rsplit('.', 1)[-1]
        tail = '_'.join(t.name for t in type_args if isinstance(t, A.TyVar)) or 'd'
        base = f'{_snake(short)}_{tail}'
        name, k = base, 1
        while name in used:
            k += 1
            name = f'{base}{k}'
        used.add(name)
        out.append(GirDict(name, class_fq, list(type_args), list(method_fqs)))
    return out


def _dict_map(dl: list, kind: str) -> dict:
    """Dictionary names in scope: by method fq (an instance body's by-name
    uses), and by ('dict', class, var) for a let's parameters or
    ('ctx', class) for an instance's context (uses through evidence)."""
    out: dict = {m: g.name for g in dl for m in g.method_fqs}
    for g in dl:
        var = next((t.name for t in g.args if isinstance(t, A.TyVar)), None)
        out[('dict', g.class_fq, var)] = g.name
        if kind == 'ctx':
            # An instance context over one variable is found by class
            # alone; over several (an applied head), by (class, var).
            out.setdefault(('ctx', g.class_fq), g.name)
    return out


class Elaborator:
    """Rewrites one module's resolved declarations using the ElabLog of
    the compile that produced its PLAN."""

    def __init__(self, compiler: Any, module: str, defined: dict | None = None):
        """`defined`: FQ → value of every global the module was compiled
        against or defines (pre_compiled plus its own output)."""
        self.c = compiler
        self.log = compiler.elab
        self.module = module
        self.defined = defined if defined is not None else dict(compiler.compiled)
        self.method_classes: dict[str, str] = {}   # method fq → class fq
        for class_fq, methods in compiler._class_methods.items():
            mod = class_fq.rsplit('.', 1)[0]
            for m in methods:
                self.method_classes[f'{mod}.{m}'] = class_fq

    # -- canonical names ------------------------------------------------------

    def canonical_global(self, fq: str, val: Any) -> str:
        """The name a global value is known by.  A class-method name that
        compiled to a global (codegen binds `Class.m` to an instance's
        method while compiling the instance) is shown as that instance's
        method global."""
        if fq not in self.method_classes:
            return fq
        if fq in self.defined and self.defined[fq] is val:
            # A real definition that shares its name with a class method
            # (`class Add a { add }` beside `let add`, issue #128).
            return fq
        cands = [k for k, v in self.c.env.globals.items()
                 if v is val and '.inst_' in k]
        if not cands:
            raise ElaborationError(
                f'class method {fq!r} compiled to a value with no instance name')
        cands.sort(key=lambda k: (k.count('_') < 3, k))
        return cands[0]

    # -- expressions ----------------------------------------------------------

    def expr(self, e: Any, dicts: dict, inst: tuple | None) -> Any:
        """`dicts`: method fq → dict name in scope.  `inst`: (bundle, class
        module) of the enclosing instance, for self/sibling references."""
        rec = (lambda x: self.expr(x, dicts, inst))
        if isinstance(e, A.ExprVar):
            kind = self.log.vars.get(id(e))
            fq = str(e.name)
            if kind is None:
                return e
            k, name, val = kind
            if k == 'method':
                # A class method whose dictionary codegen chose by type.
                return self.method_use(e, val, dicts)
            if k == 'dicts':
                # A constrained global used as a value, with its dictionaries.
                out: Any = e
                for ev in val:
                    out = A.ExprApp(out, A.ExprDictArg(
                        self.dict_expr(ev, dicts, e.loc), e.loc), e.loc)
                return out
            if k == 'local' and fq in dicts:
                return A.ExprDictProj(dicts[fq], fq.rsplit('.', 1)[-1], e.loc)
            if k == 'global':
                canon = self.canonical_global(fq, val)
                if canon != fq:
                    return A.ExprVar(A.QualName(canon.split('.'), e.name.loc), e.loc)
            if k == 'self' and fq in self.method_classes and inst is not None:
                bundle, _cmod = inst
                return A.ExprVar(A.QualName(
                    f'{bundle}_{fq.rsplit(".", 1)[-1]}'.split('.'), e.name.loc), e.loc)
            return e
        if isinstance(e, A.ExprApp):
            call = self.log.calls.get(id(e))
            if call is not None:
                args = []
                node = e
                while isinstance(node, A.ExprApp):
                    args.append(node.arg)
                    node = node.fun
                args.reverse()
                head = rec(node)
                out = head
                for ev in call:
                    out = A.ExprApp(out, A.ExprDictArg(
                        self.dict_expr(ev, dicts, e.loc), e.loc), e.loc)
                for a in args:
                    out = A.ExprApp(out, rec(a), e.loc)
                return out
            return A.ExprApp(rec(e.fun), rec(e.arg), e.loc)
        return _map_children(e, rec)

    def dict_expr(self, ev: tuple, dicts: dict, loc) -> Any:
        """The expression inside `[…]` for dictionary evidence `ev`
        (codegen `_resolve_dict`): a dictionary parameter's name, or an
        instance applied to the dictionaries its context takes."""
        if ev[0] == 'param':
            _k, class_fq, var, _names = ev
            name = dicts.get(('dict', class_fq, var)) or dicts.get(('ctx', class_fq))
            if name is None:
                raise ElaborationError(f'no dictionary parameter for {class_fq} {var}')
            return A.ExprVar(A.QualName([name], loc), loc)
        _k, class_fq, keys, subs = ev
        out: Any = A.ExprVar(A.QualName(self.bundle(class_fq, keys).split('.'), loc), loc)
        for sub in subs:
            out = A.ExprApp(out, A.ExprDictArg(self.dict_expr(sub, dicts, loc), loc), loc)
        return out

    def method_use(self, e: Any, ev: tuple, dicts: dict) -> Any:
        """A class method used through evidence: `d.m` for a parameter,
        the instance's method global (applied to its context's
        dictionaries) for an instance."""
        method = str(e.name).rsplit('.', 1)[-1]
        if ev[0] == 'param':
            name = self.dict_expr(ev, dicts, e.loc).name.parts[0]
            return A.ExprDictProj(name, method, e.loc)
        _k, class_fq, keys, subs = ev
        methods = self.c._class_methods.get(class_fq, [])
        key = keys[methods.index(method)]
        out: Any = A.ExprVar(A.QualName(key.split('.'), e.loc), e.loc)
        for sub in subs:
            out = A.ExprApp(out, A.ExprDictArg(self.dict_expr(sub, dicts, e.loc), e.loc), e.loc)
        return out

    def bundle(self, class_fq: str, chosen: list) -> str:
        """`X.inst_C_T` such that expanding it gives exactly `chosen`."""
        short = class_fq.rsplit('.', 1)[-1]
        methods = self.c._class_methods.get(class_fq, [short])
        bundles = set()
        for key, m in zip(chosen, methods):
            if key.endswith(f'_{m}') and key.count('_') >= 3:
                bundles.add(key[:-len(m) - 1])
            else:
                bundles.add(key)
        if len(bundles) != 1 or len(chosen) != len(methods):
            raise ElaborationError(
                f'dictionaries {chosen} for {class_fq} are not one instance')
        return bundles.pop()

    # -- declarations ---------------------------------------------------------

    def check_class_defaults(self, d: Any) -> None:
        """Refuse a class whose default method bodies need a dictionary.

        A default is one AST compiled once per instance that uses it, so
        the dictionaries codegen passes inside it are not a property of the
        AST and are not recorded.  Printing the default would show the call
        without them.  Methods of the class itself are fine: codegen binds
        them to the instance's own methods."""
        class_fq = f'{self.module}.{d.name}'
        for m in d.members:
            body = getattr(m, 'default', None)
            if body is None:
                continue
            for fq in sorted(_global_names(body)):
                other = self.method_classes.get(fq)
                if fq in self.c._constrained_lets or (other and other != class_fq):
                    raise ElaborationError(
                        f'{class_fq}.{m.name}: the default calls {fq}, which takes '
                        f'a dictionary; Glass IR cannot show which one each '
                        f'instance passes')

    def decl(self, d: Any) -> Any:
        if isinstance(d, A.DeclClass):
            self.check_class_defaults(d)
            return d
        if isinstance(d, A.DeclLet):
            fq = f'{self.module}.{d.name}'
            entries = self.log.lets.get(fq)
            if entries is None:
                return ElaboratedLet(dataclasses.replace(
                    d, body=self.expr(d.body, {}, None)), [])
            dl = _dict_names(entries, _local_names(d.body))
            dmap = _dict_map(dl, 'dict')
            body = self.expr(d.body, dmap, None)
            binders = [A.PatVar(g.name, d.loc) for g in dl]
            if isinstance(body, A.ExprLam):
                body = A.ExprLam(binders + list(body.params), body.body, body.loc)
            else:
                body = A.ExprLam(binders, body, d.loc)
            return ElaboratedLet(dataclasses.replace(d, body=body), dl)
        if isinstance(d, A.DeclInst):
            class_fq = self.c._resolve_class_fq(d.class_name)
            type_key = self.c._typearg_key(d.type_args[0]) if d.type_args else 'Unknown'
            bundle = f'{self.module}.inst_{d.class_name}_{type_key}'
            entries = self.log.insts.get(id(d), [])
            dl = _dict_names(entries, _local_names([m.body for m in d.members]))
            dmap = _dict_map(dl, 'ctx')
            inst = (bundle, class_fq.rsplit('.', 1)[0])
            members = [dataclasses.replace(m, body=self.expr(m.body, dmap, inst))
                       for m in d.members]
            return GirInstance(dataclasses.replace(d, members=members), class_fq, dl)
        return d


def _map_children(e: Any, f) -> Any:
    """Rebuild `e` with `f` applied to every child expression (patterns,
    types and names untouched)."""
    if isinstance(e, A.ExprLam):
        return A.ExprLam(e.params, f(e.body), e.loc)
    if isinstance(e, A.ExprLet):
        return A.ExprLet(e.pattern, e.type_ann, f(e.rhs), f(e.body), e.loc)
    if isinstance(e, A.ExprMatch):
        return A.ExprMatch(f(e.scrutinee),
                           [(p, f(g) if g is not None else None, f(b)) for p, g, b in e.arms],
                           e.loc)
    if isinstance(e, A.ExprHandle):
        arms = []
        for a in e.arms:
            arms.append(dataclasses.replace(a, body=f(a.body)))
        return A.ExprHandle(f(e.comp), arms, e.loc)
    if isinstance(e, A.ExprIf):
        return A.ExprIf(f(e.cond), f(e.then_), f(e.else_), e.loc)
    if isinstance(e, A.ExprTuple):
        return A.ExprTuple([f(x) for x in e.elems], e.loc)
    if isinstance(e, A.ExprPin):
        return A.ExprPin(e.name, e.type_ann, f(e.rhs), f(e.body), e.loc)
    if isinstance(e, A.ExprDo):
        return A.ExprDo(e.name, f(e.rhs), f(e.body), e.loc)
    if isinstance(e, A.ExprFix):
        return A.ExprFix(f(e.lam), e.loc)
    if isinstance(e, A.ExprOp):
        return A.ExprOp(e.op, f(e.lhs), f(e.rhs), e.loc)
    if isinstance(e, A.ExprUnary):
        return A.ExprUnary(e.op, f(e.operand), e.loc)
    if isinstance(e, A.ExprAnn):
        return A.ExprAnn(f(e.expr), e.type_, e.loc)
    if isinstance(e, A.ExprWith):
        return A.ExprWith(f(e.expr), f(e.dict_), [f(x) for x in e.extra_args], e.loc)
    if isinstance(e, A.ExprApp):
        return A.ExprApp(f(e.fun), f(e.arg), e.loc)
    return e
