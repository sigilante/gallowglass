"""
Gallowglass bootstrap parser.

Recursive descent, 1-token lookahead.
Input:  list[Token] from bootstrap.lexer.lex()
Output: bootstrap.ast.Program

Implements the restricted dialect (BOOTSTRAP.md §2).
Excluded features are parsed and stored in the AST but flagged:
  - handle expressions: parsed, stored as ExprHandle
  - effect rows: parsed, stored in TyEffect (unified by typecheck; a
    row-less annotation is not enforced as pure, AUDIT.md D12)
  - contracts: parsed, stored in ContractClause (ignored by typecheck)
  - fix / do / with: parsed, stored in ExprFix / ExprDo / ExprWith

Reference: bootstrap/src/parser.sire (design stub)
"""

from __future__ import annotations
from bootstrap.lexer import (
    Token, Loc, LexError,
    KIND_SNAKE, KIND_PASCAL, KIND_TYPEVAR, KIND_ROWVAR, KIND_KEYWORD,
    KIND_NAT, KIND_TEXT, KIND_RAWTEXT, KIND_BYTES, KIND_HEXBYTES,
    KIND_OP, KIND_PUNCT, KIND_EOF, KIND_PINLIT,
)
from bootstrap.ast import *


class ParseError(Exception):
    def __init__(self, msg: str, loc: Loc):
        super().__init__(f"{loc}: error: {msg}")
        self.loc = loc


# ---------------------------------------------------------------------------
# Parser state
# ---------------------------------------------------------------------------

class Parser:
    def __init__(self, tokens: list[Token], filename: str = '<stdin>',
                 glass_ir: bool = False, module: str | None = None):
        self.tokens = tokens
        self.pos = 0
        self.filename = filename
        # Glass IR mode (spec/01-glass-ir.md §8): declared names are fully
        # qualified, each with its own module (recorded in `decl_modules`;
        # `module` is the default); `let` names may
        # carry a `[pin#…]` label (collected in `pin_labels`); `use`, `mod`
        # and `export` are rejected.  See bootstrap/glass_ir_parse.py.
        self.glass_ir = glass_ir
        self.gir_module = module
        self.pin_labels: dict[str, str] = {}
        # id(DeclInst) → (class FQ, [(dict name, class FQ, args)]) for an
        # instance whose constraints are named dictionaries (Glass IR).
        self.gir_inst_dicts: dict[int, tuple] = {}
        self._pending_inst_dicts: list | None = None
        # Glass IR: the module each top-level declaration belongs to
        # (id(decl) → module).  A fragment carries supporting declarations
        # from other modules (the types, effects and classes its focus needs).
        self.decl_modules: dict[int, str] = {}
        # (kind, name) of every qualified type or class name written in a
        # slot the resolved AST keeps short ('type' | 'class'), in text order:
        # lowering drops the qualifier, so checks compare these instead.
        self.written_names: list[tuple[str, str]] = []
        self._decl_module: str | None = None
        # When True, _is_app_arg_start refuses TSnake tokens followed by ':'
        # to prevent default expressions from consuming the next class member.
        self._in_class_default = False

    # -- primitives --

    def _loc(self) -> Loc:
        return self.tokens[self.pos].loc

    def _peek(self) -> Token:
        return self.tokens[self.pos]

    def _peek2(self) -> Token:
        idx = min(self.pos + 1, len(self.tokens) - 1)
        return self.tokens[idx]

    def _advance(self) -> Token:
        tok = self.tokens[self.pos]
        if tok.kind != KIND_EOF:
            self.pos += 1
        return tok

    def _at_end(self) -> bool:
        return self.tokens[self.pos].kind == KIND_EOF

    def _check(self, kind: str, value=None) -> bool:
        t = self._peek()
        if t.kind != kind:
            return False
        if value is not None and t.value != value:
            return False
        return True

    def _check2(self, kind: str, value=None) -> bool:
        """Check the token *after* the current one."""
        t = self._peek2()
        if t.kind != kind:
            return False
        if value is not None and t.value != value:
            return False
        return True

    def _eat(self, kind: str, value=None) -> Token:
        """Consume and return token, raising ParseError on mismatch."""
        t = self._peek()
        if t.kind != kind or (value is not None and t.value != value):
            exp = f"{kind!r}" + (f" {value!r}" if value is not None else "")
            got = f"{t.kind!r} {t.value!r}"
            raise ParseError(f"expected {exp}, got {got}", t.loc)
        return self._advance()

    def _try_eat(self, kind: str, value=None) -> Token | None:
        """Consume and return token if it matches, else return None."""
        if self._check(kind, value):
            return self._advance()
        return None

    def _error(self, msg: str) -> ParseError:
        return ParseError(msg, self._loc())

    # -- helpers for qualified names --

    def _parse_qual_name(self) -> QualName:
        """
        Parse a qualified name: Pascal.Parts.snake_name or Pascal.Parts.PascalName
        or a bare SnakeName / PascalName.

        Strategy: consume consecutive Pascal.Pascal.Pascal sequences, then
        check if a dot follows with a snake_name.
        """
        loc = self._loc()
        parts = []

        # Must start with Pascal or Snake
        t = self._peek()
        if t.kind == KIND_PASCAL:
            parts.append(self._advance().value)
            # Consume .Pascal or .snake chains
            while self._check(KIND_PUNCT, '.'):
                # peek after the dot
                nxt = self._peek2()
                if nxt.kind in (KIND_PASCAL, KIND_SNAKE, KIND_TYPEVAR, KIND_ROWVAR):
                    self._advance()  # consume dot
                    parts.append(self._advance().value)
                else:
                    break
        elif t.kind in (KIND_SNAKE, KIND_TYPEVAR, KIND_ROWVAR):
            parts.append(self._advance().value)
        else:
            raise self._error(f"expected name, got {t.kind!r} {t.value!r}")

        return QualName(parts, loc)

    def _parse_pascal_qual(self) -> QualName:
        """Parse a qualified Pascal name (module path): Foo.Bar.Baz"""
        loc = self._loc()
        parts = [self._eat(KIND_PASCAL).value]
        while self._check(KIND_PUNCT, '.') and self._check2(KIND_PASCAL):
            self._advance()  # dot
            parts.append(self._eat(KIND_PASCAL).value)
        return QualName(parts, loc)

    # -- Glass IR mode helpers --

    def _decl_name(self, kind: str) -> str:
        """A declared name: bare in source mode; in Glass IR mode fully
        qualified with the fragment's module, returned unqualified (the
        form the resolved AST keeps)."""
        if not self.glass_ir:
            return self._eat(kind).value
        loc = self._loc()
        qn = self._parse_qual_name()
        if len(qn.parts) < 2:
            raise ParseError(
                f"Glass IR: declared name '{qn.parts[0]}' must be fully "
                f"qualified", loc)
        module, short = '.'.join(qn.parts[:-1]), qn.parts[-1]
        if self._decl_module is None:
            self._decl_module = module
        elif module != self._decl_module:
            raise ParseError(
                f"Glass IR: '{'.'.join(qn.parts)}' is not in module "
                f"'{self._decl_module}' like the declaration it is part of", loc)
        return short

    def _parse_gir_pin_decl(self) -> 'GirPinDecl':
        """`@![pin#h] Q.name [: Type]` — a pin in the fragment's namespace
        (spec/01-glass-ir.md §3.2, CompilerPinDecl without a body)."""
        loc = self._loc()
        self._eat(KIND_PUNCT, '@!')
        self._eat(KIND_PUNCT, '[')
        pin = self._eat(KIND_PINLIT).value
        self._eat(KIND_PUNCT, ']')
        name = '.'.join(self._parse_qual_name().parts)
        ty = self._parse_type() if self._try_eat(KIND_PUNCT, ':') else None
        return GirPinDecl(pin, name, ty, loc)

    def _parse_dict_type(self) -> 'TyDict':
        """Glass IR `(name : Class τ…)` (spec/01-glass-ir.md §3.10)."""
        loc = self._loc()
        self._eat(KIND_PUNCT, '(')
        name = self._eat(KIND_SNAKE).value
        self._eat(KIND_PUNCT, ':')
        class_name = '.'.join(self._parse_pascal_qual().parts)
        args = []
        while self._is_atom_type_start():
            args.append(self._parse_atom_type())
        self._eat(KIND_PUNCT, ')')
        return TyDict(name, class_name, args, loc)

    def _short_qual(self) -> str:
        """A class name: in Glass IR mode written fully qualified, lowered
        to the last component (codegen builds instance globals from it)."""
        if not self.glass_ir:
            return self._eat(KIND_PASCAL).value
        qn = self._parse_pascal_qual()
        self.written_names.append(('class', '.'.join(qn.parts)))
        return qn.parts[-1]

    def _lower_type(self, ty: Any) -> Any:
        """In Glass IR mode, a type in a declaration slot the resolver
        leaves unresolved (constructor fields, effect ops, class members,
        instance heads) is written fully qualified; lower it to the short
        form the resolved AST holds."""
        if not self.glass_ir:
            return ty
        self.written_names += [('type', n) for n in _type_names(ty)]
        return _lower_type_names(ty)

    # =========================================================================
    # Top-level
    # =========================================================================

    def parse_program(self) -> Program:
        loc = self._loc()
        decls = []
        while not self._at_end():
            self._decl_module = None
            d = self._parse_top_decl()
            if self.glass_ir:
                self.decl_modules[id(d)] = self._decl_module or self.gir_module
            decls.append(d)
        return Program(decls, loc)

    def _parse_top_decl(self) -> Any:
        t = self._peek()
        if self.glass_ir and t.kind == KIND_PUNCT and t.value == '@!':
            return self._parse_gir_pin_decl()
        if t.kind == KIND_KEYWORD:
            kw = t.value
            if self.glass_ir and kw in ('mod', 'use', 'export'):
                raise self._error(
                    f"'{kw}' is not valid in Glass IR mode "
                    f"(spec/01-glass-ir.md §8.3)")
            if kw == 'mod':
                return self._parse_mod_decl()
            if kw == 'use':
                return self._parse_use_decl()
            if kw == 'let':
                return self._parse_let_decl()
            if kw == 'type':
                return self._parse_type_decl()
            if kw == 'eff':
                return self._parse_eff_decl()
            if kw == 'class':
                return self._parse_class_decl()
            if kw == 'instance':
                return self._parse_instance_decl()
            if kw == 'external':
                return self._parse_external_mod()
            if kw == 'export':
                return self._parse_export_decl()
        raise self._error(f"unexpected token {t.kind!r} {t.value!r} at top level")

    # =========================================================================
    # Module / use / export
    # =========================================================================

    def _parse_mod_decl(self) -> DeclMod:
        loc = self._loc()
        self._eat(KIND_KEYWORD, 'mod')
        name = self._parse_pascal_qual()
        self._eat(KIND_PUNCT, '{')
        body = []
        while not self._check(KIND_PUNCT, '}'):
            body.append(self._parse_top_decl())
        self._eat(KIND_PUNCT, '}')
        return DeclMod(name.parts, body, loc)

    def _parse_use_decl(self) -> DeclUse:
        loc = self._loc()
        self._eat(KIND_KEYWORD, 'use')
        module_path = self._parse_pascal_qual()
        spec = None
        if self._check(KIND_KEYWORD, 'unqualified'):
            self._advance()
            self._eat(KIND_PUNCT, '{')
            names = self._parse_use_list()
            self._eat(KIND_PUNCT, '}')
            spec = UseSpec(unqualified=True, names=names, loc=loc)
        elif self._check(KIND_PUNCT, '{'):
            self._advance()
            names = self._parse_use_list()
            self._eat(KIND_PUNCT, '}')
            spec = UseSpec(unqualified=False, names=names, loc=loc)
        return DeclUse(module_path.parts, spec, loc)

    def _parse_use_list(self) -> list:
        items = [self._parse_use_item()]
        while self._try_eat(KIND_PUNCT, ','):
            items.append(self._parse_use_item())
        return items

    def _parse_use_item(self) -> Any:
        if self._check(KIND_KEYWORD, 'instance'):
            self._advance()
            name = self._eat(KIND_PASCAL).value
            types = []
            while self._is_atom_type_start():
                types.append(self._parse_atom_type())
            return ('instance', name, types)
        if self._check(KIND_KEYWORD, 'instances'):
            self._advance()
            return ('instances',)
        if self._check(KIND_PUNCT, '('):
            self._advance()
            op = self._advance().value
            self._eat(KIND_PUNCT, ')')
            return ('op', op)
        if self._check(KIND_PASCAL):
            return ('type', self._advance().value)
        return ('name', self._eat(KIND_SNAKE).value)

    def _parse_export_decl(self) -> DeclExport:
        """Parse export { name1, name2, ... } — restricts module exports."""
        loc = self._loc()
        self._eat(KIND_KEYWORD, 'export')
        self._eat(KIND_PUNCT, '{')
        items: list[str] = []
        while not self._check(KIND_PUNCT, '}'):
            items.append(self._advance().value)
            self._try_eat(KIND_PUNCT, ',')
        self._eat(KIND_PUNCT, '}')
        return DeclExport(items, loc)

    # =========================================================================
    # Let declaration
    # =========================================================================

    def _parse_let_decl(self) -> DeclLet:
        loc = self._loc()
        self._eat(KIND_KEYWORD, 'let')
        name = self._decl_name(KIND_SNAKE)
        if self.glass_ir and self._check(KIND_PUNCT, '['):
            self._advance()
            self.pin_labels[name] = self._eat(KIND_PINLIT).value
            self._eat(KIND_PUNCT, ']')
        type_ann = None
        if self._try_eat(KIND_PUNCT, ':'):
            ann_loc = self._loc()
            type_ann = self._parse_type()
            if self.glass_ir and _has_constraint(type_ann):
                raise ParseError(
                    "Glass IR: a typeclass constraint (C a =>) must be "
                    "elaborated as a dictionary parameter (d : C a) "
                    "(spec/01-glass-ir.md §8.3)", ann_loc)
        contracts = []
        while self._check(KIND_PUNCT, '|') and self._check2(KIND_KEYWORD):
            kw = self._peek2().value
            if kw in ('pre', 'post', 'inv', 'law'):
                contracts.append(self._parse_contract_clause())
            else:
                break
        self._eat(KIND_PUNCT, '=')
        body = self._parse_expr()
        return DeclLet(name, type_ann, contracts, body, loc)

    def _parse_contract_clause(self) -> ContractClause:
        loc = self._loc()
        self._eat(KIND_PUNCT, '|')
        kind = self._eat(KIND_KEYWORD).value   # pre/post/inv/law
        # status: Proven | Deferred(...) | Refuted | Checked | Violated
        status_tok = self._eat(KIND_PASCAL)
        status = status_tok.value
        if status == 'Deferred' and self._check(KIND_PUNCT, '('):
            self._advance()
            reason = self._eat(KIND_PASCAL).value
            self._eat(KIND_PUNCT, ')')
            status = f'Deferred({reason})'
        self._eat(KIND_PUNCT, '(')
        # Skip predicate tokens until matching )
        pred = self._parse_pred()
        self._eat(KIND_PUNCT, ')')
        return ContractClause(kind, status, pred, loc)

    # =========================================================================
    # Type declaration
    # =========================================================================

    def _parse_type_decl(self) -> Any:
        loc = self._loc()
        self._eat(KIND_KEYWORD, 'type')
        name = self._decl_name(KIND_PASCAL)
        params = []
        while self._check(KIND_TYPEVAR) or self._check(KIND_ROWVAR):
            params.append(self._advance().value)

        # builtin: type Foo : builtin  ('builtin' is KIND_SNAKE, not a keyword)
        if self._check(KIND_PUNCT, ':'):
            self._advance()
            self._eat(KIND_SNAKE, 'builtin')
            return DeclTypeBuiltin(name, params, loc)

        self._eat(KIND_PUNCT, '=')

        # Record type: type Foo = { field : Type, ... }
        if self._check(KIND_PUNCT, '{'):
            self._advance()
            fields = self._parse_record_fields()
            self._eat(KIND_PUNCT, '}')
            return DeclRecord(name, params, fields, loc)

        # Sum type: type Foo = | Bar | Baz a
        if self._check(KIND_PUNCT, '|'):
            constructors = []
            while self._check(KIND_PUNCT, '|'):
                self._advance()
                c_loc = self._loc()
                t = self._peek()
                if t.kind == KIND_KEYWORD and t.value in ('True', 'False', 'Unit', 'Never'):
                    c_name = self._advance().value
                else:
                    c_name = self._decl_name(KIND_PASCAL)
                arg_types = []
                while self._is_atom_type_start():
                    arg_types.append(self._lower_type(self._parse_atom_type()))
                constructors.append(Constructor(c_name, arg_types, c_loc))
            return DeclType(name, params, constructors, loc)

        # Type alias: type Foo = Bar a
        ty = self._parse_type()
        return DeclTypeAlias(name, params, ty, loc)

    def _parse_record_fields(self) -> list[tuple[str, Any]]:
        fields = [self._parse_record_field()]
        while self._try_eat(KIND_PUNCT, ','):
            if self._check(KIND_PUNCT, '}'):
                break   # trailing comma
            fields.append(self._parse_record_field())
        return fields

    def _parse_record_field(self) -> tuple[str, Any]:
        # Field names may be single chars (KIND_TYPEVAR a-q, KIND_ROWVAR r-z)
        t = self._peek()
        if t.kind in (KIND_SNAKE, KIND_TYPEVAR, KIND_ROWVAR):
            name = self._advance().value
        else:
            name = self._eat(KIND_SNAKE).value  # produces a nice error
        self._eat(KIND_PUNCT, ':')
        ty = self._parse_type()
        return (name, ty)

    # =========================================================================
    # Effect declaration
    # =========================================================================

    def _parse_eff_decl(self) -> DeclEff:
        loc = self._loc()
        self._eat(KIND_KEYWORD, 'eff')
        name = self._decl_name(KIND_PASCAL)
        params = []
        while self._check(KIND_TYPEVAR) or self._check(KIND_ROWVAR):
            params.append(self._advance().value)
        self._eat(KIND_PUNCT, '{')
        ops = []
        while not self._check(KIND_PUNCT, '}'):
            op_loc = self._loc()
            op_name = self._eat(KIND_SNAKE).value
            self._eat(KIND_PUNCT, ':')
            op_ty = self._lower_type(self._parse_type())
            ops.append(EffOp(op_name, op_ty, op_loc))
        self._eat(KIND_PUNCT, '}')
        return DeclEff(name, params, ops, loc)

    # =========================================================================
    # Class / instance declarations
    # =========================================================================

    def _parse_class_constraints(self) -> list[tuple[str, list[Any]]]:
        """Parse optional superclass constraints before class/instance name."""
        if (self.glass_ir and self._check(KIND_PUNCT, '(') and self._check2(KIND_SNAKE)):
            # Glass IR instance head: (eq_a : Core.Nat.Eq a), … =>
            dicts = [self._parse_dict_type()]
            while self._try_eat(KIND_PUNCT, ','):
                dicts.append(self._parse_dict_type())
            self._eat(KIND_PUNCT, '=>')
            self._pending_inst_dicts = dicts
            for d in dicts:
                self.written_names.append(('class', d.class_name))
                self.written_names += [('type', n) for n in _type_names(d.args)]
            return [(d.class_name.rsplit('.', 1)[-1], [_lower_type_names(a) for a in d.args])
                    for d in dicts]
        # Lookahead: if we see PascalName AtomType+ => we have constraints
        saved, saved_names = self.pos, len(self.written_names)
        constraints = []
        try:
            c = self._parse_constraint()
            constraints.append(c)
            while self._try_eat(KIND_PUNCT, ','):
                constraints.append(self._parse_constraint())
            self._eat(KIND_PUNCT, '=>')
            return constraints
        except ParseError:
            self.pos = saved
            del self.written_names[saved_names:]
            return []

    def _parse_constraint(self) -> tuple[str, list[Any]]:
        name = self._short_qual()
        types = []
        while self._is_atom_type_start():
            types.append(self._lower_type(self._parse_atom_type()))
        return (name, types)

    def _parse_class_decl(self) -> DeclClass:
        loc = self._loc()
        self._eat(KIND_KEYWORD, 'class')
        constraints = self._parse_class_constraints()
        name = self._decl_name(KIND_PASCAL)
        params = []
        while self._check(KIND_TYPEVAR) or self._check(KIND_ROWVAR):
            params.append(self._advance().value)
        self._eat(KIND_PUNCT, '{')
        members = []
        while not self._check(KIND_PUNCT, '}'):
            members.append(self._parse_class_member())
        self._eat(KIND_PUNCT, '}')
        return DeclClass(constraints, name, params, members, loc)

    def _parse_class_member(self) -> Any:
        loc = self._loc()
        if self._check(KIND_KEYWORD, 'law'):
            self._advance()
            name = self._eat(KIND_SNAKE).value
            self._eat(KIND_PUNCT, ':')
            pred = self._parse_pred()
            return ClassLaw(name, pred, loc)
        name = self._eat(KIND_SNAKE).value
        self._eat(KIND_PUNCT, ':')
        ty = self._lower_type(self._parse_type())
        contracts = []
        while self._check(KIND_PUNCT, '|') and self._check2(KIND_KEYWORD):
            kw = self._peek2().value
            if kw in ('pre', 'post', 'inv', 'law'):
                contracts.append(self._parse_contract_clause())
            else:
                break
        default = None
        if self._try_eat(KIND_PUNCT, '='):
            self._in_class_default = True
            try:
                default = self._parse_expr()
            finally:
                self._in_class_default = False
        return ClassMember(name, ty, contracts, default, loc)

    def _parse_instance_decl(self) -> DeclInst:
        loc = self._loc()
        self._eat(KIND_KEYWORD, 'instance')
        self._pending_inst_dicts = None
        head_loc = self._loc()
        constraints = self._parse_class_constraints()
        if self.glass_ir and constraints and self._pending_inst_dicts is None:
            raise ParseError(
                "Glass IR: an instance's constraints must be named "
                "dictionaries, (d : C a) => (spec/01-glass-ir.md §8.3)", head_loc)
        inst_dicts, self._pending_inst_dicts = self._pending_inst_dicts, None
        class_fq = None
        if self.glass_ir:
            class_qn = self._parse_pascal_qual()
            class_fq = '.'.join(class_qn.parts)
            self.written_names.append(('class', class_fq))
            name = class_qn.parts[-1]
        else:
            name = self._eat(KIND_PASCAL).value
        type_args = []
        while self._is_atom_type_start():
            type_args.append(self._lower_type(self._parse_atom_type()))
        self._eat(KIND_PUNCT, '{')
        members = []
        while not self._check(KIND_PUNCT, '}'):
            m_loc = self._loc()
            m_name = self._eat(KIND_SNAKE).value
            self._eat(KIND_PUNCT, '=')
            m_body = self._parse_inst_member_body()
            members.append(InstanceMember(m_name, m_body, m_loc))
        self._eat(KIND_PUNCT, '}')
        decl = DeclInst(constraints, name, type_args, members, loc)
        if self.glass_ir:
            self.gir_inst_dicts[id(decl)] = (class_fq, [
                (d.name, d.class_name, d.args) for d in (inst_dicts or [])])
        return decl

    def _parse_inst_member_body(self) -> Any:
        """Parse an instance member body expression.

        Like _parse_expr but stops application before consuming the next member's
        name: a snake-case token followed by '=' is treated as a method separator,
        not as a function argument.
        """
        # Allow full lambda / operator expressions
        expr = self._parse_lambda_expr() if self._check(KIND_KEYWORD, 'λ') else None
        if expr is None:
            # Not a lambda: parse head then stop application at 'name =' boundaries
            head = self._parse_app_head()
            while self._is_app_arg_start():
                # Stop if next token is 'snake =' — that's the next member
                if self._check(KIND_SNAKE) and self._check2(KIND_PUNCT, '='):
                    break
                # Also stop at '}' (handled by outer while loop already, but be safe)
                if self._check(KIND_PUNCT, '}'):
                    break
                arg = self._parse_app_arg()
                head = ExprApp(head, arg, self._loc())
            expr = head
        # Wrap in operator / if-then-else if applicable (via _parse_expr structure)
        # For simplicity, instance bodies do not support infix operators unless
        # parenthesized. This matches common usage patterns.
        return expr

    # =========================================================================
    # External mod
    # =========================================================================

    def _parse_external_mod(self) -> DeclExt:
        loc = self._loc()
        self._eat(KIND_KEYWORD, 'external')
        self._eat(KIND_KEYWORD, 'mod')
        # module path: Pascal.Pascal...
        parts = [self._eat(KIND_PASCAL).value]
        while self._check(KIND_PUNCT, '.') and self._check2(KIND_PASCAL):
            self._advance()
            parts.append(self._eat(KIND_PASCAL).value)
        self._eat(KIND_PUNCT, '{')
        items = []
        while not self._check(KIND_PUNCT, '}'):
            item_loc = self._loc()
            if self._check(KIND_KEYWORD, 'type'):
                self._advance()
                type_name = self._eat(KIND_PASCAL).value
                self._eat(KIND_PUNCT, ':')
                spec = self._parse_ext_type_spec()
                items.append(ExtItem(type_name, spec, is_type=True, loc=item_loc))
            else:
                op_name = self._eat(KIND_SNAKE).value
                self._eat(KIND_PUNCT, ':')
                ty = self._parse_type()
                items.append(ExtItem(op_name, ty, is_type=False, loc=item_loc))
        self._eat(KIND_PUNCT, '}')
        return DeclExt(parts, items, loc)

    def _parse_ext_type_spec(self) -> Any:
        # 'builtin' is lexed as KIND_SNAKE (not a keyword)
        if self._check(KIND_SNAKE, 'builtin') or self._check(KIND_KEYWORD, 'builtin'):
            self._advance()
            return 'builtin'
        # Opaque[variance]
        self._eat(KIND_PASCAL)   # 'Opaque'
        variance = None
        if self._try_eat(KIND_PUNCT, '['):
            variance = self._advance().value
            self._eat(KIND_PUNCT, ']')
        return ('Opaque', variance)

    # =========================================================================
    # Types
    # =========================================================================

    def _parse_type(self) -> Any:
        """Parse a full type expression."""
        loc = self._loc()
        # ∀ a b. Type
        if self._check(KIND_KEYWORD, '∀') or self._check(KIND_KEYWORD, 'forall'):
            return self._parse_forall_type()
        # Try constrained type: Constraint => Type
        # (backtrack if => not found)
        saved = self.pos
        saved_names = len(self.written_names)
        try:
            return self._parse_constrained_type()
        except ParseError:
            self.pos = saved
            del self.written_names[saved_names:]
        return self._parse_fun_type()

    def _parse_forall_type(self) -> TyForall:
        loc = self._loc()
        self._advance()  # ∀ or forall
        vars_ = []
        while self._check(KIND_TYPEVAR):
            vars_.append(self._advance().value)
        if not vars_:
            raise self._error("expected type variable after ∀")
        self._eat(KIND_PUNCT, '.')
        body = self._parse_type()
        return TyForall(vars_, body, loc)

    def _parse_constrained_type(self) -> TyConstrained:
        loc = self._loc()
        # (Eq a, Ord a) => T  or  Eq a => T
        if self._check(KIND_PUNCT, '('):
            self._advance()
            constraints = [self._parse_constraint()]
            while self._try_eat(KIND_PUNCT, ','):
                constraints.append(self._parse_constraint())
            self._eat(KIND_PUNCT, ')')
        else:
            constraints = [self._parse_constraint()]
        self._eat(KIND_PUNCT, '=>')
        ty = self._parse_type()
        return TyConstrained(constraints, ty, loc)

    def _parse_fun_type(self) -> Any:
        loc = self._loc()
        lhs = self._parse_eff_type()
        if self._check(KIND_OP, '→'):
            self._advance()
            rhs = self._parse_fun_type()   # right-associative
            return TyArr(lhs, rhs, loc)
        return lhs

    def _parse_eff_type(self) -> Any:
        loc = self._loc()
        if self._check(KIND_PUNCT, '{'):
            # Distinguish effect row  {IO, State s} T  from record type  {x : T}
            # Effect entries are PascalCase; record fields are snake/typevar/rowvar.
            # Use backtracking: if parsing as eff row fails, fall through to
            # _parse_sum_prod_type which reaches _parse_atom_type handling { as record.
            saved = self.pos
            saved_names = len(self.written_names)
            try:
                self._advance()
                row = self._parse_eff_row()
                self._eat(KIND_PUNCT, '}')
                ty = self._parse_sum_prod_type()
                return TyEffect(row, ty, loc)
            except ParseError:
                self.pos = saved
                del self.written_names[saved_names:]
        return self._parse_sum_prod_type()

    def _parse_eff_row(self) -> EffRow:
        loc = self._loc()
        # Empty row
        if self._check(KIND_PUNCT, '}'):
            return EffRow([], None, loc)
        # Row variable only
        if self._check(KIND_ROWVAR) and (
                self._check2(KIND_PUNCT) and self._peek2().value == '}'):
            rv = self._advance().value
            return EffRow([], rv, loc)
        entries = []
        row_var = None
        while True:
            if self._check(KIND_ROWVAR) and (
                    self._check2(KIND_PUNCT) and self._peek2().value in ('}', '|')):
                # Bare row variable
                break
            if self.glass_ir:
                # Rows key effects by short name (typecheck); Glass IR
                # writes them qualified.
                entry_name = self._parse_pascal_qual().parts[-1]
            else:
                entry_name = self._eat(KIND_PASCAL).value
            type_args = []
            while self._is_atom_type_start() and not self._check(KIND_PUNCT, '}'):
                type_args.append(self._parse_atom_type())
            entries.append((entry_name, type_args))
            if not self._try_eat(KIND_PUNCT, ','):
                break
        if self._try_eat(KIND_PUNCT, '|'):
            row_var = self._eat(KIND_ROWVAR).value
        return EffRow(entries, row_var, loc)

    def _parse_sum_prod_type(self) -> Any:
        loc = self._loc()
        lhs = self._parse_app_type()
        while self._check(KIND_OP, '⊕') or self._check(KIND_OP, '⊗'):
            op = self._advance().value
            rhs = self._parse_app_type()
            lhs = TyApp(TyApp(TyCon(QualName([op], loc), loc), lhs, loc), rhs, loc)
        return lhs

    def _parse_app_type(self) -> Any:
        loc = self._loc()
        head = self._parse_atom_type()
        while self._is_atom_type_start() and not self._check(KIND_OP, '→') \
                and not self._check(KIND_PUNCT, '=>'):
            arg = self._parse_atom_type()
            head = TyApp(head, arg, head.loc)
        return head

    def _is_atom_type_start(self) -> bool:
        t = self._peek()
        if t.kind == KIND_PASCAL:
            return True
        if t.kind in (KIND_TYPEVAR, KIND_ROWVAR):
            return True
        if t.kind == KIND_OP and t.value in ('⊤', '⊥', '∅'):
            return True
        if t.kind == KIND_PUNCT and t.value == '(':
            return True
        # Note: '{' not included — record types as atom type args must be
        # parenthesized. This prevents instance/class braces from being
        # consumed as record type arguments.
        return False

    def _parse_atom_type(self) -> Any:
        loc = self._loc()
        t = self._peek()

        if t.kind == KIND_OP and t.value == '⊤':
            self._advance()
            return TyUnit(loc)
        if t.kind == KIND_OP and t.value == '⊥':
            self._advance()
            return TyBottom(loc)
        if t.kind == KIND_OP and t.value == '∅':
            self._advance()
            return TyEmpty(loc)

        if t.kind in (KIND_TYPEVAR, KIND_ROWVAR):
            self._advance()
            return TyVar(t.value, loc)

        if t.kind == KIND_PASCAL:
            name = self._parse_pascal_qual()
            return TyCon(name, loc)

        if (self.glass_ir and t.kind == KIND_PUNCT and t.value == '('
                and self._check2(KIND_SNAKE)
                and self.tokens[min(self.pos + 2, len(self.tokens) - 1)].value == ':'):
            return self._parse_dict_type()

        if t.kind == KIND_PUNCT and t.value == '(':
            self._advance()
            # Check for unit: ()
            if self._check(KIND_PUNCT, ')'):
                self._advance()
                return TyUnit(loc)
            first = self._parse_type()
            if self._try_eat(KIND_PUNCT, ','):
                # Tuple type
                elems = [first]
                elems.append(self._parse_type())
                while self._try_eat(KIND_PUNCT, ','):
                    elems.append(self._parse_type())
                self._eat(KIND_PUNCT, ')')
                return TyTuple(elems, loc)
            self._eat(KIND_PUNCT, ')')
            return first

        if t.kind == KIND_PUNCT and t.value == '{':
            self._advance()
            fields = self._parse_record_fields()
            self._eat(KIND_PUNCT, '}')
            return TyRecord(fields, loc)

        raise self._error(f"expected type, got {t.kind!r} {t.value!r}")

    # =========================================================================
    # Expressions
    # =========================================================================

    def _parse_expr(self) -> Any:
        loc = self._loc()
        t = self._peek()

        # let x [: T] = rhs  body
        if t.kind == KIND_KEYWORD and t.value == 'let':
            return self._parse_let_expr()

        # @name [: T] = rhs  body  or  @name ← rhs  body
        if t.kind == KIND_PUNCT and t.value == '@':
            return self._parse_pin_expr()

        # λ args → body
        if t.kind == KIND_KEYWORD and t.value == 'λ':
            return self._parse_lambda_expr()

        # fix λ ...
        if t.kind == KIND_KEYWORD and t.value == 'fix':
            return self._parse_fix_expr()

        # if cond then t else e
        if t.kind == KIND_KEYWORD and t.value == 'if':
            return self._parse_if_expr()

        # name ← rhs  body  (do-style effectful bind)
        # Lookahead: snake_name ←
        if t.kind == KIND_SNAKE and self._check2(KIND_OP, '←'):
            return self._parse_do_expr()

        return self._parse_ann_expr()

    def _parse_let_expr(self) -> ExprLet:
        # Bootstrap restriction: requires 'in' to separate rhs from body.
        # This avoids the ambiguity in 'let x = f y body' (is y part of
        # the rhs application or is it the body?).
        # Full spec: let x = rhs body (two Exprs, layout-disambiguated).
        loc = self._loc()
        self._eat(KIND_KEYWORD, 'let')
        pat = self._parse_pattern()
        type_ann = None
        if self._try_eat(KIND_PUNCT, ':'):
            type_ann = self._parse_type()
        self._eat(KIND_PUNCT, '=')
        rhs = self._parse_expr()
        self._eat(KIND_KEYWORD, 'in')
        body = self._parse_expr()
        return ExprLet(pat, type_ann, rhs, body, loc)

    def _parse_pin_expr(self) -> ExprPin:
        # Bootstrap restriction: requires 'in' to separate rhs from body.
        loc = self._loc()
        self._eat(KIND_PUNCT, '@')
        name = self._eat(KIND_SNAKE).value
        type_ann = None
        if self._check(KIND_OP, '←'):
            self._advance()
            rhs = self._parse_expr()
            self._eat(KIND_KEYWORD, 'in')
            body = self._parse_expr()
            return ExprPin(name, None, rhs, body, loc)
        if self._try_eat(KIND_PUNCT, ':'):
            type_ann = self._parse_type()
        self._eat(KIND_PUNCT, '=')
        rhs = self._parse_expr()
        self._eat(KIND_KEYWORD, 'in')
        body = self._parse_expr()
        return ExprPin(name, type_ann, rhs, body, loc)

    def _parse_lambda_expr(self) -> ExprLam:
        loc = self._loc()
        self._eat(KIND_KEYWORD, 'λ')
        params = []
        while not self._check(KIND_OP, '→'):
            params.append(self._parse_atom_pat())
        self._eat(KIND_OP, '→')
        body = self._parse_expr()
        return ExprLam(params, body, loc)

    def _parse_fix_expr(self) -> ExprFix:
        loc = self._loc()
        self._eat(KIND_KEYWORD, 'fix')
        lam = self._parse_lambda_expr()
        return ExprFix(lam, loc)

    def _parse_if_expr(self) -> ExprIf:
        loc = self._loc()
        self._eat(KIND_KEYWORD, 'if')
        cond = self._parse_expr()
        self._eat(KIND_KEYWORD, 'then')
        then_ = self._parse_expr()
        self._eat(KIND_KEYWORD, 'else')
        else_ = self._parse_expr()
        return ExprIf(cond, then_, else_, loc)

    def _parse_do_expr(self) -> ExprDo:
        # Bootstrap restriction: requires 'in' to separate rhs from body.
        loc = self._loc()
        name = self._eat(KIND_SNAKE).value
        self._eat(KIND_OP, '←')
        rhs = self._parse_expr()
        self._eat(KIND_KEYWORD, 'in')
        body = self._parse_expr()
        return ExprDo(name, rhs, body, loc)

    def _parse_ann_expr(self) -> Any:
        loc = self._loc()
        expr = self._parse_op_expr()
        if self._try_eat(KIND_PUNCT, ':'):
            ty = self._parse_type()
            return ExprAnn(expr, ty, loc)
        # where clause: expr where { name = rhs ; ... }
        # Desugars to nested let: let name = rhs in ... in expr
        if self._check(KIND_KEYWORD, 'where'):
            return self._desugar_where(expr, loc)
        return expr

    def _desugar_where(self, body_expr: Any, loc) -> Any:
        """Desugar `expr where { n1 = e1 ; n2 = e2 }` to nested ExprLet."""
        self._eat(KIND_KEYWORD, 'where')
        self._eat(KIND_PUNCT, '{')
        bindings: list[tuple[str, Any, Any]] = []  # (name, type_ann, rhs)
        while not self._check(KIND_PUNCT, '}'):
            name = self._eat(KIND_SNAKE).value
            type_ann = None
            if self._try_eat(KIND_PUNCT, ':'):
                type_ann = self._parse_type()
            self._eat(KIND_PUNCT, '=')
            rhs = self._parse_expr()
            bindings.append((name, type_ann, rhs))
            # Allow ; or newline as separator (try_eat is lenient)
            self._try_eat(KIND_PUNCT, ';')
        self._eat(KIND_PUNCT, '}')
        # Build nested let from last binding inward
        result = body_expr
        for name, type_ann, rhs in reversed(bindings):
            result = ExprLet(PatVar(name, loc), type_ann, rhs, result, loc)
        return result

    # -- operator precedence climbing --

    def _parse_op_expr(self) -> Any:
        return self._parse_compose_expr()

    def _parse_compose_expr(self) -> Any:
        loc = self._loc()
        lhs = self._parse_or_expr()
        while self._check(KIND_OP, '|>'):
            op = self._advance().value
            rhs = self._parse_or_expr()
            lhs = ExprOp(op, lhs, rhs, loc)
        return lhs

    def _parse_or_expr(self) -> Any:
        loc = self._loc()
        lhs = self._parse_and_expr()
        while self._check(KIND_OP, '·') or self._check(KIND_OP, '∨'):
            op = self._advance().value
            rhs = self._parse_and_expr()
            lhs = ExprOp(op, lhs, rhs, loc)
        return lhs

    def _parse_and_expr(self) -> Any:
        loc = self._loc()
        lhs = self._parse_cmp_expr()
        while self._check(KIND_OP, '∧'):
            op = self._advance().value
            rhs = self._parse_cmp_expr()
            lhs = ExprOp(op, lhs, rhs, loc)
        return lhs

    CMP_OPS = frozenset(['=', '≠', '≤', '≥', '<', '>', '∈', '∉', '⊆'])

    def _parse_cmp_expr(self) -> Any:
        loc = self._loc()
        lhs = self._parse_concat_expr()
        while self._check(KIND_OP) and self._peek().value in self.CMP_OPS:
            op = self._advance().value
            rhs = self._parse_concat_expr()
            lhs = ExprOp(op, lhs, rhs, loc)
        return lhs

    def _parse_concat_expr(self) -> Any:
        loc = self._loc()
        lhs = self._parse_add_expr()
        while self._check(KIND_OP, '++'):
            op = self._advance().value
            rhs = self._parse_add_expr()
            lhs = ExprOp(op, lhs, rhs, loc)
        return lhs

    def _parse_add_expr(self) -> Any:
        loc = self._loc()
        lhs = self._parse_mul_expr()
        while self._check(KIND_OP, '+') or self._check(KIND_OP, '-'):
            op = self._advance().value
            rhs = self._parse_mul_expr()
            lhs = ExprOp(op, lhs, rhs, loc)
        return lhs

    def _parse_mul_expr(self) -> Any:
        loc = self._loc()
        lhs = self._parse_cons_expr()
        # Note: 'mod' (modulo) is NOT supported as an infix keyword operator
        # in the bootstrap — it conflicts with 'mod' module declarations.
        # Use the prelude function instead: Core.Nat.rem foo bar
        while self._check(KIND_OP) and self._peek().value in ('*', '÷', '/', '^'):
            op = self._advance().value
            rhs = self._parse_cons_expr()
            lhs = ExprOp(op, lhs, rhs, loc)
        return lhs

    def _parse_cons_expr(self) -> Any:
        loc = self._loc()
        lhs = self._parse_unary_expr()
        if self._check(KIND_PUNCT, '::'):
            self._advance()
            rhs = self._parse_cons_expr()   # right-associative
            return ExprOp('::', lhs, rhs, loc)
        return lhs

    def _parse_unary_expr(self) -> Any:
        loc = self._loc()
        if self._check(KIND_OP, '-'):
            self._advance()
            operand = self._parse_unary_expr()
            return ExprUnary('-', operand, loc)
        if self._check(KIND_OP, '¬'):
            self._advance()
            operand = self._parse_unary_expr()
            return ExprUnary('¬', operand, loc)
        return self._parse_with_expr()

    def _parse_with_expr(self) -> Any:
        loc = self._loc()
        expr = self._parse_app_expr()
        if self._check(KIND_KEYWORD, 'with'):
            self._advance()
            self._eat(KIND_PUNCT, '(')
            dict_ = self._parse_expr()
            self._eat(KIND_PUNCT, ')')
            extra_args = []
            while self._is_app_arg_start():
                extra_args.append(self._parse_app_arg())
            return ExprWith(expr, dict_, extra_args, loc)
        # Record update: expr { field = val, ... }
        # '{' not in _is_app_arg_start (to protect match/handle braces), but
        # a name followed by '=' inside { } means record update.
        if self._check(KIND_PUNCT, '{'):
            t2 = self._peek2()
            if t2 is not None and t2.kind in (KIND_SNAKE, KIND_TYPEVAR, KIND_ROWVAR):
                saved = self.pos
                saved_names = len(self.written_names)
                try:
                    self._advance()   # consume '{'
                    fields = self._parse_record_update_fields()
                    self._eat(KIND_PUNCT, '}')
                    return ExprRecordUpdate(expr, fields, loc)
                except ParseError:
                    self.pos = saved
                    del self.written_names[saved_names:]
        return expr

    def _parse_record_update_fields(self) -> list[tuple[str, Any]]:
        """Parse  name = expr  pairs (for record update expressions)."""
        fields = []
        while not self._check(KIND_PUNCT, '}'):
            t = self._peek()
            if t.kind in (KIND_SNAKE, KIND_TYPEVAR, KIND_ROWVAR):
                f_name = self._advance().value
            else:
                f_name = self._eat(KIND_SNAKE).value
            self._eat(KIND_PUNCT, '=')
            f_val = self._parse_expr()
            fields.append((f_name, f_val))
            if not self._try_eat(KIND_PUNCT, ','):
                break
        return fields

    def _parse_app_expr(self) -> Any:
        loc = self._loc()
        head = self._parse_app_head()
        while self._is_app_arg_start():
            arg = self._parse_app_arg()
            head = ExprApp(head, arg, loc)
        return head

    def _parse_app_head(self) -> Any:
        if self._check(KIND_KEYWORD, 'handle'):
            return self._parse_handle_expr()
        if self._check(KIND_KEYWORD, 'match'):
            return self._parse_match_expr()
        return self._parse_atom_expr()

    def _is_app_arg_start(self) -> bool:
        t = self._peek()
        if t.kind == KIND_NAT:
            return True
        if t.kind in (KIND_TEXT, KIND_RAWTEXT, KIND_BYTES, KIND_HEXBYTES):
            return True
        if t.kind == KIND_SNAKE:
            # In class default context, stop if this looks like a new member
            # (snake_ident followed by ':' for type annotation).
            if self._in_class_default:
                next_t = self.tokens[min(self.pos + 1, len(self.tokens) - 1)]
                if next_t.kind == KIND_PUNCT and next_t.value == ':':
                    return False
            return True
        if t.kind == KIND_PASCAL:
            return True
        if t.kind == KIND_TYPEVAR:
            return True
        if t.kind == KIND_ROWVAR:
            return True
        if t.kind == KIND_PUNCT and t.value == '(':
            return True
        if t.kind == KIND_PUNCT and t.value == '[':
            return True
        if self.glass_ir and t.kind == KIND_PINLIT:
            return True
        # Note: '{' is NOT an app arg start. Record literals as args must be
        # parenthesized: f ({x = 1, y = 2}). This prevents match/handle braces
        # from being consumed as record-literal arguments to the scrutinee.
        if t.kind == KIND_OP and t.value == '⊤':
            return True
        if t.kind == KIND_KEYWORD and t.value in ('True', 'False', 'Unit', 'Never'):
            return True
        if t.kind == KIND_KEYWORD and t.value in ('handle', 'match'):
            return True
        return False

    def _parse_app_arg(self) -> Any:
        if self.glass_ir and self._check(KIND_PUNCT, '['):
            # Glass IR DictArg (spec/01-glass-ir.md §3.5).  Resolved ASTs
            # hold no list literals (scope.resolve desugars them), so `[` in
            # argument position is unambiguous.
            loc = self._loc()
            self._advance()
            e = self._parse_expr()
            self._eat(KIND_PUNCT, ']')
            return ExprDictArg(e, loc)
        if self._check(KIND_KEYWORD, 'handle'):
            return self._parse_handle_expr()
        if self._check(KIND_KEYWORD, 'match'):
            return self._parse_match_expr()
        return self._parse_atom_expr()

    def _parse_handle_expr(self) -> ExprHandle:
        loc = self._loc()
        self._eat(KIND_KEYWORD, 'handle')
        comp = self._parse_expr()
        self._eat(KIND_PUNCT, '{')
        arms = []
        while self._check(KIND_PUNCT, '|'):
            arms.append(self._parse_handler_arm())
        self._eat(KIND_PUNCT, '}')
        return ExprHandle(comp, arms, loc)

    def _parse_handler_arm(self) -> Any:
        loc = self._loc()
        self._eat(KIND_PUNCT, '|')
        if self._check(KIND_KEYWORD, 'return'):
            self._advance()
            pat = self._parse_pattern()
            self._eat(KIND_OP, '→')
            body = self._parse_expr()
            return HandlerReturn(pat, body, loc)
        once = bool(self._try_eat(KIND_KEYWORD, 'once'))
        if self.glass_ir:
            # The resolved AST names an op fully qualified (`M.Eff.op`).
            op_name = '.'.join(self._parse_qual_name().parts)
        else:
            op_name = self._eat(KIND_SNAKE).value
        arg_pats = []
        # Consume atom patterns until the last snake before →
        # The last snake before → is the continuation variable (resume).
        # Strategy: peek ahead to find the last snake name before the →.
        while not self._at_end():
            # If next is snake and the one after is →, this is the resume var
            if self._check(KIND_SNAKE) and self._check2(KIND_OP, '→'):
                break
            if not self._is_atom_pat_start():
                break
            arg_pats.append(self._parse_atom_pat())
        resume = self._eat(KIND_SNAKE).value
        self._eat(KIND_OP, '→')
        body = self._parse_expr()
        return HandlerOp(once, op_name, arg_pats, resume, body, loc)

    def _parse_match_expr(self) -> ExprMatch:
        loc = self._loc()
        self._eat(KIND_KEYWORD, 'match')
        scrutinee = self._parse_expr()
        self._eat(KIND_PUNCT, '{')
        if not self._check(KIND_PUNCT, '|'):
            raise self._error("expected at least one match arm (|)")
        arms = []
        while self._check(KIND_PUNCT, '|'):
            arms.append(self._parse_match_arm())
        self._eat(KIND_PUNCT, '}')
        return ExprMatch(scrutinee, arms, loc)

    def _parse_match_arm(self) -> tuple[Any, Any, Any]:
        self._eat(KIND_PUNCT, '|')
        pat = self._parse_pattern()
        guard = None
        if self._check(KIND_KEYWORD, 'if'):
            self._advance()
            guard = self._parse_app_expr()
        self._eat(KIND_OP, '→')
        body = self._parse_expr()
        return (pat, guard, body)

    def _parse_atom_expr(self) -> Any:
        loc = self._loc()
        t = self._peek()

        # Boolean / unit / never keyword literals
        if t.kind == KIND_KEYWORD and t.value in ('True', 'False', 'Unit', 'Never'):
            self._advance()
            return ExprVar(QualName([t.value], loc), loc)

        # Unit: () / operator sections: (+), (+ 1), (1 +)
        if t.kind == KIND_PUNCT and t.value == '(':
            self._advance()
            if self._check(KIND_PUNCT, ')'):
                self._advance()
                return ExprUnit(loc)

            # Check for operator section: (op ...) or (op)
            if self._check(KIND_OP) and self._peek().value not in ('→', '←', '¬'):
                op_tok = self._peek()
                op = op_tok.value
                next_tok = self._peek2()
                if next_tok.kind == KIND_PUNCT and next_tok.value == ')':
                    # Full section: (+) → λ __sec_a __sec_b → __sec_a + __sec_b
                    self._advance()  # consume op
                    self._advance()  # consume )
                    va = QualName(['__sec_a'], loc)
                    vb = QualName(['__sec_b'], loc)
                    body = ExprOp(op, ExprVar(va, loc), ExprVar(vb, loc), loc)
                    return ExprLam([PatVar('__sec_a', loc), PatVar('__sec_b', loc)], body, loc)
                else:
                    # Right section: (+ expr) → λ __sec_a → __sec_a + expr
                    self._advance()  # consume op
                    rhs = self._parse_expr()
                    self._eat(KIND_PUNCT, ')')
                    va = QualName(['__sec_a'], loc)
                    body = ExprOp(op, ExprVar(va, loc), rhs, loc)
                    return ExprLam([PatVar('__sec_a', loc)], body, loc)

            # Try parsing expression; if it fails (e.g. left section),
            # backtrack and try left section parsing
            saved_pos = self.pos
            saved_names = len(self.written_names)
            try:
                first = self._parse_expr()
            except ParseError:
                # Might be a left section: (expr op)
                self.pos = saved_pos
                del self.written_names[saved_names:]
                first = self._parse_cons_expr()
                if self._check(KIND_OP) and self._peek().value not in ('→', '←', '¬'):
                    op = self._peek().value
                    next_tok = self._peek2()
                    if next_tok.kind == KIND_PUNCT and next_tok.value == ')':
                        self._advance()  # consume op
                        self._advance()  # consume )
                        vb = QualName(['__sec_b'], loc)
                        body = ExprOp(op, first, ExprVar(vb, loc), loc)
                        return ExprLam([PatVar('__sec_b', loc)], body, loc)
                raise  # re-raise if not a left section

            # Left section: (expr op) → λ __sec_b → expr op __sec_b
            if self._check(KIND_OP) and self._peek().value not in ('→', '←', '¬'):
                op = self._peek().value
                next_tok = self._peek2()
                if next_tok.kind == KIND_PUNCT and next_tok.value == ')':
                    self._advance()  # consume op
                    self._advance()  # consume )
                    vb = QualName(['__sec_b'], loc)
                    body = ExprOp(op, first, ExprVar(vb, loc), loc)
                    return ExprLam([PatVar('__sec_b', loc)], body, loc)

            if self._try_eat(KIND_PUNCT, ','):
                elems = [first, self._parse_expr()]
                while self._try_eat(KIND_PUNCT, ','):
                    elems.append(self._parse_expr())
                self._eat(KIND_PUNCT, ')')
                return ExprTuple(elems, loc)
            self._eat(KIND_PUNCT, ')')
            return first

        # List literal: [a, b, c] or []
        if t.kind == KIND_PUNCT and t.value == '[':
            return self._parse_list_expr()

        # Record literal: { field = expr, ... }
        if t.kind == KIND_PUNCT and t.value == '{':
            return self._parse_record_expr()

        # Nat literal
        if t.kind == KIND_NAT:
            self._advance()
            return ExprNat(t.value, loc)

        # Text literals
        if t.kind == KIND_TEXT:
            self._advance()
            if isinstance(t.value, list):
                # Interpolated text: desugar to text_concat chain
                return self._desugar_interpolation(t.value, loc)
            return ExprText(t.value, loc)
        if t.kind == KIND_RAWTEXT:
            self._advance()
            return ExprRawText(t.value, loc)
        if t.kind == KIND_BYTES:
            self._advance()
            return ExprBytes(t.value, loc)
        if t.kind == KIND_HEXBYTES:
            self._advance()
            return ExprHexBytes(t.value, loc)

        # ⊤ unit value
        if t.kind == KIND_OP and t.value == '⊤':
            self._advance()
            return ExprUnit(loc)

        # Glass IR pin reference: pin#h
        if self.glass_ir and t.kind == KIND_PINLIT:
            self._advance()
            return ExprPinRef(t.value, loc)

        # Glass IR dictionary projection: d.m
        if (self.glass_ir and t.kind == KIND_SNAKE and self._check2(KIND_PUNCT, '.')
                and self.tokens[min(self.pos + 2, len(self.tokens) - 1)].kind == KIND_SNAKE):
            d = self._advance().value
            self._advance()
            m = self._advance().value
            return ExprDictProj(d, m, loc)

        # Variable or constructor (possibly qualified)
        if t.kind in (KIND_SNAKE, KIND_TYPEVAR, KIND_ROWVAR, KIND_PASCAL):
            name = self._parse_qual_name()
            return ExprVar(name, loc)

        raise self._error(f"unexpected token {t.kind!r} {t.value!r} in expression")

    def _desugar_interpolation(self, fragments: list, loc) -> Any:
        """Desugar interpolated text fragments into text_concat/show chain.

        Fragments: list of str | ('interp', raw_expr_text).
        Result: text_concat(frag1, text_concat(frag2, ...))
        where interp fragments become show(parsed_expr).
        """
        from bootstrap.lexer import lex
        parts = []
        for frag in fragments:
            if isinstance(frag, tuple) and frag[0] == 'interp':
                # Parse the raw expression text
                tokens = lex(frag[1], f'{loc.file}:interp')
                sub_parser = Parser(tokens, f'{loc.file}:interp')
                expr = sub_parser._parse_expr()
                # Wrap in show(expr)
                show_var = ExprVar(QualName(['show'], loc), loc)
                parts.append(ExprApp(show_var, expr, loc))
            elif frag:  # non-empty string literal
                parts.append(ExprText(frag, loc))

        if not parts:
            return ExprText('', loc)
        if len(parts) == 1:
            return parts[0]

        # Build right-associative text_concat chain
        concat_var = ExprVar(QualName(['text_concat'], loc), loc)
        result = parts[-1]
        for part in reversed(parts[:-1]):
            result = ExprApp(ExprApp(concat_var, part, loc), result, loc)
        return result

    def _parse_list_expr(self) -> ExprList:
        loc = self._loc()
        self._eat(KIND_PUNCT, '[')
        if self._check(KIND_PUNCT, ']'):
            self._advance()
            return ExprList([], loc)
        elems = [self._parse_expr()]
        while self._try_eat(KIND_PUNCT, ','):
            if self._check(KIND_PUNCT, ']'):
                break
            elems.append(self._parse_expr())
        self._eat(KIND_PUNCT, ']')
        return ExprList(elems, loc)

    def _parse_record_field_name(self) -> str:
        """Parse a field name — accepts snake_case, type vars, and row vars."""
        t = self._peek()
        if t.kind in (KIND_SNAKE, KIND_TYPEVAR, KIND_ROWVAR):
            return self._advance().value
        return self._eat(KIND_SNAKE).value

    def _parse_record_expr(self) -> ExprRecord:
        loc = self._loc()
        self._eat(KIND_PUNCT, '{')
        fields = []
        while not self._check(KIND_PUNCT, '}'):
            f_name = self._parse_record_field_name()
            if self._try_eat(KIND_PUNCT, '='):
                f_val = self._parse_expr()
            else:
                # Punning: { x } means { x = x }
                f_val = ExprVar(QualName([f_name], loc), loc)
            fields.append((f_name, f_val))
            if not self._try_eat(KIND_PUNCT, ','):
                break
        self._eat(KIND_PUNCT, '}')
        return ExprRecord(fields, loc)

    # =========================================================================
    # Patterns
    # =========================================================================

    def _parse_pattern(self) -> Any:
        return self._parse_or_pat()

    def _parse_or_pat(self) -> Any:
        loc = self._loc()
        first = self._parse_as_pat()
        if not self._check(KIND_PUNCT, '|'):
            return first
        pats = [first]
        while self._check(KIND_PUNCT, '|'):
            self._advance()
            pats.append(self._parse_as_pat())
        return PatOr(pats, loc)

    def _parse_as_pat(self) -> Any:
        loc = self._loc()
        pat = self._parse_cons_pat()
        if self._check(KIND_KEYWORD, 'as'):
            self._advance()
            name = self._eat(KIND_SNAKE).value
            return PatAs(pat, name, loc)
        return pat

    def _parse_cons_pat(self) -> Any:
        loc = self._loc()
        # Constructor pattern: PascalName AtomPat* or keyword constructor (True/False/Unit/Never)
        t = self._peek()
        if t.kind == KIND_PASCAL or (t.kind == KIND_KEYWORD and t.value in ('True', 'False', 'Unit', 'Never')):
            if t.kind == KIND_PASCAL:
                name = self._parse_pascal_qual()
            else:
                self._advance()
                name = QualName([t.value], loc)
            args = []
            while self._is_atom_pat_start():
                args.append(self._parse_atom_pat())
            return PatCon(name, args, loc)
        pat = self._parse_atom_pat()
        # Infix cons: pat :: pat
        if self._check(KIND_PUNCT, '::'):
            self._advance()
            tail = self._parse_cons_pat()
            return PatCons(pat, tail, loc)
        return pat

    def _is_atom_pat_start(self) -> bool:
        t = self._peek()
        if t.kind in (KIND_SNAKE, KIND_TYPEVAR, KIND_ROWVAR):
            return t.value != '_' or True
        if t.kind == KIND_PASCAL:
            return True
        if t.kind == KIND_KEYWORD and t.value in ('True', 'False', 'Unit', 'Never'):
            return True
        if t.kind == KIND_NAT or t.kind == KIND_TEXT or t.kind == KIND_BYTES:
            return True
        if t.kind == KIND_PUNCT and t.value in ('(', '[', '{'):
            return True
        if t.kind == KIND_OP and t.value == '_':
            return True
        return False

    def _parse_atom_pat(self) -> Any:
        loc = self._loc()
        t = self._peek()

        # Wildcard
        if t.kind == KIND_SNAKE and t.value == '_':
            self._advance()
            return PatWild(loc)
        if t.kind == KIND_PUNCT and t.value == '_':
            self._advance()
            return PatWild(loc)

        # Nat literal
        if t.kind == KIND_NAT:
            self._advance()
            return PatNat(t.value, loc)

        # Text literal
        if t.kind == KIND_TEXT:
            self._advance()
            return PatText(t.value, loc)

        # Bytes literal
        if t.kind == KIND_BYTES or t.kind == KIND_HEXBYTES:
            self._advance()
            return PatNat(0, loc)   # placeholder; bytes patterns rare in bootstrap

        # Variable pattern (snake_case only, not keyword)
        if t.kind in (KIND_SNAKE, KIND_TYPEVAR, KIND_ROWVAR):
            if t.kind == KIND_SNAKE and t.value == '_':
                self._advance()
                return PatWild(loc)
            self._advance()
            return PatVar(t.value, loc)

        # Parenthesized or tuple pattern
        if t.kind == KIND_PUNCT and t.value == '(':
            self._advance()
            first = self._parse_pattern()
            if self._try_eat(KIND_PUNCT, ','):
                pats = [first, self._parse_pattern()]
                while self._try_eat(KIND_PUNCT, ','):
                    pats.append(self._parse_pattern())
                self._eat(KIND_PUNCT, ')')
                return PatTuple(pats, loc)
            self._eat(KIND_PUNCT, ')')
            return first

        # Record pattern: { field = pat, ... }
        if t.kind == KIND_PUNCT and t.value == '{':
            return self._parse_record_pat()

        # List pattern
        if t.kind == KIND_PUNCT and t.value == '[':
            return self._parse_list_pat()

        # Constructor (bare PascalName with no args — args consumed by caller)
        if t.kind == KIND_PASCAL:
            name = self._parse_pascal_qual()
            return PatCon(name, [], loc)

        # Keyword constructors: True, False, Unit, Never
        if t.kind == KIND_KEYWORD and t.value in ('True', 'False', 'Unit', 'Never'):
            self._advance()
            return PatCon(QualName([t.value], loc), [], loc)

        raise self._error(f"expected pattern, got {t.kind!r} {t.value!r}")

    def _parse_list_pat(self) -> PatList:
        loc = self._loc()
        self._eat(KIND_PUNCT, '[')
        if self._check(KIND_PUNCT, ']'):
            self._advance()
            return PatList([], loc)
        pats = [self._parse_pattern()]
        while self._try_eat(KIND_PUNCT, ','):
            if self._check(KIND_PUNCT, ']'):
                break
            pats.append(self._parse_pattern())
        self._eat(KIND_PUNCT, ']')
        return PatList(pats, loc)

    def _parse_record_pat(self) -> 'PatRecord':
        loc = self._loc()
        self._eat(KIND_PUNCT, '{')
        fields = []
        while not self._check(KIND_PUNCT, '}'):
            f_name = self._parse_record_field_name()
            if self._try_eat(KIND_PUNCT, '='):
                f_pat = self._parse_pattern()
            else:
                # Punning: { x } means { x = x }
                f_pat = PatVar(f_name, loc)
            fields.append((f_name, f_pat))
            if not self._try_eat(KIND_PUNCT, ','):
                break
        self._eat(KIND_PUNCT, '}')
        return PatRecord(fields, loc)

    # =========================================================================
    # Predicates (parsed but ignored in bootstrap)
    # =========================================================================

    def _parse_pred(self) -> Any:
        """
        Parse a predicate expression. In the bootstrap we store the raw token
        sequence and don't attempt to evaluate or check it.
        """
        tokens = []
        depth = 0
        while not self._at_end():
            t = self._peek()
            if t.kind == KIND_PUNCT and t.value == '(':
                depth += 1
            if t.kind == KIND_PUNCT and t.value == ')':
                if depth == 0:
                    break
                depth -= 1
            tokens.append(self._advance())
        return ('pred_tokens', tokens)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

@dataclass
class GirPinDecl:
    """A Glass IR pin declaration: the pin `pin` (hex) is bound to `name`."""
    pin: str
    name: str
    ty: Any
    loc: Loc


def _has_constraint(ty: Any) -> bool:
    if isinstance(ty, TyConstrained):
        return True
    if isinstance(ty, TyForall):
        return _has_constraint(ty.body)
    return False


def _type_names(ty: Any, out: list | None = None) -> list[str]:
    """The TyCon names in `ty`, in order, as written."""
    import dataclasses
    out = [] if out is None else out
    if isinstance(ty, TyCon):
        out.append('.'.join(ty.name.parts))
    elif isinstance(ty, (list, tuple)):
        for x in ty:
            _type_names(x, out)
    elif dataclasses.is_dataclass(ty) and not isinstance(ty, type):
        for f in dataclasses.fields(ty):
            if f.name != 'loc':
                _type_names(getattr(ty, f.name), out)
    return out


def _lower_type_names(ty: Any) -> Any:
    """Replace each qualified TyCon name in `ty` by its last component."""
    import dataclasses
    if isinstance(ty, TyCon):
        if len(ty.name.parts) > 1:
            return TyCon(QualName([ty.name.parts[-1]], ty.name.loc), ty.loc)
        return ty
    if isinstance(ty, list):
        return [_lower_type_names(x) for x in ty]
    if isinstance(ty, tuple):
        return tuple(_lower_type_names(x) for x in ty)
    if dataclasses.is_dataclass(ty) and not isinstance(ty, type):
        changes = {}
        for f in dataclasses.fields(ty):
            v = getattr(ty, f.name)
            nv = _lower_type_names(v)
            if nv is not v:
                changes[f.name] = nv
        return dataclasses.replace(ty, **changes) if changes else ty
    return ty


def parse(tokens: list[Token], filename: str = '<stdin>') -> Program:
    """
    Parse a Gallowglass restricted-dialect token stream into an AST.

    Args:
        tokens:   Output of bootstrap.lexer.lex().
        filename: Used in error messages.

    Returns:
        Program AST node.

    Raises:
        ParseError on any syntax error.
    """
    return Parser(tokens, filename).parse_program()
