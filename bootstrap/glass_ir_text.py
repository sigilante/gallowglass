"""
Glass IR text: a printer for the resolved (kernel-form) AST.

`bootstrap.scope.resolve` already lowers the surface language: names are
fully qualified, or-patterns are split into arms, guards become nested
`if`s, list literals become `Cons`/`Nil`, records become one-constructor
types.  The resolved AST is what codegen compiles, so it is what Glass IR
shows (spec/01-glass-ir.md §1.1: "what did the compiler actually do?").

The printer is meant to be the inverse of `bootstrap.parser` in Glass IR
mode (`bootstrap.glass_ir_parse.parse_glass_ir`): parsing `print(P)`
should give back `P`, ignoring source locations.  What is checked is
weaker: `glass_ir_roundtrip` requires the reparsed program to compile to
the same PLAN, on the prelude and the Phase G3 fixtures, and only reports
a structural difference (one corpus module has one).

Printing rules:

* Every compound subexpression in an operand, argument or scrutinee
  position is parenthesised.  Positions the grammar already delimits (a
  `let` right-hand side, a lambda body, a branch, an arm body) are not.
  Extra parentheses never change the parsed AST.
* Declared names (`let`, `type` and its constructors, `eff`, `class`,
  `instance`) are written fully qualified.  So are the class and type
  names in an instance head and the type names in constructor fields;
  the parser lowers them back to the short forms the resolved AST keeps
  in those slots (codegen builds instance globals such as
  `M.inst_Eq_Nat_eq` from them).
* Text literals are escaped exactly as `bootstrap.lexer` reads them.
"""

from __future__ import annotations

from typing import Any

from bootstrap import ast as A


class GlassIRPrintError(Exception):
    """A resolved-AST shape the Glass IR printer cannot express."""


# The proof status the bootstrap computes for every contract clause: it has
# no solver, so nothing is discharged (spec/05-type-system.md §10).  Glass IR
# shows this, not the status the source wrote (spec/01-glass-ir.md §6.2).
BOOTSTRAP_PROOF_STATUS = 'Deferred(NoSolver)'


# ---------------------------------------------------------------------------
# Literals
# ---------------------------------------------------------------------------

_ESCAPES = {'\n': '\\n', '\r': '\\r', '\t': '\\t', '\\': '\\\\', '"': '\\"',
            '\0': '\\0'}


def escape_text(s: str) -> str:
    """Escape `s` as the body of a `"..."` literal (bootstrap.lexer rules)."""
    out = []
    for i, ch in enumerate(s):
        if ch in _ESCAPES:
            out.append(_ESCAPES[ch])
        elif ch == '#' and i + 1 < len(s) and s[i + 1] == '{':
            out.append('\\x23')           # `#{` would start interpolation
        elif ord(ch) < 0x20 or ord(ch) == 0x7f:
            out.append(f'\\x{ord(ch):02x}')
        else:
            out.append(ch)
    return ''.join(out)


def _qn(name: Any) -> str:
    if isinstance(name, A.QualName):
        return '.'.join(name.parts)
    return str(name)


# ---------------------------------------------------------------------------
# Printer
# ---------------------------------------------------------------------------

class Printer:
    """Prints resolved declarations of one module as Glass IR text.

    `qualify_type(short)` maps a type name as it appears in a declaration
    (constructor fields, instance heads) to its fully-qualified form;
    `qualify_class(short)` does the same for class names.  Both default
    to the identity.
    """

    def __init__(self, module: str, qualify_type=None, qualify_class=None):
        self.module = module
        self.qualify_type = qualify_type or (lambda s: s)
        self.qualify_class = qualify_class or (lambda s: s)

    # -- expressions --------------------------------------------------------

    _ATOMS = (A.ExprVar, A.ExprNat, A.ExprText, A.ExprRawText, A.ExprBytes,
              A.ExprHexBytes, A.ExprUnit, A.ExprTuple, A.ExprDictArg,
              A.ExprDictProj, A.ExprPinRef)

    def arg(self, e: Any, ind: int) -> str:
        """`e` in an argument / operand / scrutinee position."""
        s = self.expr(e, ind)
        if isinstance(e, self._ATOMS) and not (
                isinstance(e, A.ExprText) and not isinstance(e.value, str)):
            return s
        return f'({s})'

    def expr(self, e: Any, ind: int = 0) -> str:
        pad = '  ' * (ind + 1)
        if isinstance(e, A.ExprVar):
            return _qn(e.name)
        if isinstance(e, A.ExprDictArg):
            return f'[{self.expr(e.expr, ind)}]'
        if isinstance(e, A.ExprDictProj):
            return f'{e.dict_name}.{e.method}'
        if isinstance(e, A.ExprPinRef):
            return f'pin#{e.pin}'
        if isinstance(e, A.ExprNat):
            return str(e.value)
        if isinstance(e, A.ExprText):
            if isinstance(e.value, str):
                return f'"{escape_text(e.value)}"'
            raise GlassIRPrintError('interpolated text in a resolved AST')
        if isinstance(e, A.ExprUnit):
            return '⊤'
        if isinstance(e, A.ExprApp):
            spine = []
            cur = e
            while isinstance(cur, A.ExprApp):
                spine.append(cur.arg)
                cur = cur.fun
            spine.reverse()
            return ' '.join([self.arg(cur, ind)] +
                            [self.arg(x, ind) for x in spine])
        if isinstance(e, A.ExprLam):
            params = ' '.join(self.atom_pat(p) for p in e.params)
            return f'λ {params} → {self.expr(e.body, ind)}'
        if isinstance(e, A.ExprLet):
            ann = f' : {self.ast_type(e.type_ann)}' if e.type_ann else ''
            return (f'let {self.pat(e.pattern)}{ann} = {self.expr(e.rhs, ind + 1)} in\n'
                    f'{"  " * ind}{self.expr(e.body, ind)}')
        if isinstance(e, A.ExprPin):
            ann = f' : {self.ast_type(e.type_ann)}' if e.type_ann else ''
            return (f'@{e.name}{ann} = {self.expr(e.rhs, ind + 1)} in\n'
                    f'{"  " * ind}{self.expr(e.body, ind)}')
        if isinstance(e, A.ExprDo):
            return (f'{e.name} ← {self.expr(e.rhs, ind + 1)} in\n'
                    f'{"  " * ind}{self.expr(e.body, ind)}')
        if isinstance(e, A.ExprMatch):
            arms = []
            for pat, guard, body in e.arms:
                if guard is not None:
                    raise GlassIRPrintError('match guard in a resolved AST')
                arms.append(f'{pad}| {self.pat(pat)} → {self.expr(body, ind + 1)}')
            return (f'match {self.arg(e.scrutinee, ind)} {{\n' + '\n'.join(arms) +
                    f'\n{"  " * ind}}}')
        if isinstance(e, A.ExprHandle):
            arms = [f'{pad}| {self.handler_arm(a, ind + 1)}' for a in e.arms]
            return (f'handle {self.arg(e.comp, ind)} {{\n' + '\n'.join(arms) +
                    f'\n{"  " * ind}}}')
        if isinstance(e, A.ExprIf):
            return (f'if {self.expr(e.cond, ind)} then {self.expr(e.then_, ind)} '
                    f'else {self.expr(e.else_, ind)}')
        if isinstance(e, A.ExprFix):
            return f'fix {self.expr(e.lam, ind)}'
        if isinstance(e, A.ExprTuple):
            return '(' + ', '.join(self.expr(x, ind) for x in e.elems) + ')'
        if isinstance(e, A.ExprOp):
            return f'{self.arg(e.lhs, ind)} {e.op} {self.arg(e.rhs, ind)}'
        if isinstance(e, A.ExprUnary):
            return f'{e.op}{self.arg(e.operand, ind)}'
        if isinstance(e, A.ExprAnn):
            return f'({self.expr(e.expr, ind)} : {self.ast_type(e.type_)})'
        if isinstance(e, A.ExprWith):
            extra = ''.join(' ' + self.arg(x, ind) for x in e.extra_args)
            return f'{self.arg(e.expr, ind)} with ({self.expr(e.dict_, ind)}){extra}'
        raise GlassIRPrintError(f'unprintable expression {type(e).__name__}')

    def handler_arm(self, arm: Any, ind: int) -> str:
        if isinstance(arm, A.HandlerReturn):
            return f'return {self.atom_pat(arm.pattern)} → {self.expr(arm.body, ind)}'
        if isinstance(arm, A.HandlerOp):
            once = 'once ' if arm.once else ''
            args = ''.join(self.atom_pat(p) + ' ' for p in arm.arg_pats)
            return f'{once}{arm.op_name} {args}{arm.resume} → {self.expr(arm.body, ind)}'
        raise GlassIRPrintError(f'unprintable handler arm {type(arm).__name__}')

    # -- patterns -----------------------------------------------------------

    def atom_pat(self, p: Any) -> str:
        s = self.pat(p)
        if isinstance(p, A.PatCon) and p.args or isinstance(p, A.PatAs):
            return f'({s})'
        return s

    def pat(self, p: Any) -> str:
        if isinstance(p, A.PatWild):
            return '_'
        if isinstance(p, A.PatVar):
            return p.name
        if isinstance(p, A.PatNat):
            return str(p.value)
        if isinstance(p, A.PatText):
            return f'"{escape_text(p.value)}"'
        if isinstance(p, A.PatCon):
            if not p.args:
                return _qn(p.name)
            return _qn(p.name) + ''.join(' ' + self.atom_pat(x) for x in p.args)
        if isinstance(p, A.PatTuple):
            return '(' + ', '.join(self.pat(x) for x in p.pats) + ')'
        if isinstance(p, A.PatAs):
            return f'{self.atom_pat(p.pat)} as {p.name}'
        raise GlassIRPrintError(f'unprintable pattern {type(p).__name__}')

    # -- AST types ----------------------------------------------------------

    def ast_type(self, t: Any, qualify: bool = False) -> str:
        """Print an AST type.  `qualify` writes short type names FQ."""
        q = (lambda n: self.qualify_type(n)) if qualify else (lambda n: n)
        if isinstance(t, A.TyVar):
            return t.name
        if isinstance(t, A.TyDict):
            args = ''.join(' ' + self._atom_type(a, True) for a in t.args)
            return f'({t.name} : {t.class_name}{args})'
        if isinstance(t, A.TyCon):
            return q(_qn(t.name))
        if isinstance(t, A.TyApp):
            return f'{self.ast_type(t.fun, qualify)} {self._atom_type(t.arg, qualify)}'
        if isinstance(t, A.TyArr):
            return f'{self._fun_dom(t.from_, qualify)} → {self.ast_type(t.to_, qualify)}'
        if isinstance(t, A.TyTuple):
            return '(' + ', '.join(self.ast_type(x, qualify) for x in t.elems) + ')'
        if isinstance(t, A.TyUnit):
            return '⊤'
        if isinstance(t, A.TyBottom):
            return '⊥'
        if isinstance(t, A.TyForall):
            return f'∀ {" ".join(t.vars)}. {self.ast_type(t.body, qualify)}'
        if isinstance(t, A.TyEffect):
            entries = []
            for name, args in t.row.entries:
                entries.append(name + ''.join(' ' + self._atom_type(a, qualify)
                                              for a in args))
            inner = ', '.join(entries)
            if t.row.row_var is not None:
                inner = f'{inner} | {t.row.row_var}' if inner else t.row.row_var
            return f'{{{inner}}} {self._atom_type(t.ty, qualify)}'
        if isinstance(t, A.TyConstrained):
            cs = ', '.join(c + ''.join(' ' + self._atom_type(a, qualify) for a in args)
                           for c, args in t.constraints)
            if len(t.constraints) > 1:
                cs = f'({cs})'          # the parser's grouped form
            return f'{cs} => {self.ast_type(t.ty, qualify)}'
        raise GlassIRPrintError(f'unprintable type {type(t).__name__}')

    def _atom_type(self, t: Any, qualify: bool) -> str:
        s = self.ast_type(t, qualify)
        if isinstance(t, (A.TyVar, A.TyCon, A.TyTuple, A.TyUnit, A.TyBottom,
                          A.TyDict)):
            return s
        return f'({s})'

    def _fun_dom(self, t: Any, qualify: bool) -> str:
        s = self.ast_type(t, qualify)
        if isinstance(t, (A.TyArr, A.TyForall, A.TyConstrained)):
            return f'({s})'
        return s

    # -- declarations -------------------------------------------------------

    def fq(self, short: str) -> str:
        return f'{self.module}.{short}'

    def contract(self, c: Any) -> str:
        pred = getattr(c, 'pred', None)
        if isinstance(pred, tuple) and len(pred) == 2 and pred[0] == 'pred_tokens':
            text = ' '.join(_token_text(t) for t in pred[1])
        else:
            raise GlassIRPrintError('unprintable contract predicate')
        return f'  | {c.kind} {BOOTSTRAP_PROOF_STATUS} ({text})'

    def decl(self, d: Any, type_text: str | None = None,
             pin: str | None = None) -> str:
        """Print one resolved declaration.

        For a `let`, `type_text` replaces the source annotation (the
        renderer passes the inferred scheme) and `pin` adds `[pin#…]`.
        """
        from bootstrap.glass_ir_elab import ElaboratedLet, GirInstance
        if isinstance(d, ElaboratedLet):
            if d.dicts and type_text is None:
                raise GlassIRPrintError('a constrained let needs its type')
            if d.dicts:
                type_text = _with_dicts(type_text, [self.dict_type(g) for g in d.dicts])
            return self.decl(d.decl, type_text=type_text, pin=pin)
        if isinstance(d, GirInstance):
            decl = d.decl
            cons = ''
            if d.dicts:
                cons = ', '.join(self.dict_type(g) for g in d.dicts) + ' => '
            args = ''.join(' ' + self._atom_type(t, True) for t in decl.type_args)
            members = [f'  {m.name} = {self.inst_body(m.body, 2)}' for m in decl.members]
            return (f'instance {cons}{d.class_fq}{args} {{\n' +
                    '\n'.join(members) + '\n}')
        if isinstance(d, A.DeclLet):
            head = f'let {self.fq(d.name)}'
            if pin:
                head += f' [pin#{pin}]'
            if type_text is not None:
                head += f'\n  : {type_text}'
            elif d.type_ann is not None:
                head += f'\n  : {self.ast_type(d.type_ann)}'
            lines = [head]
            lines += [self.contract(c) for c in d.contracts or []]
            lines.append(f'  = {self.expr(d.body, 1)}')
            return '\n'.join(lines)
        if isinstance(d, A.DeclType):
            params = ''.join(' ' + p for p in d.params)
            ctors = []
            for c in d.constructors:
                fields = ''.join(' ' + self._atom_type(f, True) for f in c.arg_types)
                ctors.append(f'  | {self.fq(c.name)}{fields}')
            return f'type {self.fq(d.name)}{params} =\n' + '\n'.join(ctors)
        if isinstance(d, A.DeclEff):
            params = ''.join(' ' + p for p in d.params)
            ops = [f'  {o.name} : {self.ast_type(o.ty, True)}' for o in d.ops]
            return f'eff {self.fq(d.name)}{params} {{\n' + '\n'.join(ops) + '\n}'
        if isinstance(d, A.DeclClass):
            cons = self._constraint_prefix(d.constraints)
            params = ''.join(' ' + p for p in d.params)
            members = []
            for m in d.members:
                if isinstance(m, A.ClassMember):
                    line = f'  {m.name} : {self.ast_type(m.ty, True)}'
                    if m.contracts:
                        raise GlassIRPrintError('class member contracts')
                    if m.default is not None:
                        line += f'\n    = {self.expr(m.default, 2)}'
                    members.append(line)
                else:
                    raise GlassIRPrintError('class law')
            return (f'class {cons}{self.fq(d.name)}{params} {{\n' +
                    '\n'.join(members) + '\n}')
        if isinstance(d, A.DeclInst):
            cons = self._constraint_prefix(d.constraints)
            args = ''.join(' ' + self._atom_type(t, True) for t in d.type_args)
            members = [f'  {m.name} = {self.inst_body(m.body, 2)}' for m in d.members]
            return (f'instance {cons}{self.qualify_class(d.class_name)}{args} {{\n' +
                    '\n'.join(members) + '\n}')
        if isinstance(d, A.DeclExt):
            items = []
            for it in d.items:
                if it.is_type:
                    spec = it.ty
                    if spec == 'builtin':
                        text = 'builtin'
                    elif isinstance(spec, tuple) and spec[0] == 'Opaque':
                        text = 'Opaque' + (f'[{spec[1]}]' if spec[1] else '')
                    else:
                        raise GlassIRPrintError(f'external type spec {spec!r}')
                    items.append(f'  type {it.name} : {text}')
                else:
                    items.append(f'  {it.name} : {self.ast_type(it.ty)}')
            return (f'external mod {".".join(d.module_path)} {{\n' +
                    '\n'.join(items) + '\n}')
        raise GlassIRPrintError(f'unprintable declaration {type(d).__name__}')

    def dict_type(self, g: Any) -> str:
        args = ''.join(' ' + self._atom_type(a, True) for a in g.args)
        return f'({g.name} : {g.class_fq}{args})'

    def inst_body(self, e: Any, ind: int) -> str:
        """An instance member body: the parser stops application at the
        next `name =` but not a lambda body, and reads infix operators only
        inside parentheses, so anything but an atom is parenthesised."""
        return self.arg(e, ind)

    def _constraint_prefix(self, constraints) -> str:
        if not constraints:
            return ''
        parts = [self.qualify_class(c) + ''.join(' ' + self._atom_type(a, True)
                                                for a in args)
                 for c, args in constraints]
        return ', '.join(parts) + ' => '


def _with_dicts(type_text: str, dict_types: list[str]) -> str:
    """Insert dictionary parameters after the `∀ ….` prefix of a type,
    replacing any `C a =>` constraint prefix (Glass IR shows the
    dictionaries codegen passes, not the constraints)."""
    prefix, body = '', type_text
    if body.startswith('∀'):
        dot = body.index('.')
        prefix, body = body[:dot + 1] + ' ', body[dot + 1:].lstrip()
    if '=>' in body.split('→')[0]:
        body = body.split('=>', 1)[1].lstrip()
    return prefix + ' → '.join(dict_types + [body])


def _token_text(tok: Any) -> str:
    v = tok.value
    if isinstance(v, str) and getattr(tok, 'kind', '') == 'TText':
        return f'"{escape_text(v)}"'
    return str(v)


# ---------------------------------------------------------------------------
# Inferred types (typecheck Schemes)
# ---------------------------------------------------------------------------

def render_scheme(scheme: Any, qualify_effect=None) -> str:
    """Print a typecheck `Scheme` in Glass IR type syntax.

    Generalised variables are renamed so the lexer reads them back as the
    right kind: row variables become `r`–`z`, type variables `a`–`q`
    (typecheck names both from `a`–`q`).  Constraints print as
    `C a => τ`; dictionary elaboration replaces them with DictType
    parameters (spec/01-glass-ir.md §3.10).
    """
    from bootstrap.typecheck import TCon, TArr, TApp, TTup, TComp, TRow, TBound

    row_vars: list[str] = []
    type_vars: list[str] = []

    def scan(t, in_tail=False):
        if isinstance(t, TBound):
            (row_vars if in_tail else type_vars).append(t.name)
        elif isinstance(t, TArr):
            scan(t.dom); scan(t.cod)
        elif isinstance(t, TApp):
            scan(t.fun); scan(t.arg)
        elif isinstance(t, TTup):
            for e in t.elems:
                scan(e)
        elif isinstance(t, TComp):
            scan(t.row); scan(t.ty)
        elif isinstance(t, TRow):
            for args in t.effects.values():
                for a in args:
                    scan(a)
            if t.tail is not None:
                scan(t.tail, in_tail=isinstance(t.tail, TBound))

    scan(scheme.body)
    for _c, args in scheme.constraints:
        for a in args:
            scan(a)
    # Type variables keep their names when the lexer reads them back as
    # type variables (one letter a–q); row variables, which typecheck also
    # names from a–q, are renamed into r–z.  Renaming only what must change
    # keeps names shared with dictionary parameters (`(eq_a : Eq a)`) intact.
    rename: dict[str, str] = {}
    for n in type_vars:
        if len(n) == 1 and n in 'abcdefghijklmnopq':
            rename[n] = n
    for names, letters in ((type_vars, 'abcdefghijklmnopq'), (row_vars, 'rstuvwxyz')):
        for n in names:
            if n not in rename:
                taken = set(rename.values())
                rename[n] = next(l for l in letters if l not in taken)
    # `∀` lists type variables only; row variables are implicitly
    # quantified (bootstrap.parser reads `∀` followed by `a`–`q`).
    order = list(dict.fromkeys(type_vars))

    def ty(t) -> str:
        if isinstance(t, TBound):
            return rename.get(t.name, t.name)
        if isinstance(t, TCon):
            return t.name
        if isinstance(t, TApp):
            return f'{ty(t.fun)} {atom(t.arg)}'
        if isinstance(t, TArr):
            d = ty(t.dom)
            if isinstance(t.dom, (TArr,)):
                d = f'({d})'
            return f'{d} → {ty(t.cod)}'
        if isinstance(t, TTup):
            return '(' + ', '.join(ty(e) for e in t.elems) + ')'
        if isinstance(t, TComp):
            return f'{row(t.row)} {atom(t.ty)}'
        raise GlassIRPrintError(f'unprintable inferred type {type(t).__name__}')

    def atom(t) -> str:
        s = ty(t)
        if isinstance(t, (TApp, TArr, TComp)):
            return f'({s})'
        return s

    def row(r) -> str:
        entries = []
        tail = None
        while isinstance(r, TRow):
            for name in sorted(r.effects):
                args = r.effects[name]
                shown = qualify_effect(name) if qualify_effect else name
                entries.append(shown + ''.join(' ' + atom(a) for a in args))
            r = r.tail
        if r is not None:
            tail = ty(r)
        inner = ', '.join(entries)
        if tail:
            inner = f'{inner} | {tail}' if inner else tail
        return f'{{{inner}}}'

    body = ty(scheme.body)
    if scheme.constraints:
        cs = ', '.join(c + ''.join(' ' + atom(a) for a in args)
                       for c, args in scheme.constraints)
        if len(scheme.constraints) > 1:
            cs = f'({cs})'              # the parser's grouped form
        body = f'{cs} => {body}'
    if order:
        return f'∀ {" ".join(rename[v] for v in order)}. {body}'
    return body
