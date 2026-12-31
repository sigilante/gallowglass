"""
Gallowglass bootstrap code generator.

Compiles the restricted Gallowglass dialect to PLAN values.

Scope: literals, variables, lambda/application, if/then/else,
       simple pattern matching on Nat and Bool, top-level lets
       (non-recursive and self-recursive).  Mutual recursion is
       deferred to a later milestone.

Reference: spec/04-plan-encoding.md
"""

from __future__ import annotations
from dataclasses import dataclass, field
from typing import Any

from bootstrap.ast import (
    Program,
    DeclLet, DeclType, DeclExt, DeclClass, DeclInst, DeclEff,
    Constructor, ClassMember, InstanceMember,
    ExprVar, ExprApp, ExprLam, ExprLet, ExprMatch, ExprIf,
    ExprNat, ExprText, ExprBytes, ExprHexBytes, ExprUnit, ExprTuple,
    ExprPin, ExprOp, ExprUnary, ExprAnn, ExprFix,
    ExprHandle, ExprDo, HandlerReturn, HandlerOp, ExprDictArg,
    PatVar, PatWild, PatCon, PatNat, PatTuple,
    TyConstrained, TyVar, TyApp,
)
from dev.harness.plan import P, L, A, N, is_nat, is_pin, is_law, is_app
from bootstrap import target as _target


def _mono_str(ty: Any) -> str:
    """A typecheck monotype as text, for diagnostics."""
    from bootstrap.typecheck import TMeta, TCon, TApp, TArr, TTup, TComp
    while isinstance(ty, TMeta) and ty.ref is not None:
        ty = ty.ref
    if isinstance(ty, TMeta):
        return '_'                       # a type the program leaves open
    if isinstance(ty, TCon):
        return ty.name.rsplit('.', 1)[-1]
    if isinstance(ty, TApp):
        args = []
        while isinstance(ty, TApp):
            args.insert(0, ty.arg)
            ty = ty.fun
            while isinstance(ty, TMeta) and ty.ref is not None:
                ty = ty.ref
        parts = [_mono_str(ty)] + [
            f'({s})' if ' ' in s and not s.startswith('(') else s
            for s in map(_mono_str, args)]
        return ' '.join(parts)
    if isinstance(ty, TArr):
        return f'({_mono_str(ty.dom)} → {_mono_str(ty.cod)})'
    if isinstance(ty, TTup):
        return '(' + ', '.join(_mono_str(e) for e in ty.elems) + ')'
    if isinstance(ty, TComp):
        return _mono_str(ty.ty)
    return str(ty)


class CodegenError(Exception):
    def __init__(self, msg: str, loc=None):
        if loc is not None:
            super().__init__(f"{loc.file}:{loc.line}:{loc.col}: error: {msg}")
        else:
            super().__init__(msg)
        self.loc = loc


@dataclass
class _MutualRef:
    """
    Sentinel stored in env.globals for cross-references inside a mutual SCC.
    During compilation of a mutual recursion group, every SCC member's FQ name
    (and short name) maps to a _MutualRef so that _compile_var can emit the
    correct shared-pin extraction + partial application.
    """
    index: int  # 0-based index in the shared selector row


# ---------------------------------------------------------------------------
# Name encoding
# ---------------------------------------------------------------------------

def encode_name(s: str) -> int:
    """Encode a string as a little-endian nat (UTF-8 bytes)."""
    b = s.encode('utf-8')
    if not b:
        return 0
    result = 0
    for i, byte in enumerate(b):
        result |= byte << (8 * i)
    return result


# ---------------------------------------------------------------------------
# Law body helpers
# ---------------------------------------------------------------------------

def bapp(f, *args):
    """
    Build a left-associative (0 f x1 x2 ...) call inside a law body.
    In a law body, (0 f x) means "apply f to x".
    bapp(f, x) = A(A(N(0), f), x)
    bapp(f, x, y) = A(A(N(0), A(A(N(0), f), x)), y)
    """
    return _target.current().call(f, *args)


def body_nat(k: int, arity: int):
    """
    Return the PLAN representation of the literal nat k inside a law body
    whose arity is `arity`. Nats 0..arity are de Bruijn slot indices in
    the law evaluator, so a literal k <= arity must escape the slot
    interpretation. Use the quote form `A(N(0), N(k))` — `(0 k)` in
    Plan-Asm syntax — which the runtime interprets as a constant value
    `k` regardless of slot count.

    Previously this used `P(N(k))` (an opcode-pin), but per Reaver's
    runtime `arity (P _ _ _) = 1`: every Pin'd Nat is a saturating
    opcode pin, so `P(N(0))` triggers `op 0` dispatch on application —
    and Reaver has no `op 0` case, crashing with `no primop ... of
    size = ...` when the placeholder gets used as a function. Quote
    form is unambiguously a value and never dispatches.
    """
    return _target.current().lit(k, arity)


def bquote(x):
    """The constant ``x`` in a law body, ``(0 x)``, as the current target
    spells it."""
    return _target.current().quote(x)


def bconst(x):
    """The constant value ``x`` (a global's pin, law or application) in a
    law body: Reaver places it raw, v1 quotes it."""
    return _target.current().const(x)


def blet(rhs, body):
    """``(1 rhs body)``: a let in a law body, as the current target spells
    it."""
    return _target.current().let(rhs, body)


class _PerTarget:
    """A class-level value whose law bodies depend on the target: built on
    first use under each target and cached, so it keeps one identity per
    target (emit_pla and the jets key on identity)."""

    def __init__(self, build):
        self._build = build
        self._cache: dict = {}

    def __get__(self, obj, cls=None):
        t = _target.current().name
        if t not in self._cache:
            self._cache[t] = self._build()
        return self._cache[t]


# ---------------------------------------------------------------------------
# Compile-time environment
# ---------------------------------------------------------------------------

@dataclass
class Env:
    """Compilation environment: maps names to their PLAN-level representations."""

    # Top-level names → Pin containing the compiled law (or raw PLAN value
    # for constructors / externals).
    globals: dict[str, Any] = field(default_factory=dict)

    # Local names (lambda params, let-bindings) → de Bruijn index (int).
    # The index is relative to the current law's arity.
    # locals[name] = de Bruijn index (1-based, left-to-right)
    locals: dict[str, int] = field(default_factory=dict)

    # Current law's arity (number of parameters so far).
    arity: int = 0

    # The FQ name of the function currently being compiled (for self-recursion).
    self_ref_name: str = ''

    # Optional: maps local param name → type key string (e.g. "Nat", "Text").
    # Type keys of parameters from the let's annotation (`_compile_lam_as_law`).
    param_types: dict = field(default_factory=dict)

    # True iff the next `_compile_expr` call from this Env is the
    # syntactic root of a law's body (or a continuation of a let-chain
    # rooted there).  Reaver's `lawExp` text-form parser only accepts
    # the `(1 rhs body)` bind form at that position; nested lets need
    # to be lambda-lifted into a sub-law.  Default False so any code
    # path that doesn't deliberately mark itself as "law-root" treats
    # the let as an expression-position let.  See AUDIT.md D8.
    top_of_law: bool = False

    def child(self) -> 'Env':
        """Return a shallow copy for a new scope.

        `top_of_law` is intentionally NOT propagated — `child()` is used
        for arm bodies, sub-expression contexts, etc., where the fresh
        env is no longer at the law's body root.  Callers that need to
        preserve `top_of_law` (currently `_compile_local_let` for the
        let-chain body, and `_compile_expr_pin` for the pin form's
        continuation) set it explicitly after `child()`.
        """
        return Env(globals=self.globals, locals=dict(self.locals), arity=self.arity,
                   self_ref_name=self.self_ref_name,
                   param_types=dict(self.param_types))

    def bind_param(self, name: str) -> 'Env':
        """Add a new parameter, incrementing arity.  Returns the new env."""
        new_env = self.child()
        new_env.arity = self.arity + 1
        # Shift all existing locals up by 1 (new param is inserted at position 1,
        # i.e. it gets index = new_arity = self.arity + 1 in the new frame).
        for k in new_env.locals:
            new_env.locals[k] += 1
        new_env.locals[name] = 1  # new param is always at index 1 in the *shifted* env
        # Wait, that's wrong. In PLAN law bodies:
        #   law {n arity body}: index 0 = self, index 1 = arg1, ..., index arity = argN
        # So if we have a law of arity 2 taking (x, y):
        #   x → index 1, y → index 2
        # When we add a new param to an existing arity-n env:
        #   the new param gets index (n+1), existing params keep their indices.
        # So we should NOT shift existing locals.
        new_env.locals = dict(self.locals)
        new_env.locals[name] = self.arity + 1
        new_env.arity = self.arity + 1
        return new_env

    def bind_param_typed(self, name: str, type_key: str) -> 'Env':
        """Like bind_param but also records the parameter's type key."""
        new_env = self.bind_param(name)
        new_env.param_types[name] = type_key
        return new_env


# ---------------------------------------------------------------------------
# Constructor table
# ---------------------------------------------------------------------------

@dataclass
class ConInfo:
    """Constructor metadata."""
    tag: int              # position in the type declaration
    arity: int            # number of fields
    fq_name: str          # fully-qualified constructor name
    type_name: str = ''   # short type name (e.g., 'List', 'Option')


# ---------------------------------------------------------------------------
# Compiler
# ---------------------------------------------------------------------------

class Compiler:
    """
    Compiles a resolved, type-checked Gallowglass program to a dict of
    top-level PLAN values.

    Usage:
        compiler = Compiler(module='Main')
        result = compiler.compile(program)
        # result: dict[str, Any]  (fq_name -> PLAN value)
    """

    def __init__(self, module: str = 'Main', pre_compiled: dict | None = None,
                 pre_class_methods: dict | None = None,
                 pre_class_defaults: dict | None = None,
                 pre_class_constraints: dict | None = None,
                 pre_con_info: dict | None = None,
                 expr_types: dict | None = None,
                 record_elaboration: bool = False,
                 explicit_dicts: bool = False,
                 evidence: Any = None,
                 pre_constrained: dict | None = None,
                 pre_inst_contexts: dict | None = None,
                 no_evidence_reason: str = '',
                 pre_default_obligations: dict | None = None):
        self.module = module
        # Dictionary evidence from the typechecker
        # (`bootstrap.typecheck.Evidence`, #133): which dictionary each use
        # of a constrained global or class method takes is read from it,
        # not guessed.  Constrained code compiled without it is an error;
        # no_evidence_reason says why there is none (a type error).
        self.evidence = evidence
        self.no_evidence_reason = no_evidence_reason
        # The dictionaries in scope while compiling a constrained let or
        # instance body: None, ('let', fq, entries) or ('inst', bundle,
        # entries, class fq); an entry is (class fq, type var, methods,
        # the names its parameters are bound to).
        self._dict_frame: tuple | None = None
        self._compiling_default: str | None = None
        # While a class default compiles inside a constrained instance:
        # ({class method fq: the instance's method global}, the instance's
        # dictionary parameter names), for `_default_self_ref`.
        self._default_self: tuple | None = None
        # The evidence of class default bodies, from the module that
        # declares the class: an instance in another module compiles the
        # default but has no evidence for it.  id(ExprVar) -> obligation;
        # ('classvar', method fq) -> the meta of the default's class
        # variable; ('error', method fq) -> the type error of a default
        # that did not check.
        self._default_obligations: dict = dict(pre_default_obligations or {})
        # Applied-head instance -> {head variable: meta} made by codegen
        # when there is no evidence (`_head_metas`); ids below zero, apart
        # from the type checker's.
        self._own_head_metas: dict = {}
        self._fresh_meta_id = 0
        # Glass IR (bootstrap/glass_ir_elab.py): when record_elaboration is
        # set, the compiler records the choices it makes that the source does
        # not show (dictionary parameters and arguments, which global a name
        # compiled to), so Glass IR can render them.  explicit_dicts compiles
        # a program whose dictionaries are already explicit (parsed Glass
        # IR): no dictionary is inserted implicitly.
        self.elab = ElabLog() if record_elaboration else None
        self.explicit_dicts = explicit_dicts
        # id(expr) -> typecheck monotype, populated by typecheck_with_types.
        # Kept for callers; codegen itself reads only `evidence`.
        self.expr_types: dict | None = expr_types
        # map fq_name → PLAN value (not pinned yet)
        self.compiled: dict[str, Any] = {}
        # constructor info table: fq_name → ConInfo
        self.con_info: dict[str, ConInfo] = {}
        # global env (fills in as we compile)
        self.env = Env()
        # effect op tag lookup: fq_op_name → tag (and short_name → tag)
        self.effect_op_tags: dict[str, int] = {}
        # Global op tag counter — ensures unique tags across all effects
        self._next_op_tag: int = 0
        # Typeclass info: class_fq → ordered list of method short names
        self._class_methods: dict[str, list[str]] = {}
        # Superclass constraints: class_fq → [(superclass_short, type_args)]
        self._class_constraints: dict[str, list] = {}
        # Default method bodies: class_fq → {method_short → resolved Expr}
        self._class_defaults: dict[str, dict[str, Any]] = {}
        # Constrained lets: fq → [(class_fq, [method_fq, ...])] per constraint
        self._constrained_lets: dict[str, list] = {}
        # Constrained lets: fq → [(class_fq, type var)], its dictionary
        # parameters in order (superclass-expanded), across modules.
        self._constrained_vars: dict[str, list] = dict(pre_constrained or {})
        # Instances: 'M.inst_C_T' → (class fq, [(class_fq, type var)], head
        # type fq or None), its class and type (instance names carry only
        # short names) and the dictionaries its methods take first, across
        # modules.
        self._inst_contexts: dict[str, tuple] = dict(pre_inst_contexts or {})
        # SCC groups: list of lists of FQ names (multi-member SCCs only)
        self.scc_groups: list[list[str]] = []
        # Register builtin constructors from scope resolver.
        # Bool: False = tag 0, True = tag 1 (conventional ordering)
        # These match the scope resolver's pre-declared 'True'/'False' bindings.
        self._register_builtins()
        # Pre-populate globals with values from already-compiled upstream modules.
        # This allows cross-module let references to resolve in _compile_var.
        if pre_compiled:
            self.env.globals.update(pre_compiled)
        # Pre-populate class metadata from upstream modules.
        # pre_class_methods: {class_fq: set(method_fq_names)} (Env.class_methods format)
        # Convert to {class_fq: [method_short_names]} (Compiler._class_methods format).
        if pre_class_methods:
            for class_fq, method_fqs in pre_class_methods.items():
                if class_fq not in self._class_methods:
                    shorts = [m.split('.')[-1] for m in sorted(method_fqs)]
                    self._class_methods[class_fq] = shorts
        # Pre-populate class defaults from upstream modules.
        if pre_class_defaults:
            for class_fq, defaults in pre_class_defaults.items():
                if class_fq not in self._class_defaults:
                    self._class_defaults[class_fq] = defaults
        # Pre-populate class constraints from upstream modules.
        if pre_class_constraints:
            for class_fq, constraints in pre_class_constraints.items():
                if class_fq not in self._class_constraints:
                    self._class_constraints[class_fq] = constraints
        # Pre-populate constructor info from upstream modules so cross-module
        # `match` patterns on imported ADTs (e.g. `Cons`, `Nil` from Core.List)
        # can be looked up by their FQ name during pattern compilation.
        if pre_con_info:
            for con_fq, info in pre_con_info.items():
                if con_fq not in self.con_info:
                    self.con_info[con_fq] = info

    # -----------------------------------------------------------------------
    # Builtins
    # -----------------------------------------------------------------------

    def _register_builtins(self) -> None:
        """Register builtin constructors and CPS helpers in the global env."""
        # Bool: False = 0 (tag 0), True = 1 (tag 1)
        # Scope resolver assigns FQ = bare name for builtins.
        builtins = {
            'False': N(0),   # Bool.False = tag 0
            'True':  N(1),   # Bool.True  = tag 1
            'Unit':  N(0),   # Unit = 0 (nullary)
        }
        for name, val in builtins.items():
            self.env.globals[name] = val
            self.con_info[name] = ConInfo(
                tag=int(val), arity=0, fq_name=name
            )
        # `pure v` — wrap a pure value as a no-op CPS computation.
        # Law of arity 3: (value, dispatch, k_open) → k_open(dispatch, value)
        # N(1)=value, N(2)=dispatch, N(3)=k_open
        # Open-continuation protocol: k_open is 2-arg (dispatch, value).
        pure_law = L(3, encode_name('pure'), bapp(bapp(N(3), N(2)), N(1)))
        self.env.globals['pure'] = pure_law
        # `run comp` — execute a CPS computation with null dispatch and id_open.
        # N(1)=comp, P(_NULL_DISPATCH)=dispatch_parent, P(_ID_OPEN)=open continuation
        run_law = L(1, encode_name('run'),
                     bapp(bapp(N(1), P(self._NULL_DISPATCH)), P(self._ID_OPEN)))
        self.env.globals['run'] = run_law

    # -----------------------------------------------------------------------
    # Entry point
    # -----------------------------------------------------------------------

    def compile(self, program: Program) -> dict[str, Any]:
        """
        Compile a program.  Returns a dict mapping FQ names to PLAN values.
        The values are NOT pinned (caller may pin them).
        """
        self._ensure_evidence(program)
        # Pass 1: register type declarations (constructors)
        for decl in program.decls:
            if isinstance(decl, DeclType):
                self._register_type(decl)

        # Pass 2: register external declarations as opaque pins
        for decl in program.decls:
            if isinstance(decl, DeclExt):
                self._register_ext(decl)

        # Pass 2.5: register effect declarations as CPS laws
        for decl in program.decls:
            if isinstance(decl, DeclEff):
                self._register_eff(decl)

        # Pass 2.6: register typeclass declarations (method name ordering)
        for decl in program.decls:
            if isinstance(decl, DeclClass):
                self._compile_class(decl)

        # Pass 3: compile let and instance declarations together in source order.
        #
        # DeclLet groups are processed in Tarjan SCC topological order so that
        # mutually-recursive groups are compiled together and dependencies are
        # compiled before dependents.  DeclInst declarations are compiled in-line
        # (immediately when encountered in source order) so that instance method
        # bodies can reference previously compiled lets, and subsequent lets can
        # use the freshly emitted instance dicts at their call sites.
        let_decls = [d for d in program.decls if isinstance(d, DeclLet)]
        if let_decls:
            dep_graph = self._build_dep_graph(let_decls)
            sccs = self._tarjan_scc(dep_graph)
            decl_map = {f'{self.module}.{d.name}': d for d in let_decls}

            # Map each let fq-name → its SCC index in the topological order.
            fq_to_scc_idx: dict[str, int] = {}
            for idx, scc_names in enumerate(sccs):
                for fq in scc_names:
                    if fq in decl_map:
                        fq_to_scc_idx[fq] = idx

            compiled_scc_idxs: set[int] = set()

            for decl in program.decls:
                if isinstance(decl, DeclLet):
                    fq = f'{self.module}.{decl.name}'
                    scc_idx = fq_to_scc_idx.get(fq)
                    if scc_idx is not None and scc_idx not in compiled_scc_idxs:
                        compiled_scc_idxs.add(scc_idx)
                        scc_names = sccs[scc_idx]
                        scc_let_names = [n for n in scc_names if n in decl_map]
                        if len(scc_let_names) == 1:
                            self._compile_let(decl_map[scc_let_names[0]])
                        else:
                            scc_ds = [decl_map[n] for n in scc_let_names]
                            self._compile_mutual_scc(scc_let_names, scc_ds)
                elif isinstance(decl, DeclInst):
                    self._compile_inst(decl)

            # Compile any SCCs not yet triggered (e.g., out-of-order declarations)
            for scc_idx, scc_names in enumerate(sccs):
                if scc_idx not in compiled_scc_idxs:
                    scc_let_names = [n for n in scc_names if n in decl_map]
                    if scc_let_names:
                        compiled_scc_idxs.add(scc_idx)
                        if len(scc_let_names) == 1:
                            self._compile_let(decl_map[scc_let_names[0]])
                        else:
                            scc_ds = [decl_map[n] for n in scc_let_names]
                            self._compile_mutual_scc(scc_let_names, scc_ds)
        else:
            # No lets — just compile instances
            for decl in program.decls:
                if isinstance(decl, DeclInst):
                    self._compile_inst(decl)

        return self.compiled

    # -----------------------------------------------------------------------
    # Type declarations → constructor functions
    # -----------------------------------------------------------------------

    def _register_type(self, decl: DeclType) -> None:
        """Compile each constructor of a type declaration into a law."""
        for tag, con in enumerate(decl.constructors):
            fq_con = f'{self.module}.{con.name}'
            n_fields = len(con.arg_types)
            info = ConInfo(tag=tag, arity=n_fields, fq_name=fq_con,
                          type_name=decl.name)
            self.con_info[fq_con] = info

            if n_fields == 0:
                # Nullary constructor = bare nat tag
                val = N(tag)
            else:
                # Constructor function: law of arity n_fields
                # Body: (tag field1 field2 ... fieldN)
                # In law body context: tag must be body_nat(tag, n_fields)
                # fields are de Bruijn indices n_fields, n_fields-1, ..., 1
                # (left-to-right: param1 → index 1, paramN → index n_fields)
                body = self._build_constructor_body(tag, n_fields)
                name_nat = encode_name(con.name)
                val = L(n_fields, name_nat, body)

            self.compiled[fq_con] = val
            self.env.globals[fq_con] = val

    def _build_constructor_body(self, tag: int, n_fields: int) -> Any:
        """
        Build the law body for a constructor with given tag and field count.

        The constructor produces a tagged-row value (tag f1 f2 ... fN).
        In PLAN law body context:
          - N(k) where k <= arity is a de Bruijn ref (not a literal)
          - A(N(0), N(k)) = quote(k) = the literal nat k
          - A(A(N(0), f), x) = apply f to x

        So to build A(tag, f1, ..., fN) as the result value, we use:
          bapp(bapp(...bapp(quote(tag), N(1))..., N(N-1)), N(N))
        """
        # quote(tag) = A(N(0), N(tag)) — embeds the literal tag nat in a law body
        quoted_tag = bquote(N(tag))
        # Apply to each field using bapp: bapp(f, x) = A(A(N(0), f), x)
        result = quoted_tag
        for i in range(1, n_fields + 1):
            result = bapp(result, N(i))
        return result

    # -----------------------------------------------------------------------
    # External declarations → opaque nat/pin stubs
    # -----------------------------------------------------------------------

    # Core.PLAN primitives: each Core.PLAN.<name> external item maps to a
    # BPLAN named primitive — a Pin'd Law that delegates to the (P("B")) ABI
    # at runtime. Per `vendor/reaver/src/hs/Plan.hs` op 66 cases.
    #
    # Migration note (2026-04-30): the canonical 3-opcode ABI keeps `Pin`,
    # `Law`, and `Elim` as opcodes (0/1/2), but Reaver's runtime today
    # dispatches them only via the BPLAN op-66 path, mirroring how
    # `vendor/reaver/src/plan/boot.plan` builds them. We follow Reaver:
    # all five Core.PLAN primitives become BPLAN-named Pin'd Laws.
    _CORE_PLAN_BPLAN_PRIMS: dict[str, tuple[str, int]] = {
        'Core.PLAN.pin':     ('Pin',   1),
        'Core.PLAN.mk_law':  ('Law',   3),
        'Core.PLAN.inc':     ('Inc',   1),
        'Core.PLAN.reflect': ('Elim',  6),
        'Core.PLAN.force':   ('Force', 1),
    }

    # Core.PLAN named jets: dispatched by law name+arity in the harness.
    _CORE_PLAN_NAMED_JETS: dict[str, tuple] = {
        'Core.PLAN.unpin': (1, 'Unpin'),  # extract inner value from Pin
    }

    # Core.IO.Prim: I/O primitives mapped to planvm jet.primtab entries.
    # write_op = P(N(9)) = WriteOp; takes a size-4 closure (fd, buf, count, offset).
    #
    # NOTE: `P(N(9))` is an opcode pin for the legacy planvm path. Reaver
    # has no `op 9` dispatch (only `op 66` BPLAN and `op 82` RPLAN), so
    # any program that compiles + runs through Reaver and reaches this
    # value crashes with `no primop 9 ...`. Currently only referenced by
    # `Compiler.run_main` (the deferred Path A entry point), which isn't
    # exercised under Reaver — Phase G's `Compiler.main` re-shape will
    # replace this entirely with `Reaver.RPLAN.output`. Tracked in
    # ROADMAP.md §"Phase G".
    _CORE_IO_PRIMITIVES: dict[str, Any] = {
        'Core.IO.Prim.write_op': P(N(9)),
    }

    # Reaver.RPLAN named ops: each Reaver.RPLAN.<source_name> external
    # item maps to an RPLAN named primitive — a Pin'd Law that delegates
    # to the (P("R")) ABI at runtime. Per `vendor/reaver/src/hs/Plan.hs`
    # op 82 cases, surfaced by the `(rplan ...)` macro in
    # `vendor/reaver/src/plan/boot.plan`.
    #
    # Source-side names are lower-snake_case per gallowglass naming
    # convention; runtime names are the PascalCase RPLAN ops as
    # enumerated by Plan.hs:rplan. The arity column matches the
    # case-pattern shape there exactly; drift is caught by
    # `tests/sanity/test_rplan_deps.py`.
    #
    # Per Sol (2026-04-30) RPLAN is *tentative*. Bump this table in
    # lockstep with vendor.lock SHA changes; the canary test will fail
    # loudly if you forget.
    _REAVER_RPLAN_PRIMS: dict[str, tuple[str, int]] = {
        'Reaver.RPLAN.input':     ('Input',    1),
        'Reaver.RPLAN.output':    ('Output',   1),
        'Reaver.RPLAN.warn':      ('Warn',     1),
        'Reaver.RPLAN.read_file': ('ReadFile', 1),
        'Reaver.RPLAN.print':     ('Print',    1),
        'Reaver.RPLAN.stamp':     ('Stamp',    1),
        'Reaver.RPLAN.now':       ('Now',      1),
    }

    # The "B" opcode pin — gateway to BPLAN named-op dispatch (see
    # vendor/reaver/src/hs/Plan.hs op 66). Saturating ((<B>) ("Name" args))
    # triggers dispatch.
    _BPLAN_PIN: Any = _target.ReaverTarget.BPLAN

    # The "R" opcode pin — gateway to RPLAN named-op dispatch (see
    # vendor/reaver/src/hs/Plan.hs op 82). Same shape as BPLAN's
    # gateway but routes through the RPLAN dispatch table for stdio /
    # filesystem / clock primitives.
    _RPLAN_PIN: Any = _target.ReaverTarget.RPLAN

    @classmethod
    def _make_bplan_prim(cls, name: str, prim_arity: int,
                         gateway_pin: Any | None = None) -> Any:
        """Build the Pin'd Law for a BPLAN- or RPLAN-named primitive.

        Mirrors `vendor/reaver/src/plan/boot.plan`'s `bplan` / `rplan`
        macro expansion: produces

            (#pin (#law "Name" (Name a1 ... aN) ((#pin G) ("Name" a1 ... aN))))

        where G is "B" for BPLAN ops (default) or "R" for RPLAN ops.

        In our PLAN representation:
            P(L(arity, strNat(name),
                  bapp(gateway_pin, bapp(quoted_name, slot_1, ..., slot_arity))))

        where every literal nat in body context is quote-wrapped (per the
        always-quote-wrap discipline from PR #48). Pass
        `gateway_pin=cls._RPLAN_PIN` for RPLAN ops; the default is the
        BPLAN gateway preserved for the existing Core.PLAN call sites.
        """
        rplan = gateway_pin is not None and gateway_pin is cls._RPLAN_PIN
        if gateway_pin is not None and not rplan:
            raise ValueError("gateway_pin must be None (BPLAN) or _RPLAN_PIN")
        return _target.current().prim(name, prim_arity, rplan=rplan)

    # ------------------------------------------------------------------
    # BPLAN-named alternatives to direct <0>/<1>/<2> opcode dispatch.
    #
    # Codegen historically built saturated calls on Pin'd-nat opcodes —
    # `A(...A(A(A(A(A(A(P(N(2)), p), l), a), z), m), o)` for Elim — which
    # rely on the legacy backend's `_OP_ARITY` table treating
    # `<1>` as arity 3 (Law) and `<2>` as arity 6 (Elim). The Marduk
    # spec-faithful core treats every Pin'd-nat as arity 1 with inner-op
    # tag dispatch, so those legacy direct-dispatch forms don't evaluate
    # under Marduk.
    #
    # The helpers below produce equivalent values via BPLAN-named ops
    # ("Pin", "Law", "Elim"), which both backends already dispatch
    # identically through `op 66` / `<66>`. The runtime values are
    # bit-different from the legacy direct-dispatch shape but
    # operationally equivalent — the legacy backend's `_b_elim` calls
    # the same `match` primitive `<2>` direct dispatch would.
    # ------------------------------------------------------------------

    _ELIM_NAME_NAT = encode_name('Elim')
    _LAW_NAME_NAT  = encode_name('Law')
    _PIN_NAME_NAT  = encode_name('Pin')

    @classmethod
    def _elim_app(cls, p, l, a, z, m, o):
        """Build a Val ``(<BPLAN> ("Elim" p l a z m o))`` for top-level
        construction (not inside a law body)."""
        return _target.current().elim_top(p, l, a, z, m, o)

    @classmethod
    def _elim_body(cls, p, l, a, z, m, o):
        """Body-syntax expression that, when kal-evaluated, builds
        ``(<BPLAN> ("Elim" p l a z m o))`` from in-scope body
        expressions for each arg. Each arg is itself a body
        expression (slot ref, quoted constant, or nested apply)."""
        return _target.current().elim_body(p, l, a, z, m, o)

    @staticmethod
    def _make_core_text_primitives() -> dict:
        """
        Build pre-compiled PLAN laws for Core.Text.Prim operations.

        Text encoding: A(byte_length, content_nat) — a raw App of two Nats.
        This is NOT the GLS tagged-pair/tuple encoding A(A(0, a), b).

        mk_text len content → A(len, content)
          Law body (arity=2): bapp(N(1), N(2)) = A(A(N(0), N(1)), N(2))
          In kal: apply(e[1], e[0]) = A(len_val, content_val) ✓

        text_len t → byte_length
          Law body (arity=1): Case_ dispatch; App branch returns first component.

        text_nat t → content_nat
          Law body (arity=1): Case_ dispatch; App branch returns second component.
        """
        # Helpers for Case_ construction inside a 1-arity law body
        # const0_1: 1-arg law returning literal 0 (for pin/succ cases)
        const0_1 = P(L(1, 0, bquote(N(0))))   # A(N(0),N(0)) in arity-1 body = quote(0) = N(0)
        # const0_3: 3-arg law returning literal 0 (for law case)
        const0_3 = P(L(3, 0, bquote(N(0))))
        # app_fun: 2-arg law returning first arg (byte_length)
        app_fun = P(L(2, 0, N(1)))
        # app_arg: 2-arg law returning second arg (content_nat)
        app_arg = P(L(2, 0, N(2)))
        # zero_case: literal 0 inside arity-1 law body
        zero_lit = bquote(N(0))

        def make_text_field_law(field_selector) -> Any:
            """Build a 1-arg law that extracts a field from a Text App value."""
            body = Compiler._elim_body(
                const0_1, const0_3, field_selector,
                zero_lit, const0_1, N(1),
            )
            return P(L(1, encode_name('text_field'), body))

        # mk_text: arity-2, body = bapp(N(1), N(2)) = (0 1 2) in law body
        mk_text_body = bapp(N(1), N(2))
        mk_text_law = P(L(2, encode_name('mk_text'), mk_text_body))

        return {
            'Core.Text.Prim.mk_text':  mk_text_law,
            'Core.Text.Prim.text_len': make_text_field_law(app_fun),
            'Core.Text.Prim.text_nat': make_text_field_law(app_arg),
        }

    # Lazily initialized at first use to avoid issues at class definition time.
    _CORE_TEXT_PRIMITIVES: dict = {}     # target name -> primitives

    @classmethod
    def _get_core_text_primitives(cls) -> dict:
        t = _target.current().name
        if t not in cls._CORE_TEXT_PRIMITIVES:
            cls._CORE_TEXT_PRIMITIVES[t] = cls._make_core_text_primitives()
        return cls._CORE_TEXT_PRIMITIVES[t]

    def _register_ext(self, decl: DeclExt) -> None:
        """Register external module items as opaque values."""
        mod_path = '.'.join(decl.module_path)
        for item in decl.items:
            if item.is_type:
                continue
            fq = f'{mod_path}.{item.name}'
            # Core.PLAN.* operations are BPLAN named primitives —
            # Pin'd Laws that delegate to the (P("B")) ABI at runtime.
            if fq in self._CORE_PLAN_BPLAN_PRIMS:
                bplan_name, bplan_arity = self._CORE_PLAN_BPLAN_PRIMS[fq]
                stub = self._make_bplan_prim(bplan_name, bplan_arity)
            elif fq in self._CORE_PLAN_NAMED_JETS:
                arity, law_name = self._CORE_PLAN_NAMED_JETS[fq]
                # Named jet: BPLAN-named Pin'd Law of the given arity.
                stub = self._make_bplan_prim(law_name, arity)
            elif fq in self._REAVER_RPLAN_PRIMS:
                rplan_name, rplan_arity = self._REAVER_RPLAN_PRIMS[fq]
                # RPLAN named op: same shape as a BPLAN named primitive
                # but routed through the (P("R")) gateway.
                stub = self._make_bplan_prim(
                    rplan_name, rplan_arity, gateway_pin=self._RPLAN_PIN
                )
            elif fq.startswith('Reaver.BPLAN.'):
                # Reaver.BPLAN.<lower> exposes any BPLAN intrinsic in
                # `bplan_deps.PRELUDE_INTRINSICS` as a gallowglass-level
                # name. Source-side names are lower-snake_case;
                # PRELUDE_INTRINSICS keys are PascalCase. Map by case-
                # folding the source name and matching against the
                # PascalCase keys. Any miss falls through to the opaque
                # sentinel (which parses but won't actually run).
                source_short = fq.split('.')[-1]
                target_name = source_short[:1].upper() + source_short[1:]
                from bootstrap.bplan_deps import PRELUDE_INTRINSICS
                if target_name in PRELUDE_INTRINSICS:
                    stub = self._make_bplan_prim(
                        target_name, PRELUDE_INTRINSICS[target_name]
                    )
                else:
                    stub = P(N(encode_name(fq)))
            elif fq in self._CORE_IO_PRIMITIVES:
                stub = self._CORE_IO_PRIMITIVES[fq]
            elif fq in self._get_core_text_primitives():
                stub = self._get_core_text_primitives()[fq]
            else:
                # All other externals: opaque sentinel pin (placeholder).
                stub = P(N(encode_name(fq)))
            self.compiled[fq] = stub
            self.env.globals[fq] = stub

    # -----------------------------------------------------------------------
    # Effect declarations → CPS dispatch laws
    # -----------------------------------------------------------------------

    def _register_eff(self, decl: DeclEff) -> None:
        """
        Compile each effect operation as a 3-arg CPS law.

        Each op compiles to: L(3, name, dispatch(tag, op_arg, k))
        where the law body is:
          N(1)=op_arg, N(2)=dispatch, N(3)=k
          body = bapp(bapp(bapp(N(2), tag_val), N(1)), N(3))
               = dispatch(tag, op_arg, k)

        Calling `E.op arg` produces A(op_law, arg) — a 2-arg partial
        application that is the CPS computation value for that operation.
        """
        fq_eff = f'{self.module}.{decl.name}'
        dummy_env = Env(globals=self.env.globals, arity=3)
        for op in decl.ops:
            tag = self._next_op_tag
            self._next_op_tag += 1
            fq_op = f'{fq_eff}.{op.name}'
            # Tag literal inside a 3-arg law body: quote if tag <= 3
            tag_val = self._compile_nat_literal(tag, dummy_env)
            # Body: dispatch(tag, op_arg, k)
            # N(2)=dispatch, tag_val, N(1)=op_arg, N(3)=k
            body = bapp(bapp(bapp(N(2), tag_val), N(1)), N(3))
            name_nat = encode_name(op.name)
            val = L(3, name_nat, body)
            self.compiled[fq_op] = val
            self.env.globals[fq_op] = val
            # Also register under short name for same-module lookup
            self.env.globals[op.name] = val
            # Record tag for dispatch_fn construction
            self.effect_op_tags[fq_op] = tag
            self.effect_op_tags[op.name] = tag

    # -----------------------------------------------------------------------
    # Typeclass declarations
    # -----------------------------------------------------------------------

    def _compile_class(self, decl: DeclClass) -> None:
        """Register typeclass method names, superclass constraints, and default bodies."""
        fq_cls = f'{self.module}.{decl.name}'
        methods = [m.name for m in decl.members if isinstance(m, ClassMember)]
        for m in decl.members:
            if (isinstance(m, ClassMember) and m.ty is not None
                    and self._extract_constraints(m.ty)):
                # Nothing passes such a constraint's dictionary: a call
                # gives only the class's, and an instance body or default
                # took the use by name (the instance's own method).
                raise CodegenError(
                    f'codegen: class method {decl.name}.{m.name}: a '
                    f'constraint in a method\'s own type is not supported; '
                    f'constrain the class, or use a constrained function',
                    getattr(m, 'loc', None) or getattr(decl, 'loc', None))
        self._class_methods[fq_cls] = methods
        if decl.constraints:
            self._class_constraints[fq_cls] = decl.constraints
        defaults = {}
        for m in decl.members:
            if isinstance(m, ClassMember) and m.default is not None:
                defaults[m.name] = m.default
        if defaults:
            self._class_defaults[fq_cls] = defaults
            if self.evidence is not None:
                for body in defaults.values():
                    for e in _expr_vars(body):
                        ob = self.evidence.obligations.get(id(e))
                        if ob is not None:
                            self._default_obligations[id(e)] = ob
                for name in defaults:
                    fq_m = f'{self.module}.{name}'
                    cv = self.evidence.default_vars.get(fq_m)
                    if cv is not None:
                        self._default_obligations[('classvar', fq_m)] = cv
                    if fq_m in self.evidence.default_errors:
                        self._default_obligations[('error', fq_m)] = \
                            self.evidence.default_errors[fq_m]

    def _expand_superclass_constraints(self, constraints: list) -> list:
        """Expand constraints to include superclass methods (flat expansion).

        If constrained by Ord (superclass Eq), expands to [Eq, Ord] so that
        dict params include Eq methods before Ord methods.
        Returns the expanded list of (class_short, type_args) tuples.
        """
        expanded = []
        seen = set()
        for class_short, type_args in constraints:
            class_fq = self._resolve_class_fq(class_short)
            self._expand_one_constraint(class_fq, class_short, type_args, expanded, seen)
        return expanded

    def _expand_one_constraint(self, class_fq: str, class_short: str,
                                type_args: list, expanded: list, seen: set) -> None:
        """Recursively expand one constraint, adding superclasses first."""
        # One dictionary per class *and* type: `Size a, Size b` are two.
        key = (class_fq, tuple(self._typearg_key(t) for t in type_args))
        if key in seen:
            return
        # First, expand superclasses
        if class_fq in self._class_constraints:
            for super_short, super_type_args in self._class_constraints[class_fq]:
                super_fq = self._resolve_class_fq(super_short)
                self._expand_one_constraint(super_fq, super_short, type_args, expanded, seen)
        seen.add(key)
        expanded.append((class_short, type_args))

    def _resolve_class_fq(self, class_short: str) -> str:
        """Resolve a short class name to its defining-module FQ form.

        Tries the current module first (single-module programs), then searches
        all known classes for a match by short name (cross-module case).
        Returns '{self.module}.{class_short}' as a final fallback so that
        single-module programs that haven't pre-threaded class metadata still work.
        """
        local_fq = f'{self.module}.{class_short}'
        if local_fq in self._class_methods:
            return local_fq
        for fq in self._class_methods:
            if fq.split('.')[-1] == class_short:
                return fq
        return local_fq

    # -----------------------------------------------------------------------
    # Dictionary evidence (#133)
    # -----------------------------------------------------------------------
    #
    # The typechecker records, per use of a constrained global or a class
    # method, the types it is used at (`bootstrap.typecheck.Evidence`).
    # `_resolve_dict` turns (class, type) into a dictionary:
    #
    #   ('param', class, var, names)  a dictionary parameter in scope: the
    #                           enclosing let's for (class, var), or the
    #                           enclosing instance's context of that class
    #   ('inst', class, keys, subs)   an instance's method globals, applied
    #                           to the dictionaries `subs` its context takes
    #
    # and `_dict_values` compiles one to its PLAN values, one per method.

    def _ensure_evidence(self, program: Program) -> None:
        """Type-check a program with constrained lets that was handed over
        without evidence, as a single module (no upstream types).  Callers
        that build several modules pass each one's evidence instead
        (`bootstrap.build`)."""
        if (self.evidence is not None or self.explicit_dicts
                or self.no_evidence_reason):
            return
        # Evidence matters only to a program that uses a class: one that
        # declares a class, instance or constrained let, or imports a class.
        if not (self._class_methods or any(
                isinstance(d, (DeclClass, DeclInst)) or
                (isinstance(d, DeclLet) and d.type_ann is not None
                 and self._extract_constraints(d.type_ann))
                for d in program.decls)):
            return
        from bootstrap.typecheck import typecheck_with_evidence, TypecheckError
        try:
            _env, expr_types, self.evidence = typecheck_with_evidence(
                program, None, self.module)
            if self.expr_types is None:
                self.expr_types = expr_types
        except TypecheckError as e:
            self.no_evidence_reason = str(e)

    def _no_evidence_suffix(self) -> str:
        default = getattr(self, '_compiling_default', None)
        err = None
        if default and self.evidence is not None:
            err = self.evidence.default_errors.get(default)
        if default and err is None:
            err = self._default_obligations.get(('error', default))
        if err is not None:
            return (f', which it could not give for the default of {default}: '
                    f'{err}')
        if default and default.rsplit('.', 1)[0] != self.module:
            mod = default.rsplit('.', 1)[0]
            return (f', which {mod} passed on none for this default: {mod} '
                    f'did not type-check, or was compiled without the type '
                    f'checker')
        if self.no_evidence_reason:
            return f', which it could not give: {self.no_evidence_reason}'
        return (': compile through bootstrap.build, or pass '
                'typecheck_with_evidence() results as evidence=')

    def _constraint_var(self, class_short: str, type_args: list, decl) -> str:
        """The type variable a constraint `C v` constrains."""
        if len(type_args) == 1 and isinstance(type_args[0], TyVar):
            return str(type_args[0].name)
        raise CodegenError(
            f'codegen: constraint {class_short} must name one type variable',
            getattr(decl, 'loc', None))

    @staticmethod
    def _dict_param_name(class_fq: str, var: str, method: str) -> str:
        """A dictionary parameter's binding name; never a source name."""
        return f'{class_fq}#{var}#{method}'

    def _class_fq_of(self, name: str) -> str:
        return name if name in self._class_methods else self._resolve_class_fq(name)

    def _resolve_dict(self, class_name: str, ty: Any, loc) -> tuple:
        """The dictionary for class `class_name` at type `ty` (see above)."""
        from bootstrap.typecheck import TMeta, TApp
        class_fq = self._class_fq_of(class_name)
        class_short = class_fq.split('.')[-1]
        while isinstance(ty, TMeta) and ty.ref is not None:
            ty = ty.ref
        if isinstance(ty, TMeta) and ty.id >= 0:
            self._refuse_free_default_var(class_fq, ty, loc)
        ty = self._at_instance_type(ty, loc)
        if isinstance(ty, TMeta):
            frame = self._dict_frame
            if frame is not None and frame[0] == 'let':
                own = self.evidence.let_vars.get(frame[1], {})
                var = next((v for v, m in own.items()
                            if isinstance(m, TMeta) and m.id == ty.id), None)
                for cfq, fvar, _methods, names in frame[2]:
                    if cfq == class_fq and fvar == var:
                        return ('param', class_fq, fvar, names)
            elif frame is not None and frame[0] == 'inst':
                own = (self.evidence.inst_vars.get(frame[1])
                       if self.evidence else None) \
                    or self._own_head_metas.get(frame[1])
                if own:
                    # An applied head: the meta is one of its variables.
                    var = next((v for v, m in own.items()
                                if isinstance(m, TMeta) and m.id == ty.id), None)
                    for cfq, fvar, _methods, names in frame[2]:
                        if cfq == class_fq and fvar == var:
                            return ('param', class_fq, fvar, names)
                    if var is not None:
                        raise CodegenError(
                            f'codegen: this use needs {class_short} {var}, '
                            f'which the instance context does not give: add '
                            f'{class_short} {var} to it', loc)
                else:
                    for cfq, fvar, _methods, names in frame[2]:
                        if cfq == class_fq:
                            return ('param', class_fq, fvar, names)
            raise CodegenError(
                f'codegen: cannot tell which {class_short} instance to use: '
                f'the type here is not fixed by the program.  Annotate it, or '
                f'constrain the enclosing function with {class_short}', loc)
        type_key = self._type_to_instance_key(ty)
        if type_key is None:
            raise CodegenError(
                f'codegen: no {class_short} instance for type {_mono_str(ty)}', loc)
        inst_base, keys = self._instance_keys(class_fq, type_key, loc,
                                              self._type_fq(ty))
        subs = []
        info = self._inst_contexts.get(inst_base, (class_fq, []))
        contexts = info[1]
        head_vars = info[3] if len(info) > 3 else None
        if contexts and head_vars:
            # An applied head: each context variable is the type argument
            # in its position (`Eq (Result a b)` at `Result Nat Bool`
            # takes Eq Nat for a and Eq Bool for b).
            args = []
            head = ty
            while isinstance(head, TMeta) and head.ref is not None:
                head = head.ref
            while isinstance(head, TApp):
                args.insert(0, head.arg)
                head = head.fun
                while isinstance(head, TMeta) and head.ref is not None:
                    head = head.ref
            if len(args) != len(head_vars):
                raise CodegenError(
                    f'codegen: instance {class_short} {type_key} is for a type '
                    f'with {len(head_vars)} argument(s), but this use is at '
                    f'{_mono_str(ty)}', loc)
            for cfq, var in contexts:
                subs.append(self._resolve_dict(
                    cfq, args[head_vars.index(var)], loc))
        elif contexts:
            args = []
            head = ty
            while isinstance(head, TMeta) and head.ref is not None:
                head = head.ref
            while isinstance(head, TApp):
                args.insert(0, head.arg)
                head = head.fun
                while isinstance(head, TMeta) and head.ref is not None:
                    head = head.ref
            if not args:
                raise CodegenError(
                    f'codegen: instance {class_short} {type_key} takes a '
                    f'context but {_mono_str(ty)} has no type argument', loc)
            # A bare head (`instance Eq a => Eq Two`) gives every field the
            # one dictionary of its context, so the type arguments must be
            # one type.  An argument the program
            # leaves unsolved can be that type; the first solved one
            # chooses the dictionary.
            solved = [a for a in args if not isinstance(a, TMeta)]
            if solved:
                args = solved
            if any(a != args[0] for a in args[1:]):
                raise CodegenError(
                    f'codegen: instance {class_short} {type_key} assumes its '
                    f'type arguments are one type, but this use is at '
                    f'{_mono_str(ty)} (#133)', loc)
            for cfq, _var in contexts:
                subs.append(self._resolve_dict(cfq, args[0], loc))
        return ('inst', class_fq, keys, subs)

    @staticmethod
    def _type_fq(ty: Any) -> str | None:
        """The fully qualified name of a monotype's head constructor."""
        from bootstrap.typecheck import TCon, TApp, TMeta, TComp
        while True:
            while isinstance(ty, TMeta) and ty.ref is not None:
                ty = ty.ref
            if isinstance(ty, TApp):
                ty = ty.fun
            elif isinstance(ty, TComp):
                ty = ty.ty
            else:
                break
        return ty.name if isinstance(ty, TCon) else None

    def _instance_keys(self, class_fq: str, type_key: str, loc,
                       type_fq: str | None = None) -> tuple:
        """('M.inst_C_T', [the global for each method of C, in order]).

        Instance names carry the type's short name, so with `type_fq`
        (`Lib.Tee`) an instance in the type's own module is preferred, and
        one in a module that declares a different `Tee` is not taken."""
        class_short = class_fq.split('.')[-1]
        methods = self._class_methods.get(class_fq, [class_short])
        type_mod = type_fq.rsplit('.', 1)[0] if type_fq and '.' in type_fq else None
        declared = {(c.fq_name.rsplit('.', 1)[0], c.type_name)
                    for c in self.con_info.values() if c.type_name}

        def fits(key: str) -> bool:
            mod = key[:key.index('.inst_')]
            info = self._inst_contexts.get(f'{mod}.inst_{class_short}_{type_key}')
            if info is not None and info[0] != class_fq:
                return False    # an instance of another class of this name
            if info is not None and info[2] and type_fq and info[2] != type_fq:
                return False    # an instance for another type of this name
            if (type_mod is not None and mod != type_mod
                    and (info is None or not info[2])):
                # An instance outside the type's own module whose head type
                # is unknown (its module did not type-check): it may be for
                # another type of this name, so it is not taken.
                return False
            return (type_mod is None or mod == type_mod
                    or (mod, type_key) not in declared)

        keys = []
        bases = set()
        for method_short in methods:
            method_suffix = f'.inst_{class_short}_{type_key}_{method_short}'
            dict_suffix = f'.inst_{class_short}_{type_key}'
            preferred = [m for m in (type_mod, self.module) if m]
            found = None
            for mod in preferred:
                for key in (f'{mod}{method_suffix}', f'{mod}{dict_suffix}'):
                    if key in self.env.globals and fits(key):
                        found = key
                        break
                if found:
                    break
            inst_method_key = f'{self.module}{method_suffix}'
            if found is None:
                found = next((k for k in self.env.globals
                              if k.endswith(method_suffix) and fits(k)), None)
                if found is None:
                    found = next(
                        (k for k in self.env.globals if k.endswith(dict_suffix)
                         and fits(k)
                         and not k.split('.')[-1].startswith(
                             'inst_' + class_short + '_' + type_key + '_')),
                        None)
            if found is None:
                raise CodegenError(
                    f'codegen: no instance {class_short} {type_key} '
                    f'(looked for {inst_method_key!r} or cross-module equivalent)',
                    loc)
            keys.append(found)
            mod = found.rsplit('.', 1)[0]
            bases.add(f'{mod}.inst_{class_short}_{type_key}')
        return (next(iter(bases)) if len(bases) == 1 else '', keys)

    def _dict_values(self, ev: tuple, env: Env, only: int | None = None,
                     loc=None) -> list:
        """PLAN values of dictionary `ev`, one per method (or method `only`)."""
        if ev[0] == 'param':
            names = ev[3] if only is None else [ev[3][only]]
            out = []
            for name in names:
                if name not in env.locals:
                    raise CodegenError(
                        f'codegen: dictionary parameter {name!r} not in scope',
                        loc)
                out.append(N(env.locals[name]))
            return out
        _kind, _class_fq, keys, subs = ev
        sub_vals = [v for sub in subs for v in self._dict_values(sub, env, loc=loc)]
        out = []
        for key in (keys if only is None else [keys[only]]):
            val = self._compile_global_ref(key, env)
            for sv in sub_vals:
                val = A(val, sv) if env.arity == 0 else bapp(val, sv)
            out.append(val)
        return out

    def _call_dicts(self, fq: str, expr: Any, loc) -> list:
        """The dictionaries a use of constrained global `fq` passes."""
        ob = self.evidence.obligations.get(id(expr)) if self.evidence else None
        if ob is None and self._compiling_default:
            ob = self._default_obligations.get(id(expr))
        if ob is None or ob[0] != 'call':
            raise CodegenError(
                f'codegen: call to constrained {fq!r} needs dictionary '
                f'evidence from the typechecker' + self._no_evidence_suffix(),
                loc)
        sub = ob[1]
        out = []
        for class_fq, var in self._constrained_vars[fq]:
            if var not in sub:
                raise CodegenError(
                    f'codegen: {fq!r}: no type for its variable {var!r}', loc)
            out.append(self._resolve_dict(class_fq, sub[var], loc))
        return out

    def _method_dict(self, expr: Any) -> tuple | None:
        """(dictionary, method index) for a class-method use whose
        dictionary comes from evidence, else None: the use compiles by
        name.  By name: without evidence outside a class default (in a
        default, a use with no evidence is refused, `_refuse_default_guess`,
        except when explicit Glass IR is recompiled), and inside an instance
        body for a method of the instance's own class (self and sibling
        references) or of its context.  In a default, another class's
        method at the class variable takes that class's instance at the
        instance's type, and a dictionary at any other type variable is
        refused (`_refuse_free_default_var`)."""
        ob = (self.evidence.obligations.get(id(expr))
              if self.evidence is not None else None)
        if ob is None and self._compiling_default:
            ob = self._default_obligations.get(id(expr))
        if ob is None:
            self._refuse_default_guess(expr)
            return None
        if ob[0] != 'method':
            return None
        class_name, ty = ob[1]
        class_fq = self._class_fq_of(class_name)
        frame = self._dict_frame
        if frame is not None and frame[0] == 'inst':
            # By name, as before, for a method of the instance's own class
            # or of its context at a type the program leaves open (the
            # element type: the context dictionary) or at the instance's own
            # type (self and sibling references).  At any other fixed type
            # the use is an ordinary instance choice.
            from bootstrap.typecheck import TMeta
            open_type = isinstance(ty, TMeta) and ty.ref is None
            own_key = frame[1].rsplit('_', 1)[-1]
            # An applied head (`Eq (Result a b)`) says which of its
            # variables an open type is, so a use at one takes evidence, and
            # one at a variable the context does not constrain is an error.
            # A context over several variables binds no dictionary by
            # method name at all (`_compile_inst`).  Otherwise (a bare head,
            # or an open type that is no head variable: a class default's
            # class variable, for the class's own method) the by-name
            # binding stands.
            # In a class default, the class variable is the instance's own
            # type: a use there of another class's method (a superclass's,
            # say) takes that class's instance at this type, not the
            # context's dictionary for the element type.
            if open_type and self._compiling_default:
                self._refuse_free_default_var(class_fq, ty,
                                              getattr(expr, 'loc', None))
            if (open_type and class_fq != frame[3]
                    and self._default_class_var(ty)):
                methods = self._class_methods.get(class_fq, [])
                short = str(expr.name).split('.')[-1]
                if short in methods:
                    return (self._resolve_dict(class_fq, ty,
                                               getattr(expr, 'loc', None)),
                            methods.index(short))
            head_metas = (self.evidence.inst_vars.get(frame[1])
                          if self.evidence is not None else None) or {}
            at_head_var = open_type and any(
                isinstance(m, TMeta) and m.id == ty.id for m in head_metas.values())
            by_name = (len({e[1] for e in frame[2]}) <= 1
                       and not at_head_var)
            if class_fq == frame[3] and not open_type and \
                    self._type_to_instance_key(ty) == own_key and frame[2]:
                # The instance's own method at its own type, inside a
                # constrained instance: it would need the instance applied
                # to its own context, which the by-name binding (the
                # context's method) cannot express.
                raise CodegenError(
                    f'codegen: a constrained instance cannot yet call its own '
                    f'method {str(expr.name)!r} at its own type; use a helper '
                    f'function that takes the element method as an argument '
                    f'(as Core.List does with list_eq_go)',
                    getattr(expr, 'loc', None))
            if class_fq == frame[3] and (
                    (open_type and by_name)
                    or (not open_type
                        and self._type_to_instance_key(ty) == own_key)):
                return None
            if open_type and by_name and any(c == class_fq for c, *_r in frame[2]):
                return None
        methods = self._class_methods.get(class_fq, [])
        short = str(expr.name).split('.')[-1]
        if short not in methods:
            return None
        loc = getattr(expr, 'loc', None)
        return self._resolve_dict(class_fq, ty, loc), methods.index(short)

    def _implicit_names(self, expr: Any) -> list:
        """Dictionary parameters an expression reads without naming them,
        for lambda lifting's capture analysis: through its evidence (an
        ExprVar), or a `[C#v]` / `[C#]` argument of explicit Glass IR
        (`_dict_arg_values`), nested ones included."""
        if isinstance(expr, ExprDictArg):
            e, out = expr.expr, []
            while isinstance(e, ExprApp):
                out += self._implicit_names(e.arg)
                e = e.fun
            if isinstance(e, ExprVar) and '#' in str(e.name):
                class_fq, _, var = str(e.name).partition('#')
                cmod = class_fq.rsplit('.', 1)[0]
                out += [self._dict_param_name(class_fq, var, m) if var
                        else f'{cmod}.{m}'
                        for m in self._class_methods.get(class_fq, [])]
            return out
        return self._evidence_locals(expr)

    def _reads_by_evidence(self, expr: Any) -> bool:
        """A class-method use compiled through evidence does not read the
        local its name is bound to (inside an instance, the context
        dictionary), so capture analysis must not count that name."""
        if not self._has_evidence():
            return False
        try:
            return self._method_dict(expr) is not None
        except CodegenError:
            return False

    def _evidence_locals(self, expr: Any) -> list:
        """Dictionary parameters a use reads through its evidence."""
        if self._default_self_ref(expr) is not None:
            return list(self._default_self[1])
        if not self._has_evidence() or not isinstance(expr, ExprVar):
            return []
        try:
            fq = str(expr.name)
            if fq in self._constrained_vars:
                evs = self._call_dicts(fq, expr, None)
            else:
                md = self._method_dict(expr)
                if md is not None and md[0][0] == 'param':
                    return [md[0][3][md[1]]]     # the one method it reads
                evs = [md[0]] if md is not None else []
        except CodegenError:
            return []     # compiling the use reports it
        names = []
        def walk(ev):
            if ev[0] == 'param':
                names.extend(ev[3])
            else:
                for sub in ev[3]:
                    walk(sub)
        for ev in evs:
            walk(ev)
        return names

    def _compile_inst(self, decl: DeclInst) -> None:
        """Compile instance methods and emit named dict values.

        Naming convention:
          Module.inst_ClassName_TypeKey_method  — individual method law
          Module.inst_ClassName_TypeKey          — dict (= method law for single-method class)

        For constrained instances (e.g., Eq a => Eq (List a)), each method gets
        extra leading parameters for the constraint dicts, just like constrained lets.
        """
        class_fq = self._resolve_class_fq(decl.class_name)
        type_key = self._typearg_key(decl.type_args[0]) if decl.type_args else 'Unknown'

        methods = self._class_methods.get(class_fq, [])
        compiled_methods: dict[str, Any] = {}

        # Compute constraint dict param FQs (empty for unconstrained instances).
        dict_param_fqs: list[str] = []
        frame = []
        from bootstrap.typecheck import instance_head_vars
        head_vars = instance_head_vars(decl)
        if (head_vars is None and decl.type_args
                and isinstance(decl.type_args[0], TyApp)):
            # `Size (Two Nat Flag)`, `Size (Two a a)`: the instance would be
            # keyed by `Two` alone and taken at every `Two`, so refuse it.
            raise CodegenError(
                f'codegen: instance {decl.class_name} {type_key}: an applied '
                f'head must name distinct type variables (`{type_key} a b`); '
                f'instances at particular type arguments are not supported',
                getattr(decl, 'loc', None))
        if decl.constraints:
            expanded = self._expand_superclass_constraints(decl.constraints)
            ctx_vars = {self._constraint_var(c, a, decl) for c, a in expanded}
            # A context over one type variable binds its dictionaries by
            # method name, as it always has.  One over several needs an
            # applied head (`Eq a, Eq b => Eq (Result a b)`), which says
            # which type argument each variable is; its dictionaries are
            # bound per (class, variable) and every use in the body takes
            # its dictionary from the evidence.
            multi = len(ctx_vars) > 1
            if head_vars is not None and not ctx_vars <= set(head_vars):
                missing = sorted(ctx_vars - set(head_vars))[0]
                raise CodegenError(
                    f'codegen: instance {decl.class_name} {type_key}: the '
                    f'context constrains {missing!r}, which its head does not '
                    f'name', getattr(decl, 'loc', None))
            if multi and head_vars is None:
                raise CodegenError(
                    f'codegen: instance {decl.class_name} {type_key}: a context '
                    f'over more than one type variable needs a head that names '
                    f'them, as in {decl.class_name} ({type_key} '
                    f'{" ".join(sorted(ctx_vars))})', getattr(decl, 'loc', None))
            elab_entry = []
            for class_short, _type_args in expanded:
                cfq = self._resolve_class_fq(class_short)
                constraint_methods = self._class_methods.get(cfq, [class_short])
                cmod = cfq.rsplit('.', 1)[0]
                var = self._constraint_var(class_short, _type_args, decl)
                names = ([self._dict_param_name(cfq, var, m)
                          for m in constraint_methods] if multi
                         else [f'{cmod}.{m}' for m in constraint_methods])
                elab_entry.append((cfq, _type_args, names))
                frame.append((cfq, var, constraint_methods, names))
                dict_param_fqs.extend(names)
            if self.elab is not None:
                self.elab.insts[id(decl)] = elab_entry
        base = f'{self.module}.inst_{decl.class_name}_{type_key}'
        head_fq = self.evidence.inst_heads.get(base) if self.evidence else None
        self._inst_contexts[base] = (
            class_fq, [(cfq, var) for cfq, var, _m, _n in frame], head_fq,
            head_vars)
        saved_frame = self._dict_frame
        self._dict_frame = ('inst', f'{self.module}.inst_{decl.class_name}_{type_key}',
                            frame, class_fq)
        try:
            self._compile_inst_members(decl, class_fq, type_key, methods,
                                       compiled_methods, dict_param_fqs)
        finally:
            self._dict_frame = saved_frame

    def _compile_inst_members(self, decl, class_fq, type_key, methods,
                              compiled_methods, dict_param_fqs) -> None:
        """The instance's methods and dictionary values (`_compile_inst`)."""

        # Determine the class module prefix for binding method FQ names.
        class_module = class_fq.rsplit('.', 1)[0]

        # Pass 1: compile explicitly provided instance methods.
        # Each method body can reference class method names (e.g., `eq`) which
        # need to resolve to either:
        #   - A dict param (constrained instances: `eq` is in dict_param_fqs)
        #   - Self-reference via N(0) (the current method calls itself recursively)
        #   - A sibling instance method (already compiled in a prior iteration)
        for member in decl.members:
            if not isinstance(member, InstanceMember):
                continue
            # Bind already-compiled sibling methods under class method FQ names
            # so cross-method references resolve.
            for sib_name, sib_val in compiled_methods.items():
                self.env.globals[f'{class_module}.{sib_name}'] = sib_val
            # For unconstrained instances, self_ref_fq enables law self-reference
            # (N(0)) for recursive methods. For constrained instances, recursion
            # goes through the dict param, so self-ref is not needed.
            method_class_fq = f'{class_module}.{member.name}' if not dict_param_fqs else ''
            val = self._compile_inst_method_body(
                member.body, member.name, dict_param_fqs,
                self_ref_fq=method_class_fq)
            method_fq = f'{self.module}.inst_{decl.class_name}_{type_key}_{member.name}'
            self.compiled[method_fq] = val
            self.env.globals[method_fq] = val
            compiled_methods[member.name] = val

        # Pass 2: fill in missing methods from class defaults.
        # Default bodies may reference other methods of the same class
        # (e.g., neq defaults to `not (eq ...)`), so they are compiled in an
        # environment where already-provided instance methods are in globals
        # under their class method FQ names.
        defaults = self._class_defaults.get(class_fq, {})
        for method_name in methods:
            if method_name in compiled_methods:
                continue
            if method_name not in defaults:
                continue
            # Bind all compiled instance methods under their class method FQ names.
            for sib_name, sib_val in compiled_methods.items():
                self.env.globals[f'{class_module}.{sib_name}'] = sib_val
            method_class_fq = f'{class_module}.{method_name}'
            # A class default is one AST compiled once per instance, so what
            # its names compile to is not a property of the AST: not recorded.
            saved_elab, self.elab = self.elab, None
            self._compiling_default = method_class_fq
            if dict_param_fqs:
                self._default_self = (
                    {f'{class_module}.{m}':
                     f'{self.module}.inst_{decl.class_name}_{type_key}_{m}'
                     for m in compiled_methods}, list(dict_param_fqs))
            try:
                val = self._compile_inst_method_body(
                    defaults[method_name], method_name, dict_param_fqs,
                    self_ref_fq=method_class_fq)
            finally:
                self.elab = saved_elab
                self._compiling_default = None
                self._default_self = None
            method_fq = f'{self.module}.inst_{decl.class_name}_{type_key}_{method_name}'
            self.compiled[method_fq] = val
            self.env.globals[method_fq] = val
            compiled_methods[method_name] = val

        # For single-method classes: the dict IS the one method.
        # For multi-method classes: each method has its own named law; the
        # dict FQ is not emitted as a bundle (methods are passed flat).
        ordered_vals = [compiled_methods[m] for m in methods if m in compiled_methods]
        if len(ordered_vals) == 1:
            dict_fq = f'{self.module}.inst_{decl.class_name}_{type_key}'
            self.compiled[dict_fq] = ordered_vals[0]
            self.env.globals[dict_fq] = ordered_vals[0]

        # Register constrained instances so call-site dict insertion knows to
        # propagate inner constraint dicts.
        if decl.constraints:
            expanded = self._expand_superclass_constraints(decl.constraints)
            constraint_info = []
            for class_short, _type_args in expanded:
                cfq = self._resolve_class_fq(class_short)
                constraint_methods = self._class_methods.get(cfq, [class_short])
                cmod = cfq.rsplit('.', 1)[0]
                method_fqs = [f'{cmod}.{m}' for m in constraint_methods]
                constraint_info.append((cfq, method_fqs))
            # Store per method so call-site can find them
            for method_name in methods:
                method_fq = f'{self.module}.inst_{decl.class_name}_{type_key}_{method_name}'
                self._constrained_lets[method_fq] = constraint_info
            dict_fq = f'{self.module}.inst_{decl.class_name}_{type_key}'
            if dict_fq in self.env.globals:
                self._constrained_lets[dict_fq] = constraint_info

    def _compile_inst_method_body(self, body_expr: Any, name_hint: str,
                                   dict_param_fqs: list[str],
                                   self_ref_fq: str = '') -> Any:
        """Compile an instance method body, adding constraint dict params if needed.

        For unconstrained instances, compiles the body directly via _compile_expr
        (with self-ref support for recursive methods).
        For constrained instances, wraps the body in a law with extra leading params
        for the constraint method dicts.

        self_ref_fq: the class method FQ name (e.g., 'Test.eq') to enable self-ref
        via N(0) in the law body.
        """
        if not dict_param_fqs:
            # Unconstrained instance: compile body directly (old path).
            # _compile_expr handles lambdas, var refs, etc. naturally.
            env = Env(globals=self.env.globals, arity=0,
                      self_ref_name=self_ref_fq)
            return self._compile_expr(body_expr, env, name_hint=name_hint)

        # Constrained instance: flatten lambda params and prepend dict params.
        if isinstance(body_expr, ExprLam):
            user_params = self._flatten_params(body_expr)
            inner_body = self._lambda_body(body_expr)
        else:
            user_params = []
            inner_body = body_expr

        body_env = Env(globals=self.env.globals, arity=0,
                       self_ref_name=self_ref_fq)
        for method_fq in dict_param_fqs:
            body_env = body_env.bind_param(method_fq)
        for pat in user_params:
            param_name = self._pat_var_name(pat)
            body_env = body_env.bind_param(param_name)

        self._seal_self(body_env)
        body_val = self._compile_expr(inner_body, body_env, name_hint)
        total_arity = len(dict_param_fqs) + len(user_params)
        name_nat = encode_name(name_hint)
        return L(total_arity, name_nat, body_val)

    def _typearg_key(self, type_arg: Any) -> str:
        """Convert a type argument AST node to a stable string key for instance names.

        For concrete types: Nat → "Nat", Bool → "Bool".
        For applied types: List a → "List" (outer constructor only; the variable
        is universally quantified so doesn't appear in the key).
        """
        if isinstance(type_arg, str):
            return type_arg
        if hasattr(type_arg, 'fun'):    # TyApp — use only the outer constructor
            return self._typearg_key(type_arg.fun)
        if hasattr(type_arg, 'name'):   # TyCon, TyVar
            return str(type_arg.name)
        return str(type_arg)

    def _extract_param_types(self, ty: Any) -> list[str | None] | None:
        """Extract ordered parameter type keys from a function type annotation.

        Returns a list like ["Nat", "Nat", None] for `Nat → Nat → a → ...`.
        Returns None if the annotation is not a function type or has no params.
        Only resolves concrete type constructors; type variables become None.
        """
        from bootstrap.ast import TyForall, TyArr as AstTyArr, TyCon as AstTyCon
        # Peel forall/constrained wrappers
        while ty is not None:
            if isinstance(ty, TyConstrained):
                ty = ty.ty
            elif isinstance(ty, TyForall):
                ty = ty.body
            else:
                break
        if ty is None:
            return None
        result = []
        while isinstance(ty, AstTyArr):
            dom = ty.from_
            if isinstance(dom, AstTyCon):
                result.append(dom.name)
            else:
                result.append(None)
            ty = ty.to_
        return result if result else None

    def _extract_constraints(self, ty: Any) -> list:
        """Extract constraint list from a (possibly nested) type annotation.

        Unwraps TyForall, TyConstrained wrappers.
        Returns list of (class_name_short, type_args_list) tuples.
        """
        from bootstrap.ast import TyForall
        constraints = []
        # Peel TyForall and TyConstrained layers
        while ty is not None:
            if isinstance(ty, TyConstrained):
                constraints.extend(ty.constraints)
                ty = ty.ty
            elif isinstance(ty, TyForall):
                ty = ty.body
            else:
                break
        return constraints

    # -----------------------------------------------------------------------
    # Let declarations
    # -----------------------------------------------------------------------

    def _compile_let(self, decl: DeclLet) -> None:
        """Compile a top-level let declaration."""
        fq = f'{self.module}.{decl.name}'
        env = Env(globals=self.env.globals, arity=0)
        env.self_ref_name = fq

        # Check for typeclass constraints in the type annotation
        constraints = self._extract_constraints(decl.type_ann) if decl.type_ann is not None else []

        if constraints:
            # Its dictionaries are known before its body compiles, so a
            # recursive call passes them on.
            expanded = self._expand_superclass_constraints(constraints)
            self._constrained_vars[fq] = [
                (self._resolve_class_fq(c), self._constraint_var(c, a, decl))
                for c, a in expanded]
            val = self._compile_constrained_let(decl, fq, env, constraints)
            # Record for call-site dict insertion (with superclass expansion)
            constraint_info = []
            for class_short, _type_args in expanded:
                class_fq = self._resolve_class_fq(class_short)
                methods = self._class_methods.get(class_fq, [class_short])
                class_module = class_fq.rsplit('.', 1)[0]
                method_fqs = [f'{class_module}.{m}' for m in methods]
                constraint_info.append((class_fq, method_fqs))
            self._constrained_lets[fq] = constraint_info
        else:
            # Param type hints from the annotation.  They fed the old call-site
            # instance heuristic (gone, #133); the law-shaped compile they
            # select is kept because it fixes these lets' PLAN.
            param_types = self._extract_param_types(decl.type_ann) if decl.type_ann is not None else None
            if param_types and isinstance(decl.body, ExprLam):
                user_params = self._flatten_params(decl.body)
                body_expr = self._lambda_body(decl.body)
                name_nat = encode_name(decl.name)
                val = self._compile_lam_as_law(user_params, body_expr, env, decl.name,
                                               param_types=param_types)
            else:
                val = self._compile_expr(decl.body, env, name_hint=decl.name)

        self.compiled[fq] = val
        self.env.globals[fq] = val

    def _compile_constrained_let(self, decl: DeclLet, fq: str, env: Env,
                                  constraints: list) -> Any:
        """Compile a let declaration that has typeclass constraints.

        Adds one leading parameter per method per constraint (flat dict passing).
        Superclass constraints are expanded: constrained by Ord (superclass Eq)
        adds Eq method params before Ord method params.
        Inside the body, class method FQ names are bound to their dict params.
        """
        if self.evidence is None and not self.explicit_dicts:
            raise CodegenError(
                f'codegen: constrained {fq!r} needs dictionary evidence from '
                f'the typechecker' + self._no_evidence_suffix(),
                getattr(decl, 'loc', None))
        # Expand superclass constraints
        expanded = self._expand_superclass_constraints(constraints)
        # Collect dict param names (one per method per constraint, in order).
        # Each is keyed by class and type variable, so two dictionaries of
        # one class do not collide; only the order reaches PLAN.
        dict_param_fqs: list[str] = []
        elab_entry = []
        frame = []
        for class_short, _type_args in expanded:
            class_fq = self._resolve_class_fq(class_short)
            methods = self._class_methods.get(class_fq, [class_short])
            class_module = class_fq.rsplit('.', 1)[0]
            elab_entry.append((class_fq, _type_args,
                               [f'{class_module}.{m}' for m in methods]))
            var = self._constraint_var(class_short, _type_args, decl)
            names = [self._dict_param_name(class_fq, var, m) for m in methods]
            frame.append((class_fq, var, methods, names))
            dict_param_fqs.extend(names)
        if self.elab is not None:
            self.elab.lets[fq] = elab_entry

        # Extract user params and body from the body expression
        if isinstance(decl.body, ExprLam):
            user_params = self._flatten_params(decl.body)
            body_expr = self._lambda_body(decl.body)
        else:
            user_params = []
            body_expr = decl.body

        # Build body_env: dict params first (bound by method FQ name), then user params
        body_env = Env(globals=env.globals, arity=0, self_ref_name=fq)
        for method_fq in dict_param_fqs:
            body_env = body_env.bind_param(method_fq)
        for pat in user_params:
            param_name = self._pat_var_name(pat)
            body_env = body_env.bind_param(param_name)

        body_env.top_of_law = True
        self._seal_self(body_env)
        saved_frame, self._dict_frame = self._dict_frame, ('let', fq, frame)
        try:
            body_val = self._compile_expr(body_expr, body_env, fq)
        finally:
            self._dict_frame = saved_frame
        total_arity = len(dict_param_fqs) + len(user_params)
        name_nat = encode_name(decl.name)
        return L(total_arity, name_nat, body_val)

    # -----------------------------------------------------------------------
    # Expression compilation
    # -----------------------------------------------------------------------

    def _compile_expr(self, expr: Any, env: Env, name_hint: str = '') -> Any:
        """Compile an expression to a PLAN value.

        Per AUDIT.md D8, the `top_of_law` flag must only stay True while
        we're traversing a chain of lets at the law's body root.  Any
        other expression — match, app, lambda, etc. — means we've left
        the root, and any subsequent let inside us is a nested let
        that needs lambda-lifting.  Flip the flag off here at the
        chokepoint.  ExprLet and ExprPin handle preservation themselves
        (let-chains stay at top, programmer pins are erased into the
        body's globals so the body inherits the position).
        ExprAnn is a transparent type ascription wrapper — preserve
        the flag so `let x = (e : T)` still gets the native form.
        """
        if env.top_of_law and not isinstance(expr, (ExprLet, ExprPin, ExprAnn)):
            env = env.child()
            env.top_of_law = False

        if isinstance(expr, ExprNat):
            return self._compile_nat_literal(expr.value, env)

        if isinstance(expr, (ExprText, ExprBytes, ExprHexBytes)):
            return self._compile_bytes_literal(expr, env)

        if isinstance(expr, ExprUnit):
            # Unit = 0
            return self._compile_nat_literal(0, env)

        if isinstance(expr, ExprVar):
            return self._compile_var(expr, env)

        if isinstance(expr, ExprAnn):
            return self._compile_expr(expr.expr, env, name_hint)

        if isinstance(expr, ExprApp):
            return self._compile_app(expr, env, name_hint)

        if isinstance(expr, ExprLam):
            return self._compile_lam(expr, env, name_hint)

        if isinstance(expr, ExprIf):
            return self._compile_if(expr, env, name_hint)

        if isinstance(expr, ExprMatch):
            return self._compile_match(expr, env, name_hint)

        if isinstance(expr, ExprLet):
            return self._compile_local_let(expr, env, name_hint)

        if isinstance(expr, ExprPin):
            return self._compile_expr_pin(expr, env, name_hint)

        if isinstance(expr, ExprOp):
            return self._compile_op(expr, env, name_hint)

        if isinstance(expr, ExprUnary):
            return self._compile_unary(expr, env, name_hint)

        if isinstance(expr, ExprTuple):
            return self._compile_tuple(expr, env, name_hint)

        if isinstance(expr, ExprFix):
            return self._compile_fix(expr, env, name_hint)

        if isinstance(expr, ExprHandle):
            return self._compile_handle(expr, env, name_hint)

        if isinstance(expr, ExprDo):
            return self._compile_do(expr, env, name_hint)

        raise CodegenError(
            f'codegen: unsupported expression {type(expr).__name__}',
            getattr(expr, 'loc', None),
        )

    def _compile_nat_literal(self, value: int, env: Env) -> Any:
        """
        Compile a nat literal.

        In a law body (env.arity > 0), every literal nat must be wrapped in
        the PLAN quote form A(N(0), N(value)) — never emitted as a bare N(k).

        Two reasons:
          1. Slot disambiguation. Bare N(k) in a body is a de Bruijn index
             when k ≤ arity. Quote-wrapping disambiguates literals from
             parameter references regardless of value.
          2. Plan Assembler text emission. The PLAN runtime's `kal` falls
             through on N(k) for k > arity and treats it as the constant k.
             But the Plan Assembler emitter sees a bare PNat and renders
             it as `_k` (a slot reference) — there is no out-of-band signal
             for "this PNat is a constant, not a slot." Always quote-wrapping
             eliminates the ambiguity at the source.

        Outside a law body, N(value) is safe.
        """
        if env.arity > 0:
            return bquote(N(value))   # quote form: returns literal nat value
        return N(value)

    def _compile_bytes_literal(self, expr: Any, env: Env) -> Any:
        """Compile a bytes/text literal to a (byte_length, content_nat) PLAN pair.

        Text encoding per spec §6 / spec/00-primitives.md §6:
          Text = A(byte_length : Nat, content_nat : Nat)
        where content_nat is the UTF-8 byte sequence as a little-endian nat.

        Bytes uses the same structural pair encoding (no UTF-8 invariant).

        At top level (env.arity == 0):
          A(N(byte_length), N(content_nat))

        Inside a law body (env.arity > 0):
          bapp(body_nat(byte_length), body_nat(content_nat))
          which evaluates to A(byte_length_val, content_nat_val).
        """
        if isinstance(expr, ExprText):
            if isinstance(expr.value, str):
                b = expr.value.encode('utf-8')
            else:
                # interpolated — not supported in bootstrap codegen
                raise CodegenError(
                    'codegen: interpolated strings not supported',
                    getattr(expr, 'loc', None),
                )
        elif isinstance(expr, (ExprBytes, ExprHexBytes)):
            b = expr.value
        else:
            b = b''
        byte_length = len(b)
        content = int.from_bytes(b, 'little') if b else 0
        bl_val = self._compile_nat_literal(byte_length, env)
        cn_val = self._compile_nat_literal(content, env)
        if env.arity == 0:
            return A(N(byte_length), N(content))
        else:
            return bapp(bl_val, cn_val)

    def _default_class_var(self, ty: Any) -> bool:
        """Whether `ty` is the class variable of the class default being
        compiled (inside an instance, that is the instance's own type)."""
        from bootstrap.typecheck import TMeta
        if not self._compiling_default or not isinstance(ty, TMeta):
            return False
        frame = self._dict_frame
        if frame is None or frame[0] != 'inst':
            return False
        cv = self._default_obligations.get(('classvar', self._compiling_default))
        return isinstance(cv, TMeta) and cv.id == ty.id

    def _refuse_free_default_var(self, class_fq: str, ty: Any, loc) -> None:
        """In a class default, a dictionary at a type variable other than
        the class variable: no dictionary for it is passed (method-level
        constraints are refused, `_compile_class`), so none exists; by
        name it took the context's."""
        from bootstrap.typecheck import TMeta
        frame = self._dict_frame
        if (not self._compiling_default or frame is None
                or frame[0] != 'inst' or not isinstance(ty, TMeta)
                or self._default_class_var(ty)):
            return
        if ('classvar', self._compiling_default) not in self._default_obligations:
            return
        heads = (self.evidence.inst_vars.get(frame[1])
                 if self.evidence is not None else None) or {}
        if any(isinstance(m, TMeta) and m.id == ty.id for m in heads.values()):
            return
        raise CodegenError(
            f'codegen: class default {self._compiling_default!r} needs '
            f'{class_fq.split(".")[-1]} at a type variable other than the '
            f'class variable, for which no dictionary is passed', loc)

    def _has_evidence(self) -> bool:
        """Whether uses compiled now take dictionaries from evidence: the
        module's own, or, in a class default, the evidence carried with
        the class (`_default_obligations`)."""
        return self.evidence is not None or bool(self._compiling_default)

    def _at_instance_type(self, ty: Any, loc) -> Any:
        """A class default's class variable, read as the instance's type:
        its head constructor applied to a variable per parameter.  For an
        applied head the variables are its own (`_resolve_dict` maps them
        to the context's dictionaries); for a bare head they are fresh, and
        the context's one dictionary per class serves them.  Fresh, not the
        type checker's: the instance's bodies may have solved those."""
        from bootstrap.typecheck import TMeta, TCon, TApp
        if not self._default_class_var(ty):
            return ty
        base = self._dict_frame[1]
        info = self._inst_contexts.get(base)
        head_fq = (info[2] if info and info[2]
                   else base.rsplit('_', 1)[-1])
        head_vars = info[3] if info and len(info) > 3 else None
        out: Any = TCon(head_fq)
        if head_vars:
            metas = self._head_metas(base, head_vars)
            for v in head_vars:
                out = TApp(out, metas[v])
            return out
        n = (self.evidence.inst_arity.get(base)
             if self.evidence is not None else None)
        if n is None:
            n = 1 if info and info[1] else 0
        for _ in range(n):
            self._fresh_meta_id -= 1
            out = TApp(out, TMeta(self._fresh_meta_id))
        return out

    def _head_metas(self, base: str, head_vars: list) -> dict:
        """An applied-head instance's {head variable: meta}: the type
        checker's, or, without evidence, metas of codegen's own."""
        from bootstrap.typecheck import TMeta
        own = (self.evidence.inst_vars.get(base)
               if self.evidence is not None else None)
        if own:
            return own
        if base not in self._own_head_metas:
            metas = {}
            for v in head_vars:
                self._fresh_meta_id -= 1
                metas[v] = TMeta(self._fresh_meta_id)
            self._own_head_metas[base] = metas
        return self._own_head_metas[base]

    def _refuse_default_guess(self, expr: Any) -> None:
        """A class method used in a class default that has no evidence for
        that use: by name it would be the instance's own method, right only
        at the class variable, so without evidence the default is refused
        rather than guessed (Glass IR recompiles, explicit_dicts, aside)."""
        if (not self._compiling_default or self.explicit_dicts
                or not isinstance(expr, ExprVar)):
            return
        fq = str(expr.name)
        mod, _, short = fq.rpartition('.')
        if not any(cfq.rpartition('.')[0] == mod and short in ms
                   for cfq, ms in self._class_methods.items()):
            return
        raise CodegenError(
            f'codegen: class default {self._compiling_default!r} calls '
            f'{fq!r}, which needs dictionary evidence from the '
            f'typechecker' + self._no_evidence_suffix(),
            getattr(expr, 'loc', None))

    def _default_self_ref(self, expr: Any) -> str | None:
        """The instance method a class default's use of its own class's
        method means, or None.  A default is written at the class variable
        (`neq = λ a b → … eq a b …`), so inside a constrained instance its
        own-class method is this instance's method at this instance's type:
        the instance's method global applied to its context dictionaries.
        By name it would be the context's method, the element's `eq`."""
        ds = self._default_self
        if ds is None or not isinstance(expr, ExprVar):
            return None
        fq = str(expr.name)
        if fq not in ds[0]:
            return None
        ob = self.evidence.obligations.get(id(expr)) if self.evidence else None
        if ob is None:
            ob = self._default_obligations.get(id(expr))
        if ob is None:
            if self.explicit_dicts:
                # Explicit Glass IR is recompiled without evidence: take
                # the choice the evidence gives a default written at its
                # class variable; if the original compile chose otherwise
                # the round trip's PLAN comparison reports it.
                return ds[0][fq]
            raise CodegenError(
                f'codegen: class default {self._compiling_default!r} calls '
                f'{fq!r}, which needs dictionary evidence from the '
                f'typechecker' + self._no_evidence_suffix(),
                getattr(expr, 'loc', None))
        if ob[0] == 'method':
            from bootstrap.typecheck import TMeta
            ty = ob[1][1]
            while isinstance(ty, TMeta) and ty.ref is not None:
                ty = ty.ref
            if not isinstance(ty, TMeta):
                return None     # at a fixed type: an ordinary choice
            self._refuse_free_default_var(ob[1][0], ty,
                                          getattr(expr, 'loc', None))
        return ds[0][fq]

    def _compile_var(self, expr: ExprVar, env: Env) -> Any:
        """Compile a variable reference."""
        own = self._default_self_ref(expr)
        if own is not None:
            val = self._compile_global_ref(own, env, getattr(expr, 'loc', None))
            for name in self._default_self[1]:
                dv = N(env.locals[name])
                val = A(val, dv) if env.arity == 0 else bapp(val, dv)
            return val
        md = self._method_dict(expr)
        if md is not None:
            # A class method: its dictionary's method, chosen by type.
            ev, idx = md
            if self.elab is not None:
                self.elab.vars[id(expr)] = ('method', str(expr.name), ev)
            return self._dict_values(ev, env, only=idx,
                                     loc=getattr(expr, 'loc', None))[0]
        fq = str(expr.name)
        if (self._has_evidence() and fq in self._constrained_vars
                and fq != env.self_ref_name):
            # A constrained global not in call position: apply it to its
            # dictionaries here, as `_compile_constrained_app` does.
            loc = getattr(expr, 'loc', None)
            val = self._compile_global_ref(fq, env, loc)
            evs = self._call_dicts(fq, expr, loc)
            for ev in evs:
                for dv in self._dict_values(ev, env, loc=loc):
                    val = A(val, dv) if env.arity == 0 else bapp(val, dv)
            if self.elab is not None:
                self.elab.vars[id(expr)] = ('dicts', fq, evs)
            return val
        val = self._compile_var_inner(expr, env)
        if self.elab is not None:
            fq = str(expr.name)
            if (env.self_ref_name and env.arity > 0 and val == N(0)
                    and (fq == env.self_ref_name or
                         fq.split('.')[-1] == env.self_ref_name.split('.')[-1])):
                self.elab.vars[id(expr)] = ('self', env.self_ref_name, None)
            elif fq in env.locals:
                self.elab.vars[id(expr)] = ('local', fq, None)
            elif fq in env.globals:
                self.elab.vars[id(expr)] = ('global', fq, env.globals[fq])
        return val

    def _compile_var_inner(self, expr: ExprVar, env: Env) -> Any:
        fq = str(expr.name)

        # Self-reference: inside a law body, the function's own FQ name → N(0)
        if env.self_ref_name and env.arity > 0:
            if fq == env.self_ref_name or fq.split('.')[-1] == env.self_ref_name.split('.')[-1]:
                return N(0)

        # Local de Bruijn reference
        if fq in env.locals:
            idx = env.locals[fq]
            # Inside a law body, de Bruijn index is just the nat itself
            return N(idx)

        # Global reference (top-level let or constructor)
        if fq in env.globals:
            val = env.globals[fq]
            if isinstance(val, _MutualRef):
                if env.arity > 0:
                    # Extract law_j from the shared row and partially apply it
                    # to the shared row so callers only see the original arity.
                    # The shared row is at env.locals['__shared__'] (index s_idx).
                    # j_val is the literal nat j (using quote form to avoid de Bruijn collision)
                    # bapp(N(s_idx), j_val) = (shared_row j) = law_j
                    # bapp(law_j, N(s_idx)) = law_j shared_row  (1 arg consumed)
                    s_idx = env.locals.get('__shared__', 1)
                    j_val = self._compile_nat_literal(val.index, env)
                    return bapp(bapp(N(s_idx), j_val), N(s_idx))
                else:
                    raise CodegenError(
                        f'codegen: mutual SCC reference {fq!r} used outside a law body',
                        getattr(expr, 'loc', None),
                    )
            if env.arity == 0:
                # At top level: return the value directly
                return val
            else:
                # Inside a law body: nat globals (True=1, False=0, nullary constructors)
                # must use the quote form A(N(0), N(k)) so kal returns the bare nat k,
                # not a pinned version that breaks Case_ dispatch.
                if is_nat(val):
                    return self._compile_nat_literal(val, env)
                # Apps (partial applications) are safe as law body literals — kal
                # returns them as-is.  Pinning them creates Pin(App(...)) which the
                # evaluator can't exec when later saturated.
                if is_app(val) or is_pin(val):
                    return bconst(val)
                return bconst(P(val))

        # Last resort: try with module prefix stripped (for builtins)
        short = fq.split('.')[-1]
        if short in env.globals:
            val = env.globals[short]
            if isinstance(val, _MutualRef):
                if env.arity > 0:
                    s_idx = env.locals.get('__shared__', 1)
                    j_val = self._compile_nat_literal(val.index, env)
                    return bapp(bapp(N(s_idx), j_val), N(s_idx))
                else:
                    raise CodegenError(
                        f'codegen: mutual SCC reference {short!r} used outside a law body',
                        getattr(expr, 'loc', None),
                    )
            if env.arity == 0:
                return val
            if is_nat(val):
                return self._compile_nat_literal(val, env)
            if is_app(val) or is_pin(val):
                return bconst(val)
            return bconst(P(val))

        if fq in self._method_names():
            raise CodegenError(
                f'codegen: class method {fq!r} needs dictionary evidence from '
                f'the typechecker' + self._no_evidence_suffix(),
                getattr(expr, 'loc', None))
        raise CodegenError(
            f'codegen: unbound variable {fq!r}',
            getattr(expr, 'loc', None),
        )

    def _method_names(self) -> set:
        return {f'{c.rsplit(".", 1)[0]}.{m}'
                for c, ms in self._class_methods.items() for m in ms}

    def _compile_app(self, expr: ExprApp, env: Env, name_hint: str) -> Any:
        """Compile function application.

        If the outermost function is a constrained let applied to its first
        user argument (bare ExprVar call), insert the resolved dict args first.
        """
        # Detect: ExprApp(ExprVar(constrained_fn), first_user_arg)
        # We check if the direct function (not a chain) is a bare constrained let.
        # Walk to the root of the application chain.
        root = expr.fun
        while isinstance(root, ExprApp):
            root = root.fun
        if self.explicit_dicts:
            node = expr
            while isinstance(node, ExprApp):
                if isinstance(node.arg, ExprDictArg):
                    return self._compile_explicit_dict_app(expr, env)
                node = node.fun
        if ((not self.explicit_dicts or self._compiling_default)
                and isinstance(root, ExprVar)):
            # A class default is compiled from source even when explicit
            # Glass IR is recompiled, so its calls take their dictionaries
            # from the evidence carried with the class.
            root_fq = str(root.name)
            if root_fq in self._constrained_vars:
                return self._compile_constrained_app(expr, env, name_hint)

        fn_val = self._compile_expr(expr.fun, env)
        arg_val = self._compile_expr(expr.arg, env)

        if env.arity == 0:
            # At top level: build a direct App node
            return A(fn_val, arg_val)
        else:
            # Inside a law body: use bapp notation (0 f x)
            return bapp(fn_val, arg_val)

    def _compile_constrained_app(self, expr: ExprApp, env: Env, name_hint: str) -> Any:
        """Compile a call to a constrained function, auto-inserting dict args.

        Unwraps the full application chain f a1 a2 ... aN, inserts dict args
        between f and the user args, then recompiles the full chain.
        """
        # Unwrap application chain: collect args, find root function
        args: list = []
        node: Any = expr
        while isinstance(node, ExprApp):
            args.append(node.arg)
            node = node.fun
        args.reverse()
        fn_expr = node  # ExprVar(constrained_fn_fq)
        fq = str(fn_expr.name)

        # Compile function reference (a recursive call: as any self-reference)
        if fq in self.env.globals:
            fn_val = self._compile_global_ref(fq, env, getattr(expr, 'loc', None))
        else:
            fn_val = self._compile_var_inner(fn_expr, env)
        result = fn_val

        # Apply dict args (one per method per constraint), chosen by type.
        loc = getattr(expr, 'loc', None)
        elab_call = []
        for ev in self._call_dicts(fq, fn_expr, loc):
            for dict_val in self._dict_values(ev, env, loc=loc):
                result = A(result, dict_val) if env.arity == 0 else bapp(result, dict_val)
            elab_call.append(ev)
        if self.elab is not None:
            self.elab.calls[id(expr)] = elab_call

        # Apply user args
        for arg_expr in args:
            arg_val = self._compile_expr(arg_expr, env)
            if env.arity == 0:
                result = A(result, arg_val)
            else:
                result = bapp(result, arg_val)

        return result

    def _compile_explicit_dict_app(self, expr: ExprApp, env: Env) -> Any:
        """Compile `f [X.inst_C_T] … a1 … an` (Glass IR, explicit_dicts).

        The same PLAN as `_compile_constrained_app` builds for the call
        whose dictionaries were chosen implicitly: the function as a global
        reference, then each `[X.inst_C_T]` expanded to the instance's
        method globals, one per method of C in the codegen's method order
        (the method law `X.inst_C_T_m`, else the single-method dict
        `X.inst_C_T`), then the user arguments.
        """
        args: list = []
        node: Any = expr
        while isinstance(node, ExprApp):
            args.append(node.arg)
            node = node.fun
        args.reverse()
        if not isinstance(node, ExprVar):
            raise CodegenError('codegen: [dict] argument to a non-variable',
                               getattr(expr, 'loc', None))
        if str(node.name) in self.env.globals:
            result = self._compile_global_ref(str(node.name), env,
                                              getattr(expr, 'loc', None))
        else:
            result = self._compile_var_inner(node, env)   # a recursive call

        def app(f, x):
            return A(f, x) if env.arity == 0 else bapp(f, x)

        dicts_done = False
        for a in args:
            if isinstance(a, ExprDictArg):
                if dicts_done:
                    raise CodegenError('codegen: [dict] argument after a '
                                       'user argument', a.loc)
                for val in self._dict_arg_values(a, env):
                    result = app(result, val)
            else:
                dicts_done = True
                result = app(result, self._compile_expr(a, env))
        return result

    def _dict_arg_values(self, arg: 'ExprDictArg', env: Env) -> list:
        """The PLAN values, one per method, a `[…]` dictionary argument
        stands for (Glass IR, explicit_dicts):

          [X.inst_C_T]            the instance's method globals
          [X.inst_C_T [d1] …]     those, applied to the dictionaries its
                                  context takes
          [C#v]                   the enclosing let's parameter for (C, v),
          [C#]                    or the enclosing instance's context of C
                                  (`glass_ir_parse` lowers a named `[d]`
                                  to these; '#' is in no source name)
        """
        e = arg.expr
        subs = []
        while isinstance(e, ExprApp):
            if not isinstance(e.arg, ExprDictArg):
                raise CodegenError('codegen: an instance in a [dict] argument '
                                   'takes only [dict] arguments', arg.loc)
            subs.insert(0, e.arg)
            e = e.fun
        if isinstance(e, ExprVar) and '#' in str(e.name):
            if subs:
                raise CodegenError('codegen: a dictionary parameter takes no '
                                   '[dict] arguments', arg.loc)
            class_fq, _, var = str(e.name).partition('#')
            cmod = class_fq.rsplit('.', 1)[0]
            out = []
            for m in self._class_methods.get(class_fq, []):
                name = (self._dict_param_name(class_fq, var, m) if var
                        else f'{cmod}.{m}')
                if name not in env.locals:
                    raise CodegenError(f'codegen: no dictionary parameter '
                                       f'{class_fq} {var or "(context)"} in '
                                       f'scope', arg.loc)
                out.append(N(env.locals[name]))
            return out
        sub_vals = [v for s in subs for v in self._dict_arg_values(s, env)]
        out = []
        for key in self._expand_dict_bundle(ExprDictArg(e, arg.loc)):
            val = self._compile_global_ref(key, env, arg.loc)
            for sv in sub_vals:
                val = A(val, sv) if env.arity == 0 else bapp(val, sv)
            out.append(val)
        return out

    def _expand_dict_bundle(self, arg: 'ExprDictArg') -> list[str]:
        """The method globals a `[X.inst_C_T]` dictionary argument stands for."""
        if not isinstance(arg.expr, ExprVar):
            raise CodegenError('codegen: a [dict] argument must name an '
                               'instance (X.inst_Class_Type)', arg.loc)
        bundle = str(arg.expr.name)
        module, _, short = bundle.rpartition('.')
        parts = short.split('_')
        if len(parts) != 3 or parts[0] != 'inst':
            raise CodegenError(f'codegen: {bundle!r} is not an instance '
                               f'name (X.inst_Class_Type)', arg.loc)
        class_short, type_key = parts[1], parts[2]
        class_fq = self._resolve_class_fq(class_short)
        keys = []
        for m in self._class_methods.get(class_fq, [class_short]):
            method_key = f'{bundle}_{m}'
            if method_key in self.env.globals:
                keys.append(method_key)
            elif bundle in self.env.globals:
                keys.append(bundle)
            else:
                raise CodegenError(f'codegen: no instance {bundle!r} '
                                   f'(method {m!r})', arg.loc)
        return keys

    def _compile_global_ref(self, fq: str, env: Env, loc=None) -> Any:
        """Compile a reference to a global value, respecting body vs. top-level context."""
        val = self.env.globals.get(fq)
        if val is None:
            raise CodegenError(f'codegen: unknown global {fq!r}', loc)
        if env.arity == 0:
            return val
        if is_nat(val):
            return self._compile_nat_literal(val, env)
        if is_app(val) or is_pin(val):
            return bconst(val)
        return bconst(P(val))

    def _type_to_instance_key(self, ty: Any) -> str | None:
        """Convert a typecheck monotype to an instance-key string.

        Mirrors `_typearg_key`: for `TApp` use the outer constructor only, and
        strip module qualification (`Core.List` → `List`) so the key matches
        the form used at instance registration. Returns None when the type
        carries no usable head constructor (unresolved meta, type variable,
        function, tuple, etc.).
        """
        from bootstrap.typecheck import TCon, TApp, TMeta, TComp
        # Walk meta chains so we read through resolved unification variables.
        while isinstance(ty, TMeta) and ty.ref is not None:
            ty = ty.ref
        if isinstance(ty, TCon):
            return ty.name.rsplit('.', 1)[-1]
        if isinstance(ty, TApp):
            return self._type_to_instance_key(ty.fun)
        if isinstance(ty, TComp):
            # Computation type {row} t — instance lookup uses the value type.
            return self._type_to_instance_key(ty.ty)
        return None

    def _compile_lam(self, expr: ExprLam, env: Env, name_hint: str) -> Any:
        """
        Compile a lambda expression.

        If the lambda is in a top-level context (env.arity == 0) and we have
        a name_hint, compile to a named law with lambda lifting.

        If the lambda is nested, lambda-lift it: collect free variables, add
        them as extra parameters, and return a partial application at the call site.
        """
        # Collect all parameters (may be multi-param lambda after desugaring)
        params = self._flatten_params(expr)
        # Descend into nested lambdas to find the true body
        body_expr = self._lambda_body(expr)

        if env.arity == 0:
            # Top-level lambda → named law
            return self._compile_lam_as_law(params, body_expr, env, name_hint)
        else:
            # Nested lambda → lambda lifting
            return self._compile_lam_lifted(params, body_expr, env, name_hint)

    def _flatten_params(self, expr: ExprLam) -> list:
        """Collect all param patterns of a multi-param lambda."""
        params = list(expr.params)
        inner = expr.body
        while isinstance(inner, ExprLam):
            params.extend(inner.params)
            inner = inner.body
        return params

    def _lambda_body(self, expr: ExprLam) -> Any:
        """Descend into nested lambdas to find the innermost body."""
        inner = expr.body
        while isinstance(inner, ExprLam):
            inner = inner.body
        return inner

    def _compile_lam_as_law(self, params: list, body_expr: Any, env: Env, name_hint: str,
                             param_types: list | None = None) -> Any:
        """Compile params + body as a top-level (named) law.

        param_types: optional list of type-key strings (one per param, in order).
        When provided, param type info is recorded in the body env for constrained
        call-site dict insertion.
        """
        # Build body env with params bound
        body_env = Env(globals=env.globals, arity=0, self_ref_name=env.self_ref_name,
                       param_types=dict(env.param_types))
        for i, pat in enumerate(params):
            param_name = self._pat_var_name(pat)
            if param_types and i < len(param_types) and param_types[i] is not None:
                body_env = body_env.bind_param_typed(param_name, param_types[i])
            else:
                body_env = body_env.bind_param(param_name)

        body_env.top_of_law = True
        self._seal_self(body_env)
        body_val = self._compile_expr(body_expr, body_env, name_hint)
        name_nat = encode_name(name_hint) if name_hint else 0
        return L(len(params), name_nat, body_val)

    def _seal_self(self, env: Env) -> None:
        """Bind the law's self-reference as an ordinary local at slot 0 (N(0))
        and clear self_ref_name, so the generic free-variable capture path
        threads self into any sub-law the compiler generates — no per-site
        special-casing.  Only inside a law body (arity > 0); at top level self
        is a global pin.  `setdefault` lets a same-named parameter win."""
        if env.self_ref_name and env.arity > 0:
            env.locals.setdefault(env.self_ref_name, 0)
            # Defensive: scope resolution fully qualifies global references,
            # and no current test depends on the short-name binding.  It
            # mirrors the lifting paths below and `cg_seal_self` in Compiler.gls.
            env.locals.setdefault(env.self_ref_name.split('.')[-1], 0)
            env.self_ref_name = ''

    def _compile_lam_lifted(self, params: list, body_expr: Any, env: Env, name_hint: str) -> Any:
        """
        Lambda-lift a nested lambda.

        Strategy:
        1. Find free variables in the lambda body (variables in env.locals
           not bound by the new params).
        2. Create a new law with (free_vars + params) as parameters.
        3. Return a partial application of that law to the free vars.
        """
        param_names = [self._pat_var_name(p) for p in params]
        free_vars = self._free_vars(body_expr, set(param_names), env)

        # Build the lifted law's env: free vars first (leading params), then own params
        lifted_env = Env(globals=env.globals, arity=0)
        for fv in free_vars:
            lifted_env = lifted_env.bind_param(fv)
        for pn in param_names:
            lifted_env = lifted_env.bind_param(pn)

        lifted_env.top_of_law = True
        body_val = self._compile_expr(body_expr, lifted_env)
        name_nat = encode_name(name_hint) if name_hint else 0
        lifted_law = L(len(free_vars) + len(params), name_nat, body_val)

        # At the call site, partially apply the lifted law to the free vars.
        # In a law body, we reference free vars by their de Bruijn indices from env.locals.
        if not free_vars:
            # No captures: just return the law (as a pin to avoid de Bruijn collision)
            return P(lifted_law)

        # Apply captured values using bapp
        # The lifted law itself must be wrapped (it's a literal value in a law body)
        result = P(lifted_law)
        for fv in free_vars:
            fv_ref = N(env.locals[fv])  # de Bruijn index in the *outer* env
            result = bapp(result, fv_ref)
        return result

    def _free_vars(self, expr: Any, bound: set, env: Env) -> list:
        """
        Compute free variables in expr that appear in env.locals but not in bound.
        Returns a list in env.locals key order (for deterministic lambda lifting).
        """
        found = set()
        self._collect_free(expr, bound, env, found)
        # Return in the order they appear in env.locals
        return [k for k in env.locals if k in found]

    def _collect_free(self, expr: Any, bound: set, env: Env, found: set) -> None:
        """Recursively collect free variable names."""
        if isinstance(expr, ExprVar):
            name = str(expr.name)
            if (name in env.locals and name not in bound
                    and not self._reads_by_evidence(expr)):
                found.add(name)
            for dn in self._implicit_names(expr):
                if dn in env.locals and dn not in bound:
                    found.add(dn)
            # If the name resolves to a _MutualRef in globals, the expression
            # implicitly uses __shared__ (the shared row).  Mark it as free so
            # lambda-lifting captures it correctly.
            fq = name
            resolved_val = env.globals.get(fq) or env.globals.get(name.split('.')[-1])
            if isinstance(resolved_val, _MutualRef) and '__shared__' in env.locals and '__shared__' not in bound:
                found.add('__shared__')
        elif isinstance(expr, ExprDictArg):
            for dn in self._implicit_names(expr):
                if dn in env.locals and dn not in bound:
                    found.add(dn)
        elif isinstance(expr, ExprApp):
            self._collect_free(expr.fun, bound, env, found)
            self._collect_free(expr.arg, bound, env, found)
        elif isinstance(expr, ExprLam):
            new_bound = set(bound)
            for p in expr.params:
                pn = self._pat_var_name(p)
                if pn:
                    new_bound.add(pn)
            self._collect_free(expr.body, new_bound, env, found)
        elif isinstance(expr, ExprIf):
            self._collect_free(expr.cond, bound, env, found)
            self._collect_free(expr.then_, bound, env, found)
            self._collect_free(expr.else_, bound, env, found)
        elif isinstance(expr, ExprMatch):
            self._collect_free(expr.scrutinee, bound, env, found)
            for pat, guard, body in expr.arms:
                arm_bound = set(bound) | self._pat_binds(pat)
                self._collect_free(body, arm_bound, env, found)
        elif isinstance(expr, ExprLet):
            self._collect_free(expr.rhs, bound, env, found)
            new_bound = set(bound)
            pn = self._pat_var_name(expr.pattern)
            if pn:
                new_bound.add(pn)
            self._collect_free(expr.body, new_bound, env, found)
        elif isinstance(expr, ExprOp):
            self._collect_free(expr.lhs, bound, env, found)
            self._collect_free(expr.rhs, bound, env, found)
        elif isinstance(expr, ExprUnary):
            self._collect_free(expr.operand, bound, env, found)
        elif isinstance(expr, ExprAnn):
            self._collect_free(expr.expr, bound, env, found)
        elif isinstance(expr, ExprTuple):
            for e in expr.elems:
                self._collect_free(e, bound, env, found)
        elif isinstance(expr, ExprFix):
            lam = expr.lam
            all_params = self._flatten_params(lam)
            body = self._lambda_body(lam)
            new_bound = set(bound)
            for p in all_params:
                pn = self._pat_var_name(p)
                if pn:
                    new_bound.add(pn)
            self._collect_free(body, new_bound, env, found)
        elif isinstance(expr, ExprHandle):
            self._collect_free(expr.comp, bound, env, found)
            for arm in expr.arms:
                if isinstance(arm, HandlerReturn):
                    arm_bound = set(bound) | self._pat_binds(arm.pattern)
                    self._collect_free(arm.body, arm_bound, env, found)
                elif isinstance(arm, HandlerOp):
                    arm_bound = set(bound) | {arm.resume}
                    for p in arm.arg_pats:
                        arm_bound |= self._pat_binds(p)
                    self._collect_free(arm.body, arm_bound, env, found)
        elif isinstance(expr, ExprDo):
            self._collect_free(expr.rhs, bound, env, found)
            new_bound = set(bound) | {expr.name}
            self._collect_free(expr.body, new_bound, env, found)

    def _pat_binds(self, pat: Any) -> set:
        """Collect names bound by a pattern."""
        if isinstance(pat, PatVar):
            return {pat.name}
        if isinstance(pat, PatCon):
            result = set()
            for p in pat.args:
                result |= self._pat_binds(p)
            return result
        if isinstance(pat, PatTuple):
            result = set()
            for p in pat.pats:
                result |= self._pat_binds(p)
            return result
        return set()

    def _pat_var_name(self, pat: Any) -> str:
        """Extract the variable name from a simple pattern."""
        if isinstance(pat, PatVar):
            return pat.name
        if isinstance(pat, PatWild):
            return '_wild'
        return '_pat'

    # -----------------------------------------------------------------------
    # if/then/else
    # -----------------------------------------------------------------------

    # Shared helper values embedded in compiled laws.
    # identity: L(1, 0, N(1)) — returns its argument
    # const2:   L(2, 0, N(1)) — takes 2 args, returns first
    _ID_LAW = L(1, 0, N(1))
    _CONST2_LAW = L(2, 0, N(1))
    # Null dispatch: 3-arg law that returns 0. Used as dispatch_parent at the
    # outermost handler level. Should never be reached in a well-typed program,
    # but if it is, the body must be a value Reaver can return safely. Quote
    # form `A(N(0), N(0))` is the literal Nat 0; `P(N(0))` would be the
    # un-dispatchable Pin opcode pin (see `body_nat`).
    _NULL_DISPATCH = _PerTarget(lambda: L(3, encode_name('_null_dispatch'), bquote(N(0))))
    # Compose: L(3, name, f(g(x))) — compose(f, g, x) = f(g(x))
    # Used by handle to build composed return continuations.
    _COMPOSE = _PerTarget(lambda: L(3, encode_name('_compose'), bapp(N(1), bapp(N(2), N(3)))))

    # Open-continuation CPS helpers (M13.3: shallow handler support).
    # Continuations are 2-arg: (dispatch, value) → result.
    # id_open: (dispatch, value) → value — root continuation for `run`
    _ID_OPEN = L(2, 0, N(2))
    # compose_open: (f_open, g, dispatch', x) → f_open(dispatch', g(x))
    # Used by handle to build composed open return continuations.
    _COMPOSE_OPEN = _PerTarget(lambda: L(4, encode_name('_compose_open'),
                       bapp(bapp(N(1), N(3)), bapp(N(2), N(4)))))
    # forward_k: (k_open, dispatch_fn_base, dispatch', v) → k_open(dispatch_fn_base(dispatch'), v)
    # Used when forwarding an unhandled op to the parent dispatch.
    # dispatch_fn_base is the current handler's dispatch partially applied with
    # captures but NOT dp — applying dispatch' to it reinstalls the handler with
    # dispatch' as the new parent.  This preserves nested handler layering.
    _FORWARD_K = _PerTarget(lambda: L(4, encode_name('_forward_k'),
                    bapp(bapp(N(1), bapp(N(2), N(3))), N(4))))

    def _compile_if(self, expr: ExprIf, env: Env, name_hint: str) -> Any:
        """
        Compile if/then/else as a Bool dispatch (False=0, True=1).

        Both branches are lambda-lifted into Pin'd 1-arg thunk laws so
        neither is forced by the surrounding `kal` walk.  Op2 selects which
        Pin to apply based on the condition; the dummy argument enters the
        chosen law's body, evaluating only the selected branch.

        Without this lifting (the previous encoding inlined both branches
        as `bapp(const2_pin, body)` chains), `kal`'s recursion through the
        `(0 f x)` shape would force a recursive call in either branch
        before op2 could dispatch — a silent infinite loop at evaluation
        time, even when the branch should not have been taken (issue #1b).
        """
        cond_body = self._compile_expr(expr.cond, env)

        # Lift each branch into a 1-arg thunk law (Pin'd, so kal won't recurse).
        # The 1-arg parameter is unused inside the body — it exists only to
        # keep the law a Pin until selected and applied.
        then_thunk = self._make_pred_succ_law(expr.then_, '__if_thunk__', env,
                                              name_hint + '_then')
        else_thunk = self._make_pred_succ_law(expr.else_, '__if_thunk__', env,
                                              name_hint + '_else')

        const2_pin = P(self._CONST2_LAW)
        # Op2(zero_val=else_thunk, succ=const2(then_thunk), cond) selects a
        # thunk Pin: returns else_thunk for cond=0, returns then_thunk for
        # cond=succ (because const2 ignores the predecessor).  Applying the
        # selected Pin to a dummy argument enters its body and evaluates the
        # corresponding branch.
        if env.arity == 0:
            selected = self._elim_app(
                P(self._ID_LAW), P(self._ID_LAW), P(self._ID_LAW),
                else_thunk, A(const2_pin, then_thunk), cond_body,
            )
            return A(selected, N(0))
        else:
            selected = self._make_op2_dispatch(else_thunk,
                                               bapp(const2_pin, then_thunk),
                                               cond_body, env)
            return bapp(selected, N(0))

    # -----------------------------------------------------------------------
    # Pattern matching
    # -----------------------------------------------------------------------

    def _compile_match(self, expr: ExprMatch, env: Env, name_hint: str) -> Any:
        """
        Compile a match expression.

        Handles:
        - Matching on Nat literals (0, 1, ...) using opcode 2 (nat iteration)
        - Matching on Bool (True/False = nat 1/0) — same as Nat
        - Matching on algebraic type constructors (tagged rows)
        - Wildcard / variable patterns
        """
        scrutinee = self._compile_expr(expr.scrutinee, env)
        arms = expr.arms
        match_loc = getattr(expr, 'loc', None)

        # Classify the match based on the first meaningful pattern
        first_pat = arms[0][0] if arms else None

        if self._is_nat_match(arms):
            return self._compile_nat_match(scrutinee, arms, env, name_hint, loc=match_loc)
        elif self._is_con_match(arms):
            return self._compile_con_match(scrutinee, arms, env, name_hint, loc=match_loc)
        elif self._is_tuple_match(arms):
            return self._compile_tuple_match(scrutinee, arms, env, name_hint, loc=match_loc)
        else:
            # Wildcard or variable match: just bind the scrutinee
            return self._compile_fallback_match(scrutinee, arms, env, name_hint, loc=match_loc)

    def _is_nat_match(self, arms) -> bool:
        """True if any arm has a PatNat pattern."""
        for pat, _, _ in arms:
            if isinstance(pat, PatNat):
                return True
        return False

    def _is_con_match(self, arms) -> bool:
        """True if any arm has a PatCon pattern."""
        for pat, _, _ in arms:
            if isinstance(pat, PatCon):
                return True
        return False

    def _compile_nat_match(self, scrutinee: Any, arms: list, env: Env, name_hint: str, loc=None) -> Any:
        """
        Compile match on Nat patterns using opcode 2 (nat iteration).

        Opcode 2: (2 zero_case succ_fn n)
        - if n == 0 → zero_case
        - if n == k+1 → apply succ_fn to k

        For matching { 0 -> e0 | _ -> e1 }:
          (2 e0 (λ prev -> e1) scrutinee)

        For matching { 0 -> e0 | 1 -> e1 | _ -> e2 }:
          (2 e0 (λ prev -> (2 e1 (λ prev2 -> e2) prev)) scrutinee)
        """
        # Sort arms: nat arms first (by tag), then wildcard
        nat_arms = [(pat.value, body) for pat, _, body in arms if isinstance(pat, PatNat)]
        wild_arm = next(((pat, body) for pat, _, body in arms
                        if isinstance(pat, (PatWild,)) or
                        (isinstance(pat, PatVar))), None)
        wild_body = wild_arm[1] if wild_arm else None
        wild_var = wild_arm[0].name if (wild_arm and isinstance(wild_arm[0], PatVar)) else None

        if not nat_arms:
            # Only wildcard
            return self._compile_expr(wild_body, env, name_hint)

        # Sort arms by tag and dispatch.  Top-level and law-body contexts
        # share the same dispatch shape; `_build_nat_dispatch` handles the
        # `env.arity == 0` vs `env.arity > 0` split internally.
        nat_arms = sorted(nat_arms, key=lambda t: t[0])
        return self._build_nat_dispatch(
            nat_arms, wild_body, wild_var, scrutinee, env, name_hint
        )

    def _make_op2_dispatch(self, zero_val, succ_body, scrutinee_body, env: Env) -> Any:
        """
        Build an Elim dispatch: if scrutinee==0 return zero_val, else apply succ_body to pred.

        Uses BPLAN-named ``Elim`` (6-arity) — (p, l, a, z, m, o). The
        p/l/a handlers are identity (unused when the scrutinee is a Nat).
        """
        id_pin = P(self._ID_LAW)
        if env.arity == 0:
            return self._elim_app(
                id_pin, id_pin, id_pin,
                zero_val, succ_body, scrutinee_body,
            )
        return self._elim_body(
            id_pin, id_pin, id_pin,
            zero_val, succ_body, scrutinee_body,
        )

    def _build_nat_dispatch(self, arms_sorted, wild_body, wild_var, scrutinee, env, name_hint):
        """
        Build a nat/con dispatch using opcode 2.

        For a single arm: op2(zero_val, const2(wild_or_0), scrutinee)
        For multiple arms: op2(arm0_val, succ_law_1, scrutinee)
          where succ_law_1 = L(1, 0, op2(arm1_val, succ_law_2, N(1)))
          and N(1) inside each succ law is the predecessor (de Bruijn index 1).

        Each succ_law is lambda-lifted from its enclosing env: it captures
        self_ref_name and free outer locals as leading parameters, then takes
        the predecessor as its final parameter.  The outer call site partial-
        applies the lifted law with the captured values.  This is what allows
        arm[1+] bodies in a recursive function to reference self and outer
        lambda params (issue #1a).
        """
        const2_pin = P(self._CONST2_LAW)

        def remaining_bodies(start_idx: int) -> list:
            bs = [arms_sorted[i][1] for i in range(start_idx, len(arms_sorted))]
            if wild_body is not None:
                bs.append(wild_body)
            return bs

        def make_succ_law(idx: int, outer_env: Env) -> Any:
            """Build a succ law for arm[idx..], lambda-lifting from outer_env."""
            if outer_env.arity == 0:
                # Top-level dispatch: no outer locals to lift.  self_ref_name
                # resolves via globals at this level, so propagation suffices.
                pred_env = Env(globals=outer_env.globals, arity=1,
                               self_ref_name=outer_env.self_ref_name)
                body = dispatch(idx, N(1), pred_env)
                return P(L(1, 0, body))

            # In-law: collect captures across all bodies in this dispatch chain.
            bound_set: set = {wild_var} if wild_var is not None else set()
            free_set: set = set()
            for b in remaining_bodies(idx):
                self._collect_free(b, bound_set, outer_env, free_set)
            free_locals = [k for k in outer_env.locals if k in free_set]

            uses_self = bool(outer_env.self_ref_name) and any(
                self._body_uses_self_ref(b, outer_env) for b in remaining_bodies(idx)
            )

            # Build lifted_env layout: [self?][captures...][predecessor]
            lifted_env = Env(globals=outer_env.globals, arity=0)
            lifted_env.self_ref_name = ''
            if uses_self:
                lifted_env.arity += 1
                si = lifted_env.arity
                lifted_env.locals[outer_env.self_ref_name] = si
                short = outer_env.self_ref_name.split('.')[-1]
                lifted_env.locals[short] = si
            for fv in free_locals:
                lifted_env.arity += 1
                lifted_env.locals[fv] = lifted_env.arity
            lifted_env.arity += 1
            pred_idx = lifted_env.arity

            body = dispatch(idx, N(pred_idx), lifted_env)
            name_nat = encode_name(f'{name_hint}_succ_{idx}')
            lifted_law = P(L(lifted_env.arity, name_nat, body))

            # Partial-apply at outer_env's perspective.
            result = lifted_law
            if uses_self:
                result = bapp(result, N(0))
            for fv in free_locals:
                result = bapp(result, N(outer_env.locals[fv]))
            return result

        def dispatch(idx: int, scr: Any, cur_env: Env) -> Any:
            """Build op2 dispatch for arm[idx], scrutinee=scr, in cur_env."""
            tag, body_expr = arms_sorted[idx]
            zero_val = self._compile_expr(body_expr, cur_env, f'{name_hint}_{tag}')

            if idx + 1 < len(arms_sorted):
                # More named arms: succ law dispatches on predecessor
                succ = make_succ_law(idx + 1, cur_env)
            elif wild_body is not None:
                if cur_env.arity > 0:
                    # In-law wildcard: lambda-lift outer-local captures and self-ref
                    # via _make_pred_succ_law. PatWild gets a synthetic var name —
                    # it occupies the predecessor slot but is never referenced.
                    pred_name = wild_var if wild_var is not None else '__pat_wild__'
                    succ = self._make_pred_succ_law(wild_body, pred_name, cur_env, f'{name_hint}_wild')
                else:
                    wild_val = self._compile_expr(wild_body, cur_env, f'{name_hint}_wild')
                    succ = A(const2_pin, wild_val)
            else:
                # No wildcard: unreachable; return 0
                fallback = bquote(N(0)) if cur_env.arity > 0 else N(0)
                if cur_env.arity > 0:
                    succ = bapp(const2_pin, fallback)
                else:
                    succ = A(const2_pin, N(0))

            return self._make_op2_dispatch(zero_val, succ, scr, cur_env)

        if not arms_sorted:
            if wild_body is not None:
                return self._compile_expr(wild_body, env, name_hint)
            return N(0)

        # Outer level: arm[0] with the original scrutinee.
        tag0, body0 = arms_sorted[0]

        # When the smallest arm tag is positive, no named arm matches
        # scrutinee==0, so dispatch must route the wildcard there. Mirror
        # `_build_tag_chain`'s `first_tag > 0` handling: shift every tag
        # down by 1, recurse on the shifted arms with the predecessor as
        # the new scrutinee, and use the recursive result as the
        # succ-law for the outer op2. Without this, the all_nullary
        # path silently swaps the named-arm's body with the wildcard
        # body — the bug surfaced as D5 in AUDIT.md (4-level nested
        # match dropping outer-bound slot).
        if tag0 > 0:
            wild_val = (
                self._compile_expr(wild_body, env, f'{name_hint}_wild')
                if wild_body is not None
                else (bquote(N(0)) if env.arity > 0 else N(0))
            )
            shifted = [(t - 1, b) for t, b in arms_sorted]
            if env.arity == 0:
                pred_env = Env(globals=env.globals, arity=1,
                               self_ref_name=env.self_ref_name)
                inner = self._build_nat_dispatch(
                    shifted, wild_body, wild_var, N(1), pred_env,
                    f'{name_hint}_shifted',
                )
                succ = P(L(1, 0, inner))
                return self._make_op2_dispatch(wild_val, succ, scrutinee, env)
            # In-law: lambda-lift outer-local captures and self-ref into
            # the shifted-dispatch sub-law, parallel to `make_succ_law`.
            bound_set: set = {wild_var} if wild_var is not None else set()
            free_set: set = set()
            for _, b in shifted:
                self._collect_free(b, bound_set, env, free_set)
            if wild_body is not None:
                self._collect_free(wild_body, bound_set, env, free_set)
            free_locals = [k for k in env.locals if k in free_set]
            uses_self = bool(env.self_ref_name) and (
                any(self._body_uses_self_ref(b, env) for _, b in shifted)
                or (wild_body is not None
                    and self._body_uses_self_ref(wild_body, env))
            )
            lifted_env = Env(globals=env.globals, arity=0)
            lifted_env.self_ref_name = ''
            if uses_self:
                lifted_env.arity += 1
                si = lifted_env.arity
                lifted_env.locals[env.self_ref_name] = si
                short = env.self_ref_name.split('.')[-1]
                lifted_env.locals[short] = si
            for fv in free_locals:
                lifted_env.arity += 1
                lifted_env.locals[fv] = lifted_env.arity
            lifted_env.arity += 1
            pred_idx = lifted_env.arity
            inner = self._build_nat_dispatch(
                shifted, wild_body, wild_var, N(pred_idx), lifted_env,
                f'{name_hint}_shifted',
            )
            lifted_law = P(L(lifted_env.arity, 0, inner))
            succ = lifted_law
            if uses_self:
                succ = bapp(succ, N(0))
            for fv in free_locals:
                succ = bapp(succ, N(env.locals[fv]))
            return self._make_op2_dispatch(wild_val, succ, scrutinee, env)

        zero_val0 = self._compile_expr(body0, env, f'{name_hint}_{tag0}')

        if len(arms_sorted) == 1:
            # Single named arm + optional wildcard
            if wild_body is not None:
                if env.arity > 0:
                    # In-law: lambda-lift outer-local captures and self-ref. PatWild
                    # gets a synthetic var name in the predecessor slot.
                    pred_name = wild_var if wild_var is not None else '__pat_wild__'
                    succ = self._make_pred_succ_law(wild_body, pred_name, env, f'{name_hint}_wild')
                else:
                    wild_val = self._compile_expr(wild_body, env, f'{name_hint}_wild')
                    succ = A(const2_pin, wild_val)
            else:
                fallback = bquote(N(0)) if env.arity > 0 else N(0)
                succ = bapp(const2_pin, fallback) if env.arity > 0 else A(const2_pin, N(0))
            return self._make_op2_dispatch(zero_val0, succ, scrutinee, env)
        else:
            # Multiple arms: arm[1:] become succ laws that use the predecessor
            succ = make_succ_law(1, env)
            return self._make_op2_dispatch(zero_val0, succ, scrutinee, env)

    def _collapse_same_tag_arms(self, con_arms: list, loc=None) -> list:
        """Group `con_arms` by tag; rewrite each multi-arm tag into a single
        arm whose body is a synthesised nested `ExprMatch` on the
        distinguishing field.

        Each entry of `con_arms` is `(info, field_pats, body, original_pat)`.
        Returns a new list of the same shape with at most one entry per tag.

        Supported shape (the one used throughout `compiler/src/Compiler.gls`,
        introduced as a workaround for the historic miscompile):

          | Con literal_0 wildcard_1 ... wildcard_n → A
          | Con var_0     var_1      ... var_n      → B   (fallback)

        i.e. all arms for a given tag share the same field-position layout,
        exactly one position is a literal in the literal arms, every other
        position is a wildcard/variable, and the last arm has all-var fields.
        The rewrite extracts the distinguishing field as a fresh variable in
        the single output arm and matches on it.

        Anything else (literals in multiple positions, no var/wildcard
        fallback arm, etc.) is left as a tag duplicate so the caller's
        rejection path fires — fail-loud rather than silently misroute.
        """
        # Group by tag, preserving order.
        groups: dict = {}
        order: list = []
        for entry in con_arms:
            info = entry[0]
            if info.tag not in groups:
                groups[info.tag] = []
                order.append(info.tag)
            groups[info.tag].append(entry)

        out: list = []
        for tag in order:
            arms = groups[tag]
            if len(arms) == 1:
                out.append(arms[0])
                continue
            collapsed = self._try_collapse_tag_group(arms, loc)
            if collapsed is None:
                out.extend(arms)            # caller will reject as duplicate
            else:
                out.append(collapsed)
        return out

    def _try_collapse_tag_group(self, arms: list, loc=None):
        """See `_collapse_same_tag_arms`.  Returns the collapsed entry or
        None if the group's shape isn't representable by this pass."""
        # All arms for the same tag share the same constructor info and the
        # same field arity (the parser enforces field-count via `con_info`).
        info = arms[0][0]
        arity = info.arity
        if arity == 0:
            # Nullary constructor — should never have two arms (no fields to
            # disambiguate on); leave for the caller to reject.
            return None

        # Identify the "fallback" arm: the last one whose field patterns are
        # all PatWild or PatVar.  Earlier arms must each have exactly one
        # literal PatNat at the same field position, with wildcards/vars
        # everywhere else.
        def is_var_or_wild(p):
            return isinstance(p, (PatVar, PatWild))

        fallback_idx = None
        for i, (_info, fpats, _body, _pat) in enumerate(arms):
            if all(is_var_or_wild(p) for p in fpats):
                fallback_idx = i
        if fallback_idx is None:
            return None
        if fallback_idx != len(arms) - 1:
            # A subsequent arm with literals would be unreachable; the source
            # is suspect.  Don't try to rewrite.
            return None

        # Find the distinguishing field position from the literal arms.
        lit_position: int | None = None
        for entry in arms[:fallback_idx]:
            fpats = entry[1]
            nat_positions = [i for i, p in enumerate(fpats) if isinstance(p, PatNat)]
            other_positions = [i for i, p in enumerate(fpats)
                               if not is_var_or_wild(p) and not isinstance(p, PatNat)]
            if other_positions:
                return None             # PatTuple / PatCons / etc. — not handled
            if len(nat_positions) != 1:
                return None             # multi-literal arm — not handled
            pos = nat_positions[0]
            if lit_position is None:
                lit_position = pos
            elif lit_position != pos:
                return None             # literal moves between arms — not handled
        if lit_position is None:
            return None

        # Build the synthesised single arm.  Use the fallback arm's variable
        # binding for the distinguishing field if it has one (so its body
        # still type-checks); otherwise mint a fresh name.
        fb_fpats = arms[fallback_idx][1]
        fb_body = arms[fallback_idx][2]
        original_pat = arms[fallback_idx][3]
        fb_pat = fb_fpats[lit_position]
        if isinstance(fb_pat, PatVar):
            dispatch_var = fb_pat.name
        else:
            dispatch_var = f'_mkpair_dispatch_{id(arms[0]) & 0xFFFF}'

        # All field patterns in the new arm come from the fallback arm, but
        # with the distinguishing position rebound to `dispatch_var`.
        loc_for_synth = original_pat.loc
        new_fpats = []
        for i, p in enumerate(fb_fpats):
            if i == lit_position:
                new_fpats.append(PatVar(name=dispatch_var, loc=loc_for_synth))
            else:
                new_fpats.append(p)

        # Synthesised inner match arms: one per literal arm, plus a wildcard
        # fallback whose body is the original fallback arm's body.
        inner_arms: list = []
        for entry in arms[:fallback_idx]:
            fpats = entry[1]
            body = entry[2]
            lit = fpats[lit_position].value
            inner_arms.append((
                PatNat(value=lit, loc=loc_for_synth),
                None,
                body,
            ))
        inner_arms.append((
            PatWild(loc=loc_for_synth),
            None,
            fb_body,
        ))
        from bootstrap.ast import QualName
        dispatch_expr = ExprVar(
            name=QualName(parts=[dispatch_var], loc=loc_for_synth),
            loc=loc_for_synth,
        )
        new_body = ExprMatch(
            scrutinee=dispatch_expr,
            arms=inner_arms,
            loc=loc_for_synth,
        )
        # Build a fresh PatCon matching the original's constructor name.
        new_pat = PatCon(name=original_pat.name, args=new_fpats, loc=loc_for_synth)
        return (info, new_fpats, new_body, new_pat)

    def _compile_con_match(self, scrutinee: Any, arms: list, env: Env, name_hint: str, loc=None) -> Any:
        """
        Compile match on algebraic type constructors.

        The encoding:
        - Tagged value: (tag field1 field2 ...) where tag is a nat
        - Use opcode 2 on the tag to dispatch
        - Use opcode 1 (reflect) to extract fields from App nodes

        For the bootstrap, we handle:
        - Nullary constructors: scrutinee == tag (bare nat)
        - Unary constructors: scrutinee == A(tag, field)
        - Binary constructors: scrutinee == A(A(tag, field1), field2)

        We build a dispatch using opcode 2 (nat-iteration) on the extracted tag.
        The tag is extracted by "unpeeling" Apps with opcode 1 (reflect).
        """
        # Gather constructor info from arms
        con_arms = []
        wild_arm = None
        for pat, guard, body in arms:
            if isinstance(pat, PatCon):
                fq = str(pat.name)
                info = self.con_info.get(fq)
                if info is None:
                    raise CodegenError(
                        f'codegen: unknown constructor {fq!r}',
                        getattr(pat, 'loc', None) or loc,
                    )
                con_arms.append((info, pat.args, body, pat))
            elif isinstance(pat, (PatWild, PatVar)):
                wild_arm = (pat, body)

        if not con_arms:
            return self._compile_fallback_match(scrutinee, arms, env, name_hint, loc=loc)

        # Two arms that match the same constructor and differ only by literal
        # field patterns (`| MkPair 0 _ → A | MkPair n r → B`) used to silently
        # miscompile under the dispatch built below — both arms grouped under
        # the same tag, the dispatch had no mechanism to inspect field values,
        # and the first arm fired unconditionally.  Root cause of the Phase G3
        # 300s timeout on `parse_decl`.
        #
        # `_collapse_same_tag_arms` rewrites such groups into a single arm
        # whose body is a synthesised nested `ExprMatch` on the
        # distinguishing field.  After this pass each tag appears in exactly
        # one entry of `con_arms`, so the rest of `_compile_con_match` is
        # unaffected.  Patterns the collapse cannot represent (literals in
        # multiple field positions across a tag group, etc.) still fall
        # through to the duplicate-tag rejection below.
        con_arms = self._collapse_same_tag_arms(con_arms, loc)

        # The collapse handles the canonical extract-then-dispatch shape.
        # Anything we couldn't collapse — still two arms with the same tag —
        # remains a hard error rather than a silent miscompile.  AUDIT.md D9.
        seen_tags: dict = {}
        for entry in con_arms:
            info = entry[0]
            if info.tag in seen_tags:
                raise CodegenError(
                    f'codegen: two arms match the same constructor '
                    f'{info.fq_name!r} (tag {info.tag}), and the codegen '
                    f"couldn't combine them — the field patterns differ in "
                    f'a shape this pass does not yet handle (e.g. literals '
                    f'in multiple field positions). Workaround: extract the '
                    f'fields into variables in a single arm, then dispatch '
                    f'on them with a nested `match`. See '
                    f'`compiler/src/Compiler.gls::parse_lambda_params` for '
                    f'the canonical shape.',
                    loc,
                )
            seen_tags[info.tag] = info.fq_name

        # Strip the original-pattern element that `_collapse_same_tag_arms`
        # carried for diagnostic use; downstream consumers expect 3-tuples.
        con_arms = [(info, args, body) for info, args, body, _pat in con_arms]

        # Sort by tag
        con_arms.sort(key=lambda t: t[0].tag)
        max_tag = con_arms[-1][0].tag

        def extract_tag(val: Any) -> Any:
            """
            Extract the outermost nat tag from a tagged value.
            A tagged value is (tag f1 ... fN) = A(A(...A(tag, f1)..., fN)).
            The tag is at the spine root.
            Strategy: use opcode 1 to peel Apps until we hit a Nat.
            For simplicity in bootstrap, assume all constructors in the match
            have the same arity — if they differ, we do the full opcode 1 dance.
            """
            # Opcode 1 takes 6 arguments: (1 pin_f law_f app_f zero nat_pred val)
            # For tag extraction, we need to walk the App spine.
            # Simplified approach: for Bool/simple enums (nullary only), tag = value.
            # For constructors with fields, use opcode 1 to unpack.
            all_nullary = all(info.arity == 0 for info, _, _ in con_arms)
            if all_nullary:
                # Tag IS the value
                return val
            else:
                # Not yet supported: field extraction requires full opcode 1 chain
                # For now, return the value and hope it's nullary (deferred to next milestone)
                return val

        # Build the dispatch
        # For all-nullary: tag == value, use op2 to select branch
        # For mixed/unary: extract tag first, then dispatch

        all_nullary = all(info.arity == 0 for info, _, _ in con_arms)

        # When the explicit con_arms are all nullary but the matched type has
        # field-bearing sibling constructors (so the scrutinee can show up as
        # an App), `_build_nat_dispatch` alone is wrong: it builds an Elim
        # whose app-case is `id_pin`, which returns the App unchanged instead
        # of firing the wildcard.  Route through `_compile_adt_dispatch` in
        # that case so the App branch invokes the wildcard arm.  The fast
        # `_build_nat_dispatch` path is preserved for pure-nullary types
        # (Bool, fully-enumerated Tokens with no wildcard, etc.) where the
        # scrutinee is guaranteed to be a Nat tag.
        if all_nullary:
            wild_body = wild_arm[1] if wild_arm else None
            wild_var_con = wild_arm[0].name if (wild_arm and isinstance(wild_arm[0], PatVar)) else None
            type_has_field_sibling = False
            if wild_arm is not None:
                arm_type = next((info.type_name for info, _, _ in con_arms if info.type_name), '')
                if arm_type:
                    for ci in self.con_info.values():
                        if ci.type_name == arm_type and ci.arity > 0:
                            type_has_field_sibling = True
                            break
            if type_has_field_sibling:
                return self._compile_adt_dispatch(
                    scrutinee, con_arms, wild_arm, env, name_hint, loc=loc
                )
            tag_val = scrutinee
            arms_sorted = [(info.tag, body) for info, _, body in con_arms]
            return self._build_nat_dispatch(arms_sorted, wild_body, wild_var_con, tag_val, env, name_hint)
        else:
            # Constructor with fields: basic support
            # For a single-constructor type (like a record/singleton), just bind fields
            if len(con_arms) == 1:
                info, field_pats, body = con_arms[0]
                return self._compile_single_arm_field_bind(
                    scrutinee, info, field_pats, body, env, name_hint, wild_arm, loc=loc
                )
            else:
                return self._compile_adt_dispatch(scrutinee, con_arms, wild_arm, env, name_hint, loc=loc)

    def _compile_single_arm_field_bind(self, scrutinee, info, field_pats, body, env, name_hint,
                                      wild_arm=None, loc=None):
        """
        Bind field patterns of a constructor and compile the body.
        Uses _compile_adt_dispatch for single-constructor field extraction.
        wild_arm: the wildcard arm from the enclosing match, if any; passed through so
        non-matching constructors fall to the default instead of returning P(0).
        """
        if info.arity == 0:
            return self._compile_expr(body, env, name_hint)

        # Use a single-arm version of _compile_adt_dispatch, preserving wild_arm
        # so that constructors other than `info` dispatch to the wildcard body.
        single_arm = [(info, field_pats, body)]
        return self._compile_adt_dispatch(scrutinee, single_arm, wild_arm, env, name_hint, loc=loc)

    def _compile_adt_dispatch(self, scrutinee: Any, con_arms, wild_arm, env: Env, name_hint: str, loc=None) -> Any:
        """
        Compile a multi-constructor match where some constructors have fields.

        Uses Case_ (opcode 3) to dispatch on constructor type:
        - Nat 0: nullary constructor with tag 0
        - Nat k+1: nullary constructor with tag k+1 (via predecessor)
        - App(fun, arg): constructor with fields

        For unary constructors: fun=tag, arg=field.
        For binary constructors: fun=A(tag,field1), arg=field2; extract field1 by
        a nested Case_ on fun.
        """
        id_pin = P(self._ID_LAW)
        const2_pin = P(self._CONST2_LAW)

        # Separate nullary from field-bearing constructors
        nullary_arms = [(info, body) for info, pats, body in con_arms if info.arity == 0]
        field_arms   = [(info, pats, body) for info, pats, body in con_arms if info.arity > 0]
        wild_body    = wild_arm[1] if wild_arm else None
        wild_var_con = wild_arm[0].name if (wild_arm and isinstance(wild_arm[0], PatVar)) else None

        max_field_arity = max((info.arity for info, _, _ in field_arms), default=0)

        # --- Build z and m for nullary constructors ---
        nullary_nat_arms = sorted([(info.tag, body) for info, body in nullary_arms], key=lambda t: t[0])

        # z: fired when scrutinee is Nat 0 (nullary constructor with tag 0)
        z_arm = next((body for tag, body in nullary_nat_arms if tag == 0), None)
        if z_arm is not None:
            z_body = self._compile_expr(z_arm, env, f'{name_hint}_tag0')
        elif wild_body is not None:
            z_body = self._compile_expr(wild_body, env, f'{name_hint}_wild')
        else:
            z_body = body_nat(0, env.arity)

        # m: fired when scrutinee is Nat k+1 (nullary constructors with tag > 0)
        remaining_nullary = [(tag - 1, body) for tag, body in nullary_nat_arms if tag > 0]
        if remaining_nullary:
            # Build a succ law that dispatches on predecessor (= tag - 1).
            #
            # In an in-law context (env.arity > 0) the arm bodies and the
            # wildcard body may reference outer-lambda locals or the
            # enclosing function's self-ref.  Naively wrapping in
            # `P(L(1, ..., body))` would discard env.locals and fail to
            # compile any such reference (AUDIT.md A1).  Mirror the
            # capture-and-partial-apply pattern from `make_succ_law`
            # (~lines 1770-1816): collect free vars across all bodies in
            # the dispatch chain, build a lifted law of arity
            # `n_cap + 1` (captures plus predecessor), compile the inner
            # dispatch in the lifted env, then partial-apply the law to
            # env's bindings of the captures so the m_body slot receives
            # an arity-1 function on predecessor.
            if env.arity == 0:
                pred_env = Env(globals=env.globals, arity=1,
                               self_ref_name=env.self_ref_name)
                m_inner_body = self._build_nat_dispatch(
                    remaining_nullary, wild_body, wild_var_con, N(1), pred_env,
                    f'{name_hint}_tag_succ'
                )
                m_body = P(L(1, encode_name(f'{name_hint}_m'), m_inner_body))
            else:
                # Collect captures across remaining_nullary arm bodies and
                # the wildcard body.  Nullary constructors bind nothing, so
                # bound_set starts with only wild_var_con (the case3
                # wildcard's pattern var, if any).
                bound_set: set = {wild_var_con} if wild_var_con is not None else set()
                free_set: set = set()
                for _, b in remaining_nullary:
                    self._collect_free(b, bound_set, env, free_set)
                if wild_body is not None:
                    self._collect_free(wild_body, bound_set, env, free_set)
                free_locals = [k for k in env.locals if k in free_set]

                uses_self = bool(env.self_ref_name) and (
                    any(self._body_uses_self_ref(b, env) for _, b in remaining_nullary)
                    or (wild_body is not None and self._body_uses_self_ref(wild_body, env))
                )

                # Build lifted_env layout: [self?][captures...][predecessor]
                lifted_env = Env(globals=env.globals, arity=0)
                lifted_env.self_ref_name = ''
                if uses_self:
                    lifted_env.arity += 1
                    si = lifted_env.arity
                    lifted_env.locals[env.self_ref_name] = si
                    short = env.self_ref_name.split('.')[-1]
                    lifted_env.locals[short] = si
                for fv in free_locals:
                    lifted_env.arity += 1
                    lifted_env.locals[fv] = lifted_env.arity
                lifted_env.arity += 1
                pred_idx = lifted_env.arity

                m_inner_body = self._build_nat_dispatch(
                    remaining_nullary, wild_body, wild_var_con, N(pred_idx),
                    lifted_env, f'{name_hint}_tag_succ'
                )
                lifted_law = P(L(lifted_env.arity, encode_name(f'{name_hint}_m'), m_inner_body))

                # Partial-apply at env's perspective so the m slot is a
                # 1-arity function on predecessor.
                m_body = lifted_law
                if uses_self:
                    m_body = bapp(m_body, N(0))
                for fv in free_locals:
                    m_body = bapp(m_body, N(env.locals[fv]))
        elif wild_body is not None:
            wv = self._compile_expr(wild_body, env, f'{name_hint}_wild')
            m_body = A(const2_pin, wv) if env.arity == 0 else bapp(const2_pin, wv)
        else:
            m_body = A(const2_pin, body_nat(0, 0)) if env.arity == 0 else bapp(const2_pin, bquote(N(0)))

        # --- Build the app handler ---
        if not field_arms:
            # No explicit field-bearing arms.  When a wildcard arm exists, an
            # App scrutinee must fire it (otherwise `id_pin` would return the
            # App unchanged, which user code never expects).  Build a 2-arg
            # const-law over the wildcard body, lifting captures + self-ref
            # the same way `_build_field_arm_law` does.
            if wild_body is None:
                app_handler = id_pin
            else:
                app_handler = self._build_wild_app_handler(
                    wild_body, env, name_hint
                )
        else:
            app_handler = self._build_field_arm_law(field_arms, wild_body, wild_var_con, env, name_hint, loc=loc)

        # --- Assemble Case_ dispatch ---
        return self._make_reflect_dispatch(app_handler, z_body, m_body, scrutinee, env)

    def _build_wild_app_handler(self, wild_body, env: Env, name_hint: str) -> Any:
        """
        Build a 2-arg law that ignores its arguments and evaluates `wild_body`,
        for use as the App branch of an Elim dispatch when the match has no
        explicit field-bearing arms but does have a wildcard.

        Mirrors the capture-and-partial-apply pattern used in
        `_build_field_arm_law` so references to outer-lambda locals and the
        enclosing function's self-ref resolve correctly.
        """
        const2_pin = P(self._CONST2_LAW)

        if env.arity == 0:
            # Top-level: no locals or self-ref to lift.  const2_pin twice
            # over wild_body absorbs the (outer_fun, outer_arg) pair.
            wv = self._compile_expr(wild_body, env, f'{name_hint}_wild')
            return A(const2_pin, A(const2_pin, wv))

        # In-law: lift outer captures + self-ref into a (n_cap + 2)-arity
        # law that ignores its last two args (outer_fun, outer_arg).
        names: set = set()
        self._collect_all_names(wild_body, names)
        free_locals = [fv for fv in env.locals if fv in names]
        uses_self = bool(env.self_ref_name) and self._body_uses_self_ref(wild_body, env)

        handler_env = Env(globals=env.globals, arity=0)
        handler_env.self_ref_name = ''

        n_cap = 0
        if uses_self:
            n_cap += 1
            handler_env.arity = n_cap
            handler_env.locals[env.self_ref_name] = n_cap
            short = env.self_ref_name.split('.')[-1]
            handler_env.locals[short] = n_cap

        for fv in free_locals:
            n_cap += 1
            handler_env.arity = n_cap
            handler_env.locals[fv] = n_cap

        # Final two slots are the unused (outer_fun, outer_arg) pair.
        handler_env.arity = n_cap + 2

        wv = self._compile_expr(wild_body, handler_env, f'{name_hint}_wild')
        lifted = P(L(handler_env.arity, encode_name(f'{name_hint}_wild_app'), wv))

        # Partial-apply at env's perspective so the slot in the parent law is
        # a 2-arg function over (outer_fun, outer_arg).
        out = lifted
        if uses_self:
            out = bapp(out, N(0))
        for fv in free_locals:
            out = bapp(out, N(env.locals[fv]))
        return out

    def _build_field_arm_law(self, field_arms, wild_body, wild_var_con, env: Env, name_hint: str, loc=None) -> Any:
        """
        Build the App-handler law for Case_.

        The law receives (outer_fun, outer_arg) from Case_ when scrutinee is an App.
        - Unary constructors: outer_fun = tag (Nat), outer_arg = field
        - Binary constructors: outer_fun = A(tag, field1), outer_arg = field2

        We lambda-lift free variables from env so the law can reference them.
        """
        const2_pin = P(self._CONST2_LAW)

        # Find free variables in field arm bodies
        all_field_bodies = [body for _, _, body in field_arms]
        all_field_pat_names: set = set()
        for _, pats, _ in field_arms:
            for p in pats:
                if isinstance(p, PatVar):
                    all_field_pat_names.add(p.name)

        # Determine which env.locals are used in arm bodies (excluding field pat names).
        # Include wild_body so its free variables are captured into the handler law.
        combined_names: set = set()
        for b in all_field_bodies:
            self._collect_all_names(b, combined_names)
        if wild_body is not None:
            self._collect_all_names(wild_body, combined_names)
        free_locals = [fv for fv in env.locals
                       if fv in combined_names and fv not in all_field_pat_names]

        # Check if any body uses self-ref
        uses_self = False
        if env.self_ref_name:
            for b in all_field_bodies:
                if self._body_uses_self_ref(b, env):
                    uses_self = True
                    break

        max_arity = max(info.arity for info, _, _ in field_arms)

        # Build handler_env:
        # [self? (at 1)] + [free_locals...] + [outer_fun (n_cap+1)] + [outer_arg (n_cap+2)]
        handler_env = Env(globals=env.globals, arity=0)
        handler_env.self_ref_name = ''

        n_cap = 0
        if uses_self:
            n_cap += 1
            handler_env.arity = n_cap
            handler_env.locals[env.self_ref_name] = n_cap
            short = env.self_ref_name.split('.')[-1]
            handler_env.locals[short] = n_cap

        for fv in free_locals:
            n_cap += 1
            handler_env.arity = n_cap
            handler_env.locals[fv] = n_cap

        fun_idx = n_cap + 1
        arg_idx = n_cap + 2
        handler_env.arity = arg_idx

        if max_arity == 1:
            # Unary: outer_fun = tag (Nat), outer_arg = field
            field_sorted = sorted(field_arms, key=lambda t: t[0].tag)

            if len(field_sorted) == 1:
                # Single field arm: bind field to outer_arg and compile body.
                # When a wildcard is present, add a tag-check on outer_fun so
                # non-matching constructors (including binary ones whose outer_fun
                # is an App) correctly return the wild value.
                info, pats, body = field_sorted[0]
                arm_env = handler_env.child()
                if pats and isinstance(pats[0], PatVar):
                    arm_env.locals[pats[0].name] = arg_idx
                arm_body = self._compile_expr(body, arm_env, f'{name_hint}_{info.fq_name.split(".")[-1]}')
                if wild_body is not None:
                    wild_compiled = self._compile_expr(wild_body, handler_env, f'{name_hint}_wild')
                    if handler_env.arity > 0:
                        const_wild = bapp(const2_pin, wild_compiled)
                        const2_wild = bapp(const2_pin, const_wild)
                    else:
                        const_wild = A(const2_pin, wild_compiled)
                        const2_wild = A(const2_pin, const_wild)
                    if info.tag == 0:
                        # z=arm_body for Nat 0, m=wild for Nat k+1, a=const2_wild for App
                        handler_body = self._make_reflect_dispatch(
                            const2_wild, arm_body, const_wild, N(fun_idx), handler_env
                        )
                    else:
                        # Build succ chain for m arm so arm fires at Nat info.tag
                        n_cap = handler_env.arity
                        m_ext_env = Env(globals=handler_env.globals, arity=n_cap + 1,
                                        self_ref_name=handler_env.self_ref_name,
                                        locals=dict(handler_env.locals))
                        pred_ref = N(n_cap + 1)
                        m_inner = self._build_tag_chain(
                            [(info.tag - 1, arm_body)], wild_body, None,
                            pred_ref, m_ext_env, f'{name_hint}_tag_m'
                        )
                        m_succ = P(L(n_cap + 1, 0, m_inner))
                        m_body_val = m_succ
                        for i in range(1, n_cap + 1):
                            m_body_val = bapp(m_body_val, N(i))
                        handler_body = self._make_reflect_dispatch(
                            const2_wild, wild_compiled, m_body_val, N(fun_idx), handler_env
                        )
                else:
                    handler_body = arm_body
            else:
                # Multiple field arms: dispatch on outer_fun (tag)
                # Build per-arm precompiled bodies keyed by tag value
                tag_val_pairs = []
                for info, pats, body in field_sorted:
                    arm_env = handler_env.child()
                    if pats and isinstance(pats[0], PatVar):
                        arm_env.locals[pats[0].name] = arg_idx
                    bv = self._compile_expr(body, arm_env, f'{name_hint}_{info.fq_name.split(".")[-1]}')
                    tag_val_pairs.append((info.tag, bv))
                # Dispatch on outer_fun using a precompiled nat dispatch
                handler_body = self._build_tag_chain(
                    tag_val_pairs, wild_body, wild_var_con, N(fun_idx), handler_env, f'{name_hint}_tag'
                )

        elif max_arity == 2:
            # Binary: outer_fun = A(tag, field1), outer_arg = field2
            # Need inner Case_ on outer_fun to extract field1
            field_sorted = sorted(field_arms, key=lambda t: t[0].tag)

            # Inner handler env: captures (uses_self, free_locals, outer_arg=field2) + tag + field1
            inner_env = Env(globals=env.globals, arity=0)
            inner_env.self_ref_name = ''
            inner_n_cap = 0

            if uses_self:
                inner_n_cap += 1
                inner_env.arity = inner_n_cap
                inner_env.locals[env.self_ref_name] = inner_n_cap
                short = env.self_ref_name.split('.')[-1]
                inner_env.locals[short] = inner_n_cap

            for fv in free_locals:
                inner_n_cap += 1
                inner_env.arity = inner_n_cap
                inner_env.locals[fv] = inner_n_cap

            # outer_arg (field2) captured at inner_n_cap+1
            inner_n_cap += 1
            field2_inner_idx = inner_n_cap
            inner_env.arity = inner_n_cap

            # tag at inner_n_cap+1 (inner_fun is tag for unary part), field1 at inner_n_cap+2
            inner_tag_idx = inner_n_cap + 1
            field1_idx    = inner_n_cap + 2
            inner_env.arity = field1_idx

            # Compile each binary arm body in inner_env
            if len(field_sorted) == 1:
                info, pats, body = field_sorted[0]
                arm_env = inner_env.child()
                if len(pats) >= 1 and isinstance(pats[0], PatVar):
                    arm_env.locals[pats[0].name] = field1_idx
                if len(pats) >= 2 and isinstance(pats[1], PatVar):
                    arm_env.locals[pats[1].name] = field2_inner_idx
                arm_compiled = self._compile_expr(
                    body, arm_env, f'{name_hint}_{info.fq_name.split(".")[-1]}',
                )
                # When the surrounding match has a wildcard, dispatch on
                # `inner_tag` so non-matching constructors (e.g. another
                # 2-field App with a different tag) correctly fall through
                # to the wild body.  Without this check the inner handler
                # fires arm_compiled for every binary App regardless of tag
                # — the classic "wildcard arm drop" bug, but for binary
                # single-arm matches.  Symptom: `match e { | Foo _ _ → A |
                # _ → B }` returns A for any 2-field App, not just Foo.
                # Discovered when `cg_is_lam` matched EApp as if it were
                # ELam, breaking `cg_flatten_lam` for nested lambdas.
                if wild_body is not None:
                    inner_law_body = self._build_tag_chain(
                        [(info.tag, arm_compiled)], wild_body, wild_var_con,
                        N(inner_tag_idx), inner_env,
                        f'{name_hint}_inner_single_tag',
                    )
                else:
                    inner_law_body = arm_compiled
            else:
                tag_val_pairs = []
                for info, pats, body in field_sorted:
                    arm_env = inner_env.child()
                    if len(pats) >= 1 and isinstance(pats[0], PatVar):
                        arm_env.locals[pats[0].name] = field1_idx
                    if len(pats) >= 2 and isinstance(pats[1], PatVar):
                        arm_env.locals[pats[1].name] = field2_inner_idx
                    bv = self._compile_expr(body, arm_env, f'{name_hint}_{info.fq_name.split(".")[-1]}')
                    tag_val_pairs.append((info.tag, bv))
                inner_law_body = self._build_tag_chain(
                    tag_val_pairs, wild_body, wild_var_con, N(inner_tag_idx), inner_env, f'{name_hint}_inner_tag'
                )

            inner_law = P(L(field1_idx, encode_name(f'{name_hint}_inner'), inner_law_body))

            # Build outer handler body:
            # 1. Partially apply inner_law to: [self?] + [free_locals] + outer_arg
            inner_applied = inner_law
            if uses_self:
                inner_applied = bapp(inner_applied, N(1))
            for i, fv in enumerate(free_locals):
                fv_handler_idx = (2 if uses_self else 1) + i
                inner_applied = bapp(inner_applied, N(fv_handler_idx))
            inner_applied = bapp(inner_applied, N(arg_idx))

            # 2. Build Case_ on outer_fun (N(fun_idx)) with inner_applied as app handler.
            # For unary constructors (arity=1), outer_fun is a bare Nat (the tag), not an App.
            # The inner Case_ Nat zero fires when outer_fun=0; we use the unary arm body
            # with tag=0 (if any) instead of the default fallback.
            unary_tag0 = next(
                ((i, p, b) for i, p, b in field_arms if i.arity == 1 and i.tag == 0),
                None
            )
            if unary_tag0 is not None:
                u_info, u_pats, u_body = unary_tag0
                u_arm_env = handler_env.child()
                if u_pats and isinstance(u_pats[0], PatVar):
                    u_arm_env.locals[u_pats[0].name] = arg_idx
                z_body = self._compile_expr(
                    u_body, u_arm_env, f'{name_hint}_{u_info.fq_name.split(".")[-1]}'
                )
            else:
                z_body = body_nat(0, handler_env.arity)

            # Build m_body for unary arms with tag>0 (e.g. PPin tag=3).
            # outer_fun=N(tag) goes to the Nat m arm with pred=tag-1.
            # We lambda-lift handler_env so the arm bodies can reference outer_arg etc.
            unary_arms_gt0 = [(i, p, b) for i, p, b in field_arms
                              if i.arity == 1 and i.tag > 0]
            if unary_arms_gt0:
                n_cap = handler_env.arity
                m_ext_env = Env(globals=handler_env.globals, arity=n_cap + 1,
                                self_ref_name=handler_env.self_ref_name,
                                locals=dict(handler_env.locals))
                pred_ref_m = N(n_cap + 1)
                m_tag_val_pairs = []
                for m_info, m_pats, m_body_ast in unary_arms_gt0:
                    m_arm_env = m_ext_env.child()
                    if m_pats and isinstance(m_pats[0], PatVar):
                        m_arm_env.locals[m_pats[0].name] = arg_idx
                    m_arm_compiled = self._compile_expr(
                        m_body_ast, m_arm_env,
                        f'{name_hint}_{m_info.fq_name.split(".")[-1]}'
                    )
                    m_tag_val_pairs.append((m_info.tag - 1, m_arm_compiled))
                m_dispatch = self._build_tag_chain(
                    m_tag_val_pairs, wild_body, wild_var_con,
                    pred_ref_m, m_ext_env, f'{name_hint}_m_tag'
                )
                m_succ_law = P(L(n_cap + 1, 0, m_dispatch))
                m_body = m_succ_law
                for i in range(1, n_cap + 1):
                    m_body = bapp(m_body, N(i))
            else:
                m_body = (bapp(const2_pin, bquote(N(0))) if handler_env.arity > 0
                          else A(const2_pin, N(0)))

            handler_body = self._make_reflect_dispatch(
                inner_applied, z_body, m_body, N(fun_idx), handler_env
            )
        else:
            raise CodegenError(
                f'codegen: constructors with arity > 2 not yet supported in bootstrap match',
                loc,
            )

        handler_law = P(L(handler_env.arity, encode_name(f'{name_hint}_app'), handler_body))

        # Partially apply handler_law to captured values in outer env
        if env.arity == 0:
            result = handler_law
            if uses_self:
                result = A(result, N(0))
            for fv in free_locals:
                fv_val = env.globals.get(fv, N(0))
                result = A(result, fv_val)
        else:
            result = handler_law
            if uses_self:
                result = bapp(result, N(0))
            for fv in free_locals:
                result = bapp(result, N(env.locals[fv]))

        return result

    def _make_reflect_dispatch(self, app_handler: Any, z_body: Any, m_body: Any,
                                scrutinee: Any, env: Env) -> Any:
        """
        Build an ``Elim`` dispatch on scrutinee's constructor type via
        the BPLAN-named ``Elim`` op:

        (<BPLAN> ("Elim" id id app_handler z_body m_body scrutinee))

        p/l handlers are identity (unused when the scrutinee is App or Nat).
        """
        id_pin = P(self._ID_LAW)
        if env.arity == 0:
            return self._elim_app(
                id_pin, id_pin, app_handler,
                z_body, m_body, scrutinee,
            )
        return self._elim_body(
            id_pin, id_pin, app_handler,
            z_body, m_body, scrutinee,
        )

    def _build_tag_chain(self, tag_val_pairs: list, wild_body, wild_var,
                                         scrutinee: Any, env: Env, name_hint: str,
                                         wild_precompiled: Any = None) -> Any:
        """
        Build a Case_ dispatch on pre-compiled (tag, value) pairs.
        Like _build_nat_dispatch but tag_val_pairs are already-compiled PLAN values.

        wild_precompiled: optional pre-compiled PLAN value to use as the default
        (fallback) case when no arm matches. Takes precedence over wild_body.
        """
        const2_pin = P(self._CONST2_LAW)

        def _get_wild_val(e: Env) -> Any:
            """Resolve the wildcard/default value for the given env."""
            if wild_precompiled is not None:
                return wild_precompiled
            if wild_body is not None:
                return self._compile_expr(wild_body, e, name_hint + '_wild')
            return None

        if not tag_val_pairs:
            wv = _get_wild_val(env)
            if wv is not None:
                return wv
            return body_nat(0, env.arity)

        tag_val_pairs = sorted(tag_val_pairs, key=lambda t: t[0])

        def make_ext_env(base_env: Env) -> tuple:
            """Return (ext_env, pred_ref) with one extra slot for the predecessor nat."""
            n_cap = base_env.arity
            ext = Env(globals=base_env.globals, arity=n_cap + 1,
                      self_ref_name=base_env.self_ref_name,
                      locals=dict(base_env.locals))
            return ext, N(n_cap + 1)

        def partially_apply(law_val: Any, base_env: Env) -> Any:
            """bapp law_val to N(1)..N(base_env.arity) so the result needs one more arg."""
            result = law_val
            for i in range(1, base_env.arity + 1):
                result = bapp(result, N(i))
            return result

        def make_succ_compiled(idx: int) -> Any:
            # Lambda-lift env vars so pre-compiled arm bodies (which reference
            # env's de Bruijn indices) remain reachable inside the succ law.
            ext_env, pred_ref = make_ext_env(env)
            remaining = [(t - tag_val_pairs[idx][0] - 1, v) for t, v in tag_val_pairs[idx+1:]]
            if remaining:
                body = self._build_tag_chain(
                    remaining, wild_body, wild_var, pred_ref, ext_env, name_hint,
                    wild_precompiled=wild_precompiled
                )
            else:
                wv = _get_wild_val(ext_env)
                if wv is not None:
                    body = wv
                else:
                    body = body_nat(0, ext_env.arity)
            succ_law = P(L(ext_env.arity, 0, body))
            return partially_apply(succ_law, env)

        zero_val = tag_val_pairs[0][1]
        first_tag = tag_val_pairs[0][0]

        # Whenever first_tag > 0, the outer op2's zero branch must be wild
        # (no arm matches scrutinee=0); the chain of succ laws steps down
        # one tag at a time until reaching the first arm.  The single-arm
        # case below was already handling this; the multi-arm case
        # previously ignored first_tag and used tag_val_pairs[0][1] as
        # zero_val unconditionally, which silently mis-routes the dispatch.
        if first_tag > 0:
            wild_val = _get_wild_val(env)
            z_val = wild_val if wild_val is not None else body_nat(0, env.arity)
            ext_env, pred_ref = make_ext_env(env)
            shifted = [(t - 1, v) for t, v in tag_val_pairs]
            inner = self._build_tag_chain(
                shifted, wild_body, wild_var,
                pred_ref, ext_env, name_hint,
                wild_precompiled=wild_precompiled,
            )
            succ_law = P(L(ext_env.arity, 0, inner))
            succ = partially_apply(succ_law, env)
            return self._make_op2_dispatch(z_val, succ, scrutinee, env)

        if len(tag_val_pairs) == 1:
            wild_val = _get_wild_val(env)
            if wild_val is not None:
                const_wild = bapp(const2_pin, wild_val) if env.arity > 0 else A(const2_pin, wild_val)
            else:
                const_wild = bapp(const2_pin, bquote(N(0))) if env.arity > 0 else A(const2_pin, N(0))
            return self._make_op2_dispatch(zero_val, const_wild, scrutinee, env)

        succ = make_succ_compiled(0)
        return self._make_op2_dispatch(zero_val, succ, scrutinee, env)

    def _build_elim_app_dispatch(self, zero_val: Any, app_handler: Any,
                                    scrutinee: Any, env: Env) -> Any:
        """
        Build an ``Elim`` dispatch where the App branch uses
        ``app_handler``. ``z = zero_val`` (for Nat 0),
        ``a = app_handler``, ``m = const(0)`` (shouldn't fire),
        ``p/l = id``.
        """
        id_pin = P(self._ID_LAW)
        const2_pin = P(self._CONST2_LAW)
        m_body = bapp(const2_pin, bquote(N(0))) if env.arity > 0 else A(const2_pin, N(0))
        if env.arity == 0:
            return self._elim_app(
                id_pin, id_pin, app_handler,
                zero_val, m_body, scrutinee,
            )
        return self._elim_body(
            id_pin, id_pin, app_handler,
            zero_val, m_body, scrutinee,
        )

    def _compile_fallback_match(self, scrutinee: Any, arms: list, env: Env, name_hint: str, loc=None) -> Any:
        """Match with only wildcard/variable patterns — just use the first arm's body."""
        if not arms:
            raise CodegenError('codegen: empty match', loc)
        pat, _, body = arms[0]
        arm_env = env.child()
        if isinstance(pat, PatVar):
            if env.arity > 0:
                # Bind pat.name to scrutinee via local let-binding
                new_idx = env.arity + 1
                arm_env.locals[pat.name] = new_idx
                arm_env.arity = new_idx
                body_val = self._compile_expr(body, arm_env, name_hint)
                return blet(scrutinee, body_val)
            else:
                arm_env.globals[pat.name] = scrutinee
        return self._compile_expr(body, arm_env, name_hint)

    # -----------------------------------------------------------------------
    # Self-reference and free-variable helpers
    # -----------------------------------------------------------------------

    def _body_uses_self_ref(self, expr: Any, env: Env) -> bool:
        """Return True if expr references env.self_ref_name."""
        if not env.self_ref_name:
            return False
        names: set = set()
        self._collect_all_names(expr, names)
        fq = env.self_ref_name
        short = fq.split('.')[-1]
        return fq in names or short in names

    def _collect_all_names(self, expr: Any, names: set) -> None:
        """Collect all ExprVar names referenced in expr, and the dictionary
        parameters its uses read implicitly (`_implicit_names`)."""
        if isinstance(expr, ExprVar):
            if not self._reads_by_evidence(expr):
                names.add(str(expr.name))
            names.update(self._implicit_names(expr))
        elif isinstance(expr, ExprDictArg):
            names.update(self._implicit_names(expr))
        elif isinstance(expr, ExprApp):
            self._collect_all_names(expr.fun, names)
            self._collect_all_names(expr.arg, names)
        elif isinstance(expr, ExprLam):
            self._collect_all_names(expr.body, names)
        elif isinstance(expr, ExprIf):
            self._collect_all_names(expr.cond, names)
            self._collect_all_names(expr.then_, names)
            self._collect_all_names(expr.else_, names)
        elif isinstance(expr, ExprMatch):
            self._collect_all_names(expr.scrutinee, names)
            for _, _, body in expr.arms:
                self._collect_all_names(body, names)
        elif isinstance(expr, ExprLet):
            self._collect_all_names(expr.rhs, names)
            self._collect_all_names(expr.body, names)
        elif isinstance(expr, ExprAnn):
            self._collect_all_names(expr.expr, names)
        elif isinstance(expr, ExprOp):
            self._collect_all_names(expr.lhs, names)
            self._collect_all_names(expr.rhs, names)
        elif isinstance(expr, ExprFix):
            self._collect_all_names(expr.lam.body, names)
        elif isinstance(expr, ExprHandle):
            self._collect_all_names(expr.comp, names)
            for arm in expr.arms:
                if isinstance(arm, HandlerReturn):
                    self._collect_all_names(arm.body, names)
                elif isinstance(arm, HandlerOp):
                    self._collect_all_names(arm.body, names)
        elif isinstance(expr, ExprDo):
            self._collect_all_names(expr.rhs, names)
            self._collect_all_names(expr.body, names)

    def _make_pred_succ_law(self, wild_body_expr: Any, wild_var: str, env: Env, name_hint: str) -> Any:
        """
        Build a 1-arg succ function that binds wild_var to the predecessor.

        Lambda-lifts free variables from env.locals and self_ref_name into the
        law so all captured values are in scope when Case_ calls the succ function.

        Returns an expression (in env's context) that, when applied to the
        predecessor, evaluates wild_body_expr with wild_var=predecessor.
        """
        # Collect free locals (names in env.locals referenced by wild_body_expr,
        # excluding wild_var which will be bound to the predecessor).
        free_locals = self._free_vars(wild_body_expr, {wild_var}, env)
        uses_self = self._body_uses_self_ref(wild_body_expr, env)

        # Build the lifted law's environment.
        # Param order: [self (if used)] + [free_locals...] + [wild_var (predecessor)]
        lifted_env = Env(globals=env.globals, arity=0)
        lifted_env.self_ref_name = ''  # no self-ref in lifted law; it's a different law

        if uses_self:
            # Bind self_ref_name as a local param so the body can call it
            lifted_env.arity += 1
            self_idx = lifted_env.arity
            lifted_env.locals[env.self_ref_name] = self_idx
            short = env.self_ref_name.split('.')[-1]
            lifted_env.locals[short] = self_idx

        for fv in free_locals:
            lifted_env.arity += 1
            lifted_env.locals[fv] = lifted_env.arity

        lifted_env.arity += 1
        lifted_env.locals[wild_var] = lifted_env.arity  # predecessor is last param

        # Compile the wildcard body in the lifted environment.
        body_val = self._compile_expr(wild_body_expr, lifted_env, name_hint + '_pred')
        lifted_law = P(L(lifted_env.arity, encode_name(name_hint + '_succ'), body_val))

        # Partially apply lifted_law to captured values in the outer env.
        if env.arity == 0:
            result = lifted_law
            if uses_self:
                result = A(result, N(0))
            for fv in free_locals:
                fv_val = env.globals.get(fv, env.globals.get(
                    f'{env.self_ref_name.rsplit(".", 1)[0]}.{fv}' if '.' in env.self_ref_name else fv,
                    N(0)
                ))
                result = A(result, fv_val)
        else:
            result = lifted_law
            if uses_self:
                result = bapp(result, N(0))
            for fv in free_locals:
                result = bapp(result, N(env.locals[fv]))

        return result

    # -----------------------------------------------------------------------
    # Local let expressions
    # -----------------------------------------------------------------------

    def _compile_local_let(self, expr: ExprLet, env: Env, name_hint: str) -> Any:
        """
        Compile a local let binding.

        Three cases:

        - **Top-level (`env.arity == 0`).** Inline as a global binding
          so the body can reference it; no PLAN-level let form needed.
        - **In a law body, at the body root (`env.top_of_law`).** Emit
          the PLAN let form `A(A(N(1), rhs), body)`. Reaver's `lawExp`
          parser recognises this shape only at the law's body root,
          between the sig and the final body form.
        - **In a law body, nested inside an expression** (e.g. the
          body of a match arm). Lambda-lift: `let x = rhs in body`
          becomes `App(Pin(SubLaw), captures…, rhs)` where `SubLaw`
          is a fresh law over `[captures…, x]` whose body is `body`.
          This avoids emitting a `(1 …)` form anywhere Reaver's text
          parser would refuse it (AUDIT.md D8). The capture pattern
          mirrors `_build_field_arm_law` and `_make_pred_succ_law`.
        """
        pat = expr.pattern
        pat_name = self._pat_var_name(pat)

        rhs_val = self._compile_expr(expr.rhs, env, pat_name)

        if env.arity == 0:
            # Top-level: inline the binding as a global so body can reference it
            body_env = env.child()
            body_env.globals[pat_name] = rhs_val
            return self._compile_expr(expr.body, body_env, name_hint)

        if env.top_of_law:
            # Law body root: native PLAN let form. judge processes
            # A(A(N(1), rhs), body) by evaluating rhs, binding it to
            # the NEXT slot, then evaluating body. Preserve top_of_law
            # through the body recursion so a chain of top-level lets
            # all use this fast path.
            body_env = env.child()
            new_idx = env.arity + 1
            body_env.locals[pat_name] = new_idx
            body_env.arity = new_idx
            body_env.top_of_law = True
            body_val = self._compile_expr(expr.body, body_env, name_hint)
            return blet(rhs_val, body_val)

        # Nested let: lambda-lift the body into a sub-law that takes
        # captures + the let-bound name as parameters.
        bound = {pat_name}
        free_set: set = set()
        self._collect_free(expr.body, bound, env, free_set)
        free_locals = [k for k in env.locals if k in free_set]
        uses_self = bool(env.self_ref_name) and self._body_uses_self_ref(expr.body, env)

        # Sub-law env layout: [self?][captures…][pat_name]
        sub_env = Env(globals=env.globals, arity=0)
        sub_env.self_ref_name = ''
        sub_env.top_of_law = True

        n_cap = 0
        if uses_self:
            n_cap += 1
            sub_env.arity = n_cap
            sub_env.locals[env.self_ref_name] = n_cap
            short = env.self_ref_name.split('.')[-1]
            sub_env.locals[short] = n_cap
        for fv in free_locals:
            n_cap += 1
            sub_env.arity = n_cap
            sub_env.locals[fv] = n_cap
        n_cap += 1
        sub_env.arity = n_cap
        sub_env.locals[pat_name] = n_cap

        body_val = self._compile_expr(expr.body, sub_env, name_hint)
        sub_law = L(n_cap, encode_name(pat_name) if pat_name else 0, body_val)

        # Apply: Pin(SubLaw) self? captures… rhs.
        # Pin keeps it from being forced before saturation by `kal`.
        result = P(sub_law)
        if uses_self:
            result = bapp(result, N(0))
        for fv in free_locals:
            result = bapp(result, N(env.locals[fv]))
        result = bapp(result, rhs_val)
        return result

    # -----------------------------------------------------------------------
    # Programmer pins
    # -----------------------------------------------------------------------

    def _compile_expr_pin(self, expr: ExprPin, env: Env, name_hint: str) -> Any:
        """Compile @name = rhs  body.

        Programmer pins are erased into the body's globals — the body
        is at the same syntactic position as the pin form, so preserve
        `top_of_law` so a subsequent let-chain in the body still gets
        the native `(1 rhs body)` form.
        """
        rhs_val = self._compile_expr(expr.rhs, env, expr.name)
        pinned = P(rhs_val) if not is_pin(rhs_val) else rhs_val

        body_env = env.child()
        body_env.globals[expr.name] = pinned
        body_env.top_of_law = env.top_of_law
        return self._compile_expr(expr.body, body_env, name_hint)

    # -----------------------------------------------------------------------
    # Operators
    # -----------------------------------------------------------------------

    def _compile_op(self, expr: ExprOp, env: Env, name_hint: str) -> Any:
        """Compile a binary operator expression."""
        op = expr.op
        lhs = self._compile_expr(expr.lhs, env)
        rhs = self._compile_expr(expr.rhs, env)

        # Look up operator implementation from globals
        op_map = {
            '+': 'Core.Nat.add',
            '-': 'Core.Nat.sub',
            '*': 'Core.Nat.mul',
            '/': 'Core.Nat.div',
            '%': 'Core.Nat.mod',
            '≤': 'Core.Nat.lte',
            '≥': 'Core.Nat.gte',
            '<': 'Core.Nat.lt',
            '>': 'Core.Nat.gt',
            '≠': 'Core.Nat.neq',
            '·': 'Core.List.append',
            '⊕': 'Core.Nat.xor',
        }
        fn_name = op_map.get(op)
        if fn_name and fn_name in env.globals:
            fn_val = env.globals[fn_name]
            if env.arity == 0:
                return A(A(fn_val, lhs), rhs)
            else:
                fn_pin = P(fn_val) if not is_pin(fn_val) else fn_val
                return bapp(bapp(fn_pin, lhs), rhs)

        # Fallback: leave as App (useful for testing)
        if env.arity == 0:
            return A(A(N(0), lhs), rhs)
        else:
            return bapp(N(0), lhs, rhs)

    def _compile_unary(self, expr: ExprUnary, env: Env, name_hint: str) -> Any:
        """Compile a unary operator."""
        operand = self._compile_expr(expr.operand, env)
        if expr.op == '-':
            # Negation: not defined for Nat; return 0 as placeholder.
            # Body context uses the quote form `A(N(0), N(0))` (literal 0)
            # rather than `P(N(0))` (Pin opcode pin) — the latter triggers
            # un-dispatchable `op 0` on saturation under Reaver. See
            # `body_nat`.
            return N(0) if env.arity == 0 else bquote(N(0))
        if expr.op == '¬':
            # Boolean not: if x then False else True
            # Use the same Case_ dispatch helper (opcode 3, 6 args).
            false_val = N(0) if env.arity == 0 else bquote(N(0))
            true_val = N(1) if (env.arity == 0 or 1 > env.arity) else bquote(N(1))
            succ_fn = self._make_const_law(N(0), name_hint + '_not_succ') \
                if env.arity == 0 \
                else self._make_const_law_body(bquote(N(0)), env, name_hint + '_not_succ')
            return self._make_op2_dispatch(true_val, succ_fn, operand, env)
        return operand

    def _is_tuple_match(self, arms) -> bool:
        for pat, _, _ in arms:
            if isinstance(pat, PatTuple):
                return True
        return False

    def _compile_tuple_match(self, scrutinee, arms, env, name_hint, loc=None):
        """Compile match on tuple patterns.

        Tuples are encoded as A(A(0, a), b) — a binary tagged value with tag 0.
        PatTuple([p0, p1]) is treated as a binary constructor with tag=0.
        """
        pair_info = ConInfo(tag=0, arity=2, fq_name='__Pair__')
        con_arms = []
        wild_arm = None
        for pat, guard, body in arms:
            if isinstance(pat, PatTuple):
                if len(pat.pats) != 2:
                    raise CodegenError(
                        f'codegen: only 2-tuples supported in bootstrap, got {len(pat.pats)}-tuple',
                        getattr(pat, 'loc', None) or loc,
                    )
                con_arms.append((pair_info, list(pat.pats), body))
            elif isinstance(pat, (PatWild, PatVar)):
                wild_arm = (pat, body)
        if not con_arms:
            return self._compile_fallback_match(scrutinee, arms, env, name_hint, loc=loc)
        return self._compile_adt_dispatch(scrutinee, con_arms, wild_arm, env, name_hint, loc=loc)

    # -----------------------------------------------------------------------
    # Tuples
    # -----------------------------------------------------------------------

    def _compile_tuple(self, expr: ExprTuple, env: Env, name_hint: str) -> Any:
        """Compile a 2-tuple as A(A(0, a), b) — tag-0 binary tagged value."""
        elems = [self._compile_expr(e, env) for e in expr.elems]
        if not elems:
            return self._compile_nat_literal(0, env)
        # Build left-to-right App chain starting with the tag (0)
        if env.arity == 0:
            result = N(0)
            for e in elems:
                result = A(result, e)
        else:
            # In a law body: tag 0 must be quoted (A(N(0), N(0))) to avoid
            # de Bruijn collision, then fields are bapp'd on.
            result = bquote(N(0))  # quote(0) = literal 0
            for e in elems:
                result = bapp(result, e)
        return result

    # -----------------------------------------------------------------------
    # Fix (anonymous recursion)
    # -----------------------------------------------------------------------

    def _compile_fix(self, expr: ExprFix, env: Env, name_hint: str) -> Any:
        """Compile fix λ self args → body (anonymous recursion)."""
        lam = expr.lam
        params = self._flatten_params(lam)
        body_expr = self._lambda_body(lam)

        if not params:
            raise CodegenError(
                'codegen: fix requires at least one parameter (self-reference)',
                getattr(expr, 'loc', None),
            )

        # First param is the self-reference name; remaining are user-visible arguments.
        self_name = self._pat_var_name(params[0])
        user_params = params[1:]

        # Build body env: self → N(0) via self_ref_name; user params → N(1), N(2), ...
        body_env = Env(globals=env.globals, arity=0, self_ref_name=self_name)
        for pat in user_params:
            pn = self._pat_var_name(pat)
            body_env = body_env.bind_param(pn)

        self._seal_self(body_env)
        body_val = self._compile_expr(body_expr, body_env)
        name_nat = encode_name(name_hint) if name_hint else 0
        law = L(len(user_params), name_nat, body_val)

        if env.arity == 0:
            return law
        else:
            return P(law)


    # -----------------------------------------------------------------------
    # Effect handlers (M10.2): ExprHandle and ExprDo
    # -----------------------------------------------------------------------

    def _compile_handle(self, expr: ExprHandle, env: Env, name_hint: str) -> Any:
        """
        Compile: handle comp { | return x → body_r | op args k → body_op }

        Produces a CPS value: λ(dp, ko_open) → comp(dispatch(dp), compose_open(ko_open, ret_fn))

        dispatch_fn has arity n_cap+4: [caps] + [dp] + [tag] + [arg] + [k_open]
        Applying dp partially gives a 3-arg dispatch function.
        compose_open(ko_open, ret_fn) gives (dispatch', x) → ko_open(dispatch', ret_fn(x)).

        To run the resulting CPS value, apply it to (null_dispatch, id_open):
          handle_cps(null_dispatch, id_open) → raw value
        Or use the `run` builtin.
        """
        # Collect free variables from all sub-expressions
        all_free: set = set()
        self._collect_free(expr.comp, set(), env, all_free)

        return_arm = next((a for a in expr.arms if isinstance(a, HandlerReturn)), None)
        op_arms    = [a for a in expr.arms if isinstance(a, HandlerOp)]

        if return_arm:
            pat_binds = self._pat_binds(return_arm.pattern)
            self._collect_free(return_arm.body, pat_binds, env, all_free)
        for arm in op_arms:
            arm_bound: set = {arm.resume}
            for p in arm.arg_pats:
                arm_bound |= self._pat_binds(p)
            self._collect_free(arm.body, arm_bound, env, all_free)

        free_locals = [k for k in env.locals if k in all_free]
        n_cap = len(free_locals)

        # CPS handle law: L(n_cap + 2, name, body)
        # Layout: [cap_1..cap_n_cap] + [dp] + [ko]
        cps_env = Env(globals=env.globals, arity=n_cap + 2,
                      self_ref_name=env.self_ref_name)
        for i, fv in enumerate(free_locals, 1):
            cps_env.locals[fv] = i
        dp_idx = n_cap + 1
        ko_idx = n_cap + 2

        # Compile comp, dispatch, return in cps_env
        comp_val    = self._compile_expr(expr.comp, cps_env, name_hint + '_comp')
        dispatch_fn = self._compile_dispatch_fn(op_arms, cps_env, name_hint)
        return_fn   = self._compile_return_fn(return_arm, cps_env, name_hint)

        # dispatch(dp): apply dp as first arg to dispatch_fn
        dispatch_applied = bapp(dispatch_fn, N(dp_idx))

        # composed_k_open = compose_open(ko_open, return_fn)
        # = (dispatch', x) → ko_open(dispatch', return_fn(x))
        composed_k_open = bapp(bapp(P(self._COMPOSE_OPEN), N(ko_idx)), return_fn)

        # CPS body: comp(dispatch(dp), composed_k_open)
        cps_body = bapp(bapp(comp_val, dispatch_applied), composed_k_open)
        cps_law  = L(n_cap + 2, encode_name(f'{name_hint}_handle'), cps_body)

        # Partially apply to captures from outer env
        if env.arity == 0:
            result = cps_law
            for fv in free_locals:
                result = A(result, env.globals.get(fv, N(0)))
        else:
            result = P(cps_law)
            for fv in free_locals:
                result = bapp(result, N(env.locals[fv]))
        return result

    def _collect_free_for_handler(self, bodies: list, arm_bounds: list, env: Env) -> list:
        """
        Collect free variables (in env.locals) used by handler arm bodies,
        excluding the arm-specific bound names.
        Returns a list in env.locals key order.
        """
        combined: set = set()
        for body, bound in zip(bodies, arm_bounds):
            self._collect_free(body, bound, env, combined)
        return [k for k in env.locals if k in combined]

    # Virtual de Bruijn index for resume during arm body compilation.
    # Substituted with the real resume expression before embedding in the law body.
    _RESUME_VIRTUAL_IDX = 9999999

    def _compile_dispatch_fn(self, op_arms: list, env: Env, name_hint: str) -> Any:
        """
        Build the handler dispatch law: L(n_cap+4, name, body)
        Law args: [cap_1..cap_n_cap] + [dispatch_parent] + [op_tag] + [op_arg] + [k_open]

        Open-continuation protocol (M13.3): k_open is 2-arg (dispatch, value).
        For deep arms: resume = k_open(dispatch_current) — handler reinstalled.
        For once arms: resume = k_open(dispatch_parent) — handler discharged.

        Dispatches on op_tag via nat ladder; each arm binds op_arg and resume.
        Unhandled tags forward to dispatch_parent(op_tag, op_arg, k_open).
        Free outer locals are lambda-lifted as leading parameters.
        """
        if not op_arms:
            # No op arms: pure forwarder — dispatch_parent(tag, arg, k_open_forwarded)
            # Wrap k_open with forward_k to preserve this handler layer.
            # dispatch_fn_base = N(0) (self-ref, no captures)
            # k_open_forwarded = forward_k(k_open, N(0), dispatch', v)
            k_fwd = bapp(bapp(P(self._FORWARD_K), N(4)), N(0))
            return P(L(4, encode_name(f'{name_hint}_dispatch'),
                       bapp(bapp(bapp(N(1), N(2)), N(3)), k_fwd)))

        # Collect free vars from all arm bodies (excluding arm-specific names)
        all_bodies = []
        all_bounds = []
        for arm in op_arms:
            arm_bound: set = {arm.resume}
            for p in arm.arg_pats:
                arm_bound |= self._pat_binds(p)
            all_bodies.append(arm.body)
            all_bounds.append(arm_bound)

        free_locals = self._collect_free_for_handler(all_bodies, all_bounds, env)
        n_cap = len(free_locals)

        # Build dispatch_env: [caps...] + [dispatch_parent] + [op_tag] + [op_arg] + [k_open]
        dispatch_env = Env(globals=env.globals, arity=n_cap + 4,
                           self_ref_name=env.self_ref_name)
        for i, fv in enumerate(free_locals, 1):
            dispatch_env.locals[fv] = i
        dp_idx     = n_cap + 1
        op_tag_idx = n_cap + 2
        op_arg_idx = n_cap + 3
        k_idx      = n_cap + 4

        # Build dispatch_fn_base: self-ref applied to captures but NOT dp.
        # This is the dispatch function that takes dp as its next argument.
        # Used by forward_k to thread the correct parent dispatch through
        # nested handler layers.
        dispatch_fn_base = N(0)
        for i in range(1, n_cap + 1):
            dispatch_fn_base = bapp(dispatch_fn_base, N(i))

        # dispatch_current = dispatch_fn_base(dp) — full dispatch for deep arms.
        dispatch_current = bapp(dispatch_fn_base, N(dp_idx))

        # Build forwarding default: wrap k_open so nested handlers are preserved.
        # forward_k(k_open, dispatch_fn_base, dispatch', v) = k_open(dispatch_fn_base(dispatch'), v)
        # The parent dispatch applies its own dispatch' to k_open_forwarded,
        # which reinstalls this handler with dispatch' as the new parent.
        k_open_forwarded = bapp(bapp(P(self._FORWARD_K), N(k_idx)), dispatch_fn_base)
        forward_body = bapp(bapp(bapp(N(dp_idx), N(op_tag_idx)), N(op_arg_idx)), k_open_forwarded)

        # Compile each arm's body in arm_env.
        # Resume is compiled at a virtual index, then substituted with the
        # appropriate open-continuation application (deep or shallow).
        tag_val_pairs = []
        for arm in op_arms:
            tag = self._lookup_op_tag(arm.op_name, getattr(arm, 'loc', None))
            arm_env = dispatch_env.child()
            for p in arm.arg_pats:
                pn = self._pat_var_name(p)
                if pn not in ('_wild', '_pat', '__'):
                    arm_env.locals[pn] = op_arg_idx
            arm_env.locals[arm.resume] = self._RESUME_VIRTUAL_IDX
            body_val = self._compile_expr(arm.body, arm_env, f'{name_hint}_op{tag}')

            # Substitute virtual resume with actual open-continuation application.
            if arm.once:
                # Shallow: resume = k_open(dispatch_parent) — handler discharged
                resume_expr = bapp(N(k_idx), N(dp_idx))
            else:
                # Deep: resume = k_open(dispatch_current) — handler reinstalled
                resume_expr = bapp(N(k_idx), dispatch_current)
            body_val = _target.current().subst(body_val, self._RESUME_VIRTUAL_IDX, resume_expr)
            tag_val_pairs.append((tag, body_val))

        tag_val_pairs.sort(key=lambda t: t[0])

        dispatch_body = self._build_tag_chain(
            tag_val_pairs, None, None,
            N(op_tag_idx), dispatch_env, f'{name_hint}_dispatch',
            wild_precompiled=forward_body
        )

        dispatch_law = P(L(n_cap + 4, encode_name(f'{name_hint}_dispatch'), dispatch_body))

        # Partially apply to free_locals in outer env (NOT to dispatch_parent)
        if env.arity == 0:
            result = dispatch_law
            for fv in free_locals:
                result = A(result, env.globals.get(fv, N(0)))
        else:
            result = dispatch_law
            for fv in free_locals:
                result = bapp(result, N(env.locals[fv]))
        return result

    def _compile_return_fn(self, return_arm: Any, env: Env, name_hint: str) -> Any:
        """
        Build the return handler: L(n_cap+1, name, body) where the last param
        is the pure return value bound by the return pattern.
        """
        if return_arm is None:
            return P(self._ID_LAW)  # identity by default

        pat_names = self._pat_binds(return_arm.pattern)
        free_locals = self._collect_free_for_handler(
            [return_arm.body], [pat_names], env
        )
        n_cap = len(free_locals)

        return_env = Env(globals=env.globals, arity=n_cap + 1,
                         self_ref_name=env.self_ref_name)
        for i, fv in enumerate(free_locals, 1):
            return_env.locals[fv] = i
        val_idx = n_cap + 1
        # Bind return pattern variable (simple PatVar or PatWild only)
        pat_name = self._pat_var_name(return_arm.pattern)
        if pat_name not in ('_wild', '_pat'):
            return_env.locals[pat_name] = val_idx

        body_val = self._compile_expr(return_arm.body, return_env, f'{name_hint}_return')
        return_law = P(L(n_cap + 1, encode_name(f'{name_hint}_return'), body_val))

        if env.arity == 0:
            result = return_law
            for fv in free_locals:
                result = A(result, env.globals.get(fv, N(0)))
        else:
            result = return_law
            for fv in free_locals:
                result = bapp(result, N(env.locals[fv]))
        return result

    def _lookup_op_tag(self, op_name: str, loc=None) -> int:
        """Look up the CPS tag for an effect operation by name."""
        if op_name in self.effect_op_tags:
            return self.effect_op_tags[op_name]
        for k, v in self.effect_op_tags.items():
            if k.endswith('.' + op_name):
                return v
        raise CodegenError(f'codegen: unknown effect operation {op_name!r}', loc)

    def _compile_do(self, expr: ExprDo, env: Env, name_hint: str) -> Any:
        """
        Compile: x ← rhs_comp; body_expr   (effectful bind)

        Result is a CPS computation value (a 2-arg function taking dispatch and k_open).
        Encoding: λ dispatch k_open_outer → rhs dispatch (inner_cont_open caps k_open_outer)

        Open-continuation protocol (M13.3): continuations are 2-arg (dispatch, value).
        The inner continuation is NOT applied with dispatch — it remains "open" so
        the dispatch function can choose deep (current dispatch) or shallow (parent
        dispatch) when handling an operation.

        Outer law (arity = n_cap+2):
          [caps...] + [dispatch] + [k_open_outer]
          body = rhs_val dispatch (inner_cont_open caps k_open_outer)

        Inner continuation law (arity = n_cap+3):
          [caps...] + [k_open_outer] + [dispatch] + [x]
          body = body_comp dispatch k_open_outer  (with x bound)

        Partial application: inner_cont_open(caps, k_open_outer) is 2-arg (dispatch, x).
        """
        # Collect free vars from rhs and body (excluding the do-bound name x).
        # Self is an ordinary local (slot 0, via `_seal_self`), so a recursive
        # self-call is captured here like any other free variable.
        all_free: set = set()
        self._collect_free(expr.rhs, set(), env, all_free)
        self._collect_free(expr.body, {expr.name}, env, all_free)
        free_locals = [k for k in env.locals if k in all_free]
        n_cap = len(free_locals)

        # Indices in the outer (n_cap+2)-arg law
        outer_dispatch_idx = n_cap + 1
        outer_k_open_idx   = n_cap + 2

        # Indices in the inner (n_cap+3)-arg continuation law
        # Reordered: k_open_outer BEFORE dispatch so partial application
        # with (caps, k_open_outer) gives a 2-arg open continuation.
        inner_k_open_idx   = n_cap + 1
        inner_dispatch_idx = n_cap + 2
        inner_x_idx        = n_cap + 3

        # --- Build inner continuation law ---
        inner_env = Env(globals=env.globals, arity=n_cap + 3,
                        self_ref_name=env.self_ref_name)
        for i, fv in enumerate(free_locals, 1):
            inner_env.locals[fv] = i
        inner_env.locals['__dispatch__'] = inner_dispatch_idx
        inner_env.locals['__k__']        = inner_k_open_idx
        inner_env.locals[expr.name]      = inner_x_idx  # do-bound variable

        body_cps = self._compile_expr(expr.body, inner_env, name_hint + '_body')
        # Apply body_cps to dispatch and k_open_outer
        inner_body = bapp(bapp(body_cps, N(inner_dispatch_idx)), N(inner_k_open_idx))
        inner_law  = P(L(n_cap + 3, encode_name(name_hint + '_cont'), inner_body))

        # --- Build outer 2-arg (+ captures) law ---
        outer_env = Env(globals=env.globals, arity=n_cap + 2,
                        self_ref_name=env.self_ref_name)
        for i, fv in enumerate(free_locals, 1):
            outer_env.locals[fv] = i
        outer_env.locals['__dispatch__'] = outer_dispatch_idx
        outer_env.locals['__k__']        = outer_k_open_idx

        rhs_val = self._compile_expr(expr.rhs, outer_env, name_hint + '_rhs')

        # Partially apply inner_law to captures + k_open_outer (NOT dispatch).
        # Result is a 2-arg open continuation: (dispatch, x) → body(dispatch, k_open_outer)
        inner_cont_open = inner_law
        for i in range(1, n_cap + 1):
            inner_cont_open = bapp(inner_cont_open, N(i))
        inner_cont_open = bapp(inner_cont_open, N(outer_k_open_idx))

        # Outer body: rhs_comp dispatch inner_cont_open
        outer_body = bapp(bapp(rhs_val, N(outer_dispatch_idx)), inner_cont_open)
        do_law     = L(n_cap + 2, encode_name(name_hint + '_do'), outer_body)

        if env.arity == 0:
            # At top level: partially apply to captures (usually none)
            result = do_law
            for fv in free_locals:
                result = A(result, env.globals.get(fv, N(0)))
        else:
            result = P(do_law)
            for fv in free_locals:
                result = bapp(result, N(env.locals[fv]))
        return result

    # -----------------------------------------------------------------------
    # Mutual recursion: dep-graph + Tarjan SCC
    # -----------------------------------------------------------------------

    def _build_dep_graph(self, let_decls: list) -> dict:
        """
        Build a forward-reference dependency graph for DeclLet declarations.
        Returns {fq_name: set_of_fq_names_referenced}.
        Only edges to other DeclLets in this module are included.
        """
        fq_set = {f'{self.module}.{d.name}' for d in let_decls}
        graph: dict = {}
        for d in let_decls:
            fq = f'{self.module}.{d.name}'
            names: set = set()
            self._collect_all_names(d.body, names)
            # Normalise short names to FQ
            fq_refs = set()
            for n in names:
                if n in fq_set:
                    fq_refs.add(n)
                candidate = f'{self.module}.{n}'
                if candidate in fq_set:
                    fq_refs.add(candidate)
            graph[fq] = fq_refs & fq_set
        return graph

    def _tarjan_scc(self, graph: dict) -> list:
        """
        Tarjan's strongly-connected-components algorithm.
        Returns a list of SCCs in TOPOLOGICAL ORDER (dependencies first).
        Within each SCC names are sorted lexicographically (canonical order per spec).
        """
        index_counter = [0]
        index: dict = {}
        lowlink: dict = {}
        on_stack: set = set()
        stack: list = []
        sccs: list = []

        def strongconnect(v: str) -> None:
            index[v] = index_counter[0]
            lowlink[v] = index_counter[0]
            index_counter[0] += 1
            stack.append(v)
            on_stack.add(v)

            for w in graph.get(v, set()):
                if w not in index:
                    strongconnect(w)
                    lowlink[v] = min(lowlink[v], lowlink[w])
                elif w in on_stack:
                    lowlink[v] = min(lowlink[v], index[w])

            if lowlink[v] == index[v]:
                scc: list = []
                while True:
                    w = stack.pop()
                    on_stack.discard(w)
                    scc.append(w)
                    if w == v:
                        break
                sccs.append(sorted(scc))  # canonical order within SCC

        for v in sorted(graph.keys()):  # deterministic traversal
            if v not in index:
                strongconnect(v)

        # Tarjan emits SCCs where deeper dependencies come first (forward-edge DFS),
        # which is already topological order (dependencies before dependents).
        return sccs

    # -----------------------------------------------------------------------
    # Mutual recursion: shared-pin encoding
    # -----------------------------------------------------------------------

    def _compile_mutual_scc(self, scc_names: list, scc_decls: list) -> None:
        """
        Compile a mutual recursion group (n >= 2 definitions) using the
        shared-pin encoding from spec/02-mutual-recursion.md.

        Encoding overview:
          shared_pin = P(selector_law  law_0  law_1  ...  law_{n-1})

        selector_law = L(n+1, 0, body) where body dispatches on the index
        argument (last arg) and returns the corresponding law arg.

        Each law_i is lambda-lifted: arity becomes 1 + original_arity.
        The new first arg (index 1) is the shared pin.  All SCC references
        (including self) go via the shared pin.

        After building the shared pin, wrapper laws of the original arity are
        emitted so external callers see the expected signature.
        """
        for decl in scc_decls:
            if (decl.type_ann is not None
                    and self._extract_constraints(decl.type_ann)):
                raise CodegenError(
                    f'codegen: {decl.name!r} is constrained and mutually '
                    f'recursive with {", ".join(n for n in scc_names if not n.endswith("." + decl.name))}; '
                    f'constrained mutual recursion is not supported yet (#133)',
                    getattr(decl, 'loc', None))
        n = len(scc_names)
        assert n >= 2
        assert scc_names == sorted(scc_names), "must be in canonical order"

        # Record this SCC group for Glass IR rendering
        self.scc_groups.append(list(scc_names))

        scc_indices = {name: i for i, name in enumerate(scc_names)}

        # --- Build selector law ---
        # arity = n+1; args: law_0 .. law_{n-1}, index_i
        # body: nat dispatch on N(n+1) returning N(1)..N(n)
        selector_env = Env(globals=self.env.globals, arity=n + 1)
        tag_val_pairs = [(j, N(j + 1)) for j in range(n)]
        dispatch_body = self._build_tag_chain(
            tag_val_pairs, None, None, N(n + 1), selector_env, '_selector'
        )
        selector_law = L(n + 1, 0, dispatch_body)

        # --- Lambda-lift each law ---
        laws = []
        for decl in scc_decls:
            law = self._compile_mutual_law(decl, scc_names, scc_indices)
            laws.append(law)

        # --- Build shared row (partially-applied selector) ---
        # shared_row = selector_law applied to all laws; arity is 1 (awaits index).
        # We do NOT wrap in P() because exec_() cannot handle P(App).
        # The raw App chain is used directly in law bodies and wrapper laws.
        shared_row: Any = selector_law
        for law in laws:
            shared_row = A(shared_row, law)

        # --- Emit wrapper bindings ---
        for i, (name, decl) in enumerate(zip(scc_names, scc_decls)):
            wrapper = self._build_mutual_wrapper(shared_row, i, decl)
            self.compiled[name] = wrapper
            self.env.globals[name] = wrapper

    def _compile_mutual_law(self, decl, scc_names: list, scc_indices: dict) -> Any:
        """
        Compile one lambda-lifted law in a mutual SCC.

        Argument layout in the compiled law:
          index 0 : self (the lambda-lifted law)
          index 1 : shared_pin
          index 2+: original user arguments

        All SCC member references (including self-calls) compile to:
          bapp(bapp(N(1), literal_j), N(1))
        which evaluates to  (shared_pin j) shared_pin — the j-th law
        partially applied to the shared pin, so callers supply only the
        original user arguments.
        """
        lam = decl.body
        params = self._flatten_params(lam)
        body_expr = self._lambda_body(lam)

        # Build body env with __shared__ at index 1, then original params.
        body_env = Env(globals=dict(self.env.globals), arity=0, self_ref_name='')
        body_env = body_env.bind_param('__shared__')  # index 1
        for pat in params:
            pn = self._pat_var_name(pat)
            body_env = body_env.bind_param(pn)

        # Register every SCC member (including self) as a _MutualRef.
        for name in scc_names:
            j = scc_indices[name]
            body_env.globals[name] = _MutualRef(j)
            short = name.split('.')[-1]
            body_env.globals[short] = _MutualRef(j)

        body_val = self._compile_expr(body_expr, body_env)
        name_nat = encode_name(decl.name)
        return L(1 + len(params), name_nat, body_val)

    def _build_mutual_wrapper(self, shared_pin: Any, index: int, decl) -> Any:
        """
        Build an external-facing wrapper for SCC definition at `index`.

        The wrapper has the original arity u and evaluates:
          (shared_pin index) shared_pin arg1 ... argu
        """
        lam = decl.body
        params = self._flatten_params(lam)
        u = len(params)

        if u == 0:
            # Nullary definition: A(A(shared_pin, index), shared_pin)
            return A(A(shared_pin, N(index)), shared_pin)

        # Build a law of arity u.
        # In the body (arity=u): N(1)=arg1 .. N(u)=argu, shared_pin is a literal.
        # i_val: literal nat `index` inside a law body of arity u.
        # Use quote form A(N(0), N(index)) if index <= u, else N(index).
        i_val = body_nat(index, u)
        extract = bapp(shared_pin, i_val)    # (shared_pin index) = law_index
        call = bapp(extract, shared_pin)     # law_index shared_pin
        for k in range(1, u + 1):
            call = bapp(call, N(k))          # ... arg1 ... argu

        name_nat = encode_name(decl.name)
        return L(u, name_nat, call)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

@dataclass
class ElabLog:
    """What codegen decided that the source does not say (Glass IR).

    lets:   fq → [(class_fq, type_args, [method_fq, ...])], the expanded
            constraints of a constrained let, in dict-parameter order.
    insts:  id(DeclInst) → the same, for a constrained instance.
    calls:  id(ExprApp) → [evidence, ...], the dictionaries a constrained
            call received, one per expanded constraint, in the form
            `Compiler._resolve_dict` returns.
    vars:   id(ExprVar) → ('self' | 'local' | 'global', name, value), how
            each variable reference compiled (for a global, its key in
            env.globals and the value it had there); ('method', fq,
            evidence) for a class method whose dictionary was chosen by
            type; ('dicts', fq, [evidence, ...]) for a constrained global
            used as a value.
    Class default bodies are compiled with recording off: one AST compiled
    per instance has no single elaboration (glass_ir_elab refuses a default
    that would need one).
    """
    lets: dict = field(default_factory=dict)
    insts: dict = field(default_factory=dict)
    calls: dict = field(default_factory=dict)
    vars: dict = field(default_factory=dict)


def _expr_vars(node: Any):
    """Every ExprVar in an expression tree."""
    import dataclasses
    stack = [node]
    while stack:
        n = stack.pop()
        if isinstance(n, ExprVar):
            yield n
        if isinstance(n, (list, tuple)):
            stack.extend(n)
        elif dataclasses.is_dataclass(n) and not isinstance(n, type):
            for f in dataclasses.fields(n):
                if f.name != 'loc':
                    stack.append(getattr(n, f.name))


def compile_program(
    program: Program,
    module: str = 'Main',
    pre_compiled: dict | None = None,
    pre_class_methods: dict | None = None,
    pre_class_defaults: dict | None = None,
    pre_class_constraints: dict | None = None,
    expr_types: dict | None = None,
    pre_default_obligations: dict | None = None,
) -> dict[str, Any]:
    """
    Compile a resolved, type-checked program.

    Parameters:
        program:              Resolved Program AST.
        module:               FQ module name, e.g. 'Core.Nat'.
        pre_compiled:         PLAN values from already-compiled upstream modules,
                              made available as globals so cross-module references
                              compile correctly.  Does NOT appear in the returned dict.
        pre_class_methods:    class_fq → set(method_fq_names) from upstream module
                              Env objects.  Enables cross-module instance resolution:
                              constrained functions can reference classes and instances
                              defined in other modules.
        pre_class_defaults:   class_fq → {method_short → resolved Expr} from upstream
                              Compiler instances. Enables cross-module default method
                              fallback in instances.
        pre_class_constraints: class_fq → [(superclass_short, type_args)] from upstream
                              Compiler instances. Enables cross-module superclass
                              constraint expansion.

    Returns:
        dict mapping FQ name → PLAN value (this module's definitions only)
    """
    compiler = Compiler(module=module, pre_compiled=pre_compiled,
                        pre_class_methods=pre_class_methods,
                        pre_class_defaults=pre_class_defaults,
                        pre_class_constraints=pre_class_constraints,
                        expr_types=expr_types,
                        pre_default_obligations=pre_default_obligations)
    return compiler.compile(program)
