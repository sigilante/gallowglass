# Gallowglass

Gallowglass is a programming language designed for LLMs to write and reason about, targeting the PLAN virtual machine. This repo contains the language specification, Python bootstrap compiler, core prelude (Gallowglass), and self-hosting compiler (Gallowglass).

## Design Principles (Gospel)

These are non-negotiable. When in doubt, return to these.

- **A contract is suspicious if it could only be written by someone who had already read the implementation. A contract is valuable if it could be written by someone who only had the mathematical specification.**
- **Contracts derive tests. Tests do not become contracts.**
- **Representation has audience. `Show` is for users. `Debug` is for developers. `Serialize` is for machines. Never conflate them.**
- Effects are always locally visible in type signatures. Nothing is hidden.
- Pure by default. Effect annotation is explicit, not implicit.
- Structural truth over convenient fictions. The type system never lies.

## Repository Structure

```
gallowglass/
  CLAUDE.md              ← you are here
  DECISIONS.md           ← design rationale for non-obvious choices
  SPEC.md                ← full architecture overview (read this first)
  ROADMAP.md             ← delivery plan and forward work

  spec/
    00-primitives.md     ← Core.Primitives: ~101 operations, 11 modules
    01-glass-ir.md       ← Glass IR formal grammar (PEG + well-formedness)
    02-mutual-recursion.md ← SCC compilation, shared pins, lambda lifting
    03-exhaustiveness.md ← Pattern match exhaustiveness checker design
    04-plan-encoding.md  ← How Gallowglass constructs map to PLAN
    05-type-system.md    ← Types, effects, rows, contracts
    06-surface-syntax.md ← Full surface grammar
    07-seed-format.md    ← Seed serialization format

  bootstrap/
    BOOTSTRAP.md         ← Bootstrap compiler overview
    *.py                 ← Python bootstrap compiler (lexer, parser, scope, codegen, emit)

  prelude/
    PRELUDE.md           ← Prelude scope and organization
    src/Core/            ← Gallowglass source (core prelude)

  compiler/
    COMPILER.md          ← Self-hosting compiler overview
    src/                 ← Gallowglass source (self-hosting compiler)

  tests/
    TESTS.md             ← Test strategy
    bootstrap/           ← Bootstrap compiler tests
    prelude/             ← Prelude tests
    compiler/            ← Self-hosting compiler tests
```

## Before Starting Any Task

1. Read `SPEC.md` for architecture context.
2. Read the relevant `spec/` document for the component you are working on.
3. Read the relevant `BOOTSTRAP.md`, `PRELUDE.md`, or `COMPILER.md` for implementation guidance.
4. Check `DECISIONS.md` if something seems surprising or you want to understand why.

## Upstream authority

Per Sol (PLAN author), the canonical specification of the Plan Assembler text
format and PLAN runtime semantics is **the Haskell implementation in
`vendor/reaver/src/hs/`**. PLAN proper (4 ctors, opcodes 0–2 = Pin/Law/Elim)
and the Plan Asm text format are frozen; the BPLAN named-op set may drift.

- `vendor/reaver/src/hs/PlanAssembler.hs` — Plan Asm text format authority.
- `vendor/reaver/src/hs/Plan.hs` — PLAN runtime + BPLAN/RPLAN dispatch authority.
- Other `vendor/reaver/doc/*` and `vendor/reaver/note/*` materials are
  explanatory/aspirational, not normative.
- `spec/04-plan-encoding.md` and `spec/07-seed-format.md §13` are *derived*
  documents — guides to reading the `.hs`. When derived docs disagree with
  `.hs`, `.hs` wins.

`vendor/` is gitignored. Pin discipline lives in `vendor.lock`. To populate
`vendor/`, run `tools/vendor.sh`. CI runs `tools/vendor.sh verify` to detect
pin drift. `tests/sanity/test_bplan_deps.py` greps `Plan.hs` to confirm every
BPLAN op in `bootstrap/bplan_deps.py` still exists at the right arity — this
is the canary for `vendor.lock` bumps.

## Language Quick Reference

### Naming Conventions (compiler-enforced)
- Functions and values: `snake_case`
- Types and effects: `PascalCase`
- Type variables: single lowercase `a`–`q`
- Row variables: single lowercase `r`–`z`
- Modules: `Dot.Qualified`

### Key Syntax
```gallowglass
-- Function definition: spec above =, impl below
let name : Type
  | pre  Proven (precondition)
  | post Deferred(NoSolver) (postcondition)
  = body

-- Effect row: {Effect1, Effect2 | r} ReturnType
let read_file : Path → {IO, Exn IOError | r} Bytes

-- Handler
handle computation {
  | return x   → x
  | raise e  k → default_value
}

-- Algebraic type
type Result a b =
  | Ok  a
  | Err b

-- Programmer pin (DAG node)
@result = expensive_computation x
```

### Canonical Unicode Operators
`→` `λ` `∀` `∃` `←` `·` `⊕` `⊗` `⊤` `⊥` `∅` `≠` `≤` `≥` `∈` `∉` `⊆`
ASCII alternatives are normalized to Unicode at the lexer — never appear post-lex.

### Effect System
- `Abort` is NOT in any effect row. It is unhandleable, propagates to the VM's virtualization supervisor. *(Not yet enforced by the bootstrap typechecker — AUDIT.md B5; gate test in `tests/bootstrap/test_typecheck.py::test_b5_abort_in_effect_row_is_rejected`.)*
- `External` marks VM boundary crossings; functions calling `external mod` operations must carry `External` in their effect row (spec error E0011). *(Not yet enforced — AUDIT.md B5; gate test in `tests/bootstrap/test_typecheck.py::test_b5_missing_external_is_rejected`.)*
- `{}` empty row means pure, and the type checker enforces it. A return type with no row is a plain value, so the type checker rejects a function annotated `Nat → Nat` that performs an effect: a computation type never unifies with a plain type, and the type and row variables of an unconstrained signature are rigid (issue #113, AUDIT.md D12). *Two gaps remain: under a typeclass constraint, type variables are still flexible, so `∀ a. Eq a => Nat → a` can hide a computation (#128); and `bootstrap/build.py` compiles a module even when it fails to type-check, so only the tests, kernel, MCP server and IDE enforce this (#127).* A value becomes a computation through `pure`. A computation gives its value to the rest of a do-chain (`x ← c in …`) or, once `handle` has discharged its effects, to `run`, which needs an empty row. `{} Nat` is therefore not the same type as `Nat`. A handler discharges an effect only if every operation of it is handled: by a deep arm, or by a `once` arm that never calls its continuation. In the bootstrap, handler arm bodies and continuations are typed as plain values, as its CPS encoding produces them (spec/05-type-system.md §5.5); if anything follows the `handle` before its `run`, a non-resuming arm skips it, and a resumed `k` returns the whole `run`'s answer rather than the arm's type, also under nested handlers (issue #124).
- Dictionaries are implicit in source, explicit in Glass IR.

## VM Target

PLAN — canonical ABI per `vendor/reaver/src/hs/Plan.hs`. Four constructors:
Pin `<i>`, Law `{n a b}`, App `(f g)`, Nat `@`. **Three opcodes**: Pin (0,
arity 1), Law (1, arity 3), Elim (2, arity 6 — formerly `Case_`). Inc, Force,
arithmetic, and introspection are **BPLAN named primitives** dispatched by
name+arity in `Plan.hs:op 66`; see `bootstrap/bplan_deps.py`. Output format:
Plan Assembler text (`vendor/reaver/src/hs/PlanAssembler.hs`). Hash algorithm:
BLAKE3-256.

PLAN v1 (`plan.md`, `seed.md`) is a port in progress (`plans/plan-v1-port.md`):
codegen spells v1 law bodies under the `bootstrap.target_v1.V1` target
(`bootstrap/target.py`; Reaver is the default), and there a PinId is the
SHA-256 of the seed per `seed.md`.

All Gallowglass types are erased at compile time. The PLAN output is untyped. Type errors are purely a Gallowglass-layer concern.

## Current Capability

The Python bootstrap compiler, the core prelude, and the self-hosting compiler are all in place. The end-to-end pipeline is gallowglass source → `bootstrap.emit_pla` → Reaver runtime, gated in CI. The core prelude is 112 definitions (65 source-level lets plus instance methods) across 8 modules, with Eq/Ord/Show/Debug typeclasses and constrained instances. Pattern-match exhaustiveness, pin-based module loading (BLAKE3-256), Glass IR emission (round-trip verified), and type-annotated Glass IR are all live. Test count is live — run `python3 -m pytest tests/ -q` for the current passing/skipped totals rather than trusting an inline number.

The self-hosting compiler is validated via the BPLAN harness: GLS `emit_program` processes the full `Compiler.gls` module and produces correct Plan Assembler output. On Reaver, the self-host reproduces the Python bootstrap's output byte-for-byte on the G3 fixture set (Phase G, `tests/reaver/test_selfhost.py`, every CI run) and on its own source (Phase H, `TestPhaseHFixedPoint`, run by `.github/workflows/compile-self.yml` on compiler changes, weekly, and on demand). Before linking, the self-host's codegen trees are compared with Python's, binding for binding, on the G3 fixtures plus effect-handler and v1-spelling cases, in both body dialects (`compile_program_in 0` for Reaver's PLAN, `1` for PLAN v1), by `tests/compiler/test_selfhost_tree.py` under the harness. PLAN v1 output has no runtime yet besides marduk.v1, and the whole compiler is not checked in v1. Effect programs outside the fixtures are not yet checked across the two compilers — AUDIT.md D11.

The bootstrap compiler compiles the **restricted dialect** of Gallowglass only.
See `bootstrap/BOOTSTRAP.md` for what the restricted dialect permits.

## Build and Test

```bash
# Install dependencies (blake3 is required for spec-compliant PinIds;
# without it pin.py warns and falls back to SHA-256 — see A3 in AUDIT.md).
pip install -r requirements.txt

# If you modify compiler/src/Compiler.gls, install the pre-commit hook once
# to guard compiler/dist/MANIFEST.json drift at commit time:
# tools/install-hooks.sh

# Compile a Gallowglass source file to legacy seed bytes (test-only path).
# The source file should contain bare top-level declarations (let, type, ...)
# — no enclosing `mod ModName { ... }` header. The module name 'Module' is
# supplied by the harness, not parsed from the source.
python3 -c "
import sys
from bootstrap.lexer import lex
from bootstrap.parser import parse
from bootstrap.scope import resolve
from bootstrap.codegen import compile_program
from bootstrap.emit_seed import emit
path = sys.argv[1]
src = open(path).read()
prog = parse(lex(src, path), path)
resolved, _ = resolve(prog, 'Module', {}, path)
compiled = compile_program(resolved, 'Module')
sys.stdout.buffer.write(emit(compiled, 'Module.main'))
" input.gls > output.seed

# Compile to Plan Assembler text (the production Reaver path); see
# tests/reaver/test_smoke.py for end-to-end usage with `bootstrap.emit_pla`.

# Run tests
python3 -m pytest tests/bootstrap/  # bootstrap compiler tests
python3 -m pytest tests/compiler/   # self-hosting compiler tests
python3 -m pytest tests/prelude/    # prelude tests
python3 -m pytest tests/reaver/     # Reaver runtime gate (skipped if absent)
python3 -m pytest tests/            # all tests

# PLAN v1 port: evaluate on marduk.v1 (codegen spells v1; modules marked
# reaver_only and tests/reaver/ still run Reaver -- see tests/conftest.py)
PYTHONPATH=~/Code/marduk/packages/marduk GALLOWGLASS_BACKEND=v1 python3 -m pytest tests/
```

### Test skip categories

Skips are all expected and fall into a small number of categories:

- **planvm archived (~110):** Every test gated on `requires_planvm` is now
  unconditionally skipped. xocore-tech/PLAN's xplan VM is no longer a
  Gallowglass deployment target — see `DECISIONS.md §"Why XPLAN compatibility
  is being abandoned"`. The decorator and infrastructure are preserved so
  historical imports still resolve. AUDIT.md C2 tracks collapsing the shim.
- **Reaver runtime absent:** `tests/reaver/` skips when `nix`/`cabal` and the
  Reaver binary aren't available. CI runs them; local runs typically don't.
- **Deep recursion (4):** Stress tests (`TestDeepRecursion` in `test_coverage_gaps.py`)
  that hit the Python evaluator's recursion limit. These will work on the
  PLAN VM; fixing in the Python harness requires native jets (post-1.0).
  AUDIT.md B1 tracks the related "depth guard returns wrong value" bug.

## Key Invariants to Never Violate

- Glass IR round-trips: a Glass IR fragment must reparse to the same PLAN output.
- Abort never appears in an effect row.
- External effects must be in the row of any function crossing the VM boundary.
- Canonical SCC ordering is lexicographic by name — any deviation changes PinIds.
- BLAKE3-256 is the spec-required hash algorithm (Reaver target; under the
  v1 target PinIds are SHA-256 of `seed.md` seeds, `bootstrap/pin.py`). The bootstrap soft-falls
  back to SHA-256 with a warning if the `blake3` pip package is missing —
  PinIds in that mode are not spec-compliant. Install via
  `pip install -r requirements.txt`. AUDIT.md A3 tracks tightening this.
- `Show` and `Debug` are distinct typeclasses. Never conflate them.
- Contracts must be statable from the mathematical specification alone.
- Pin content is reduced to WHNF + law spine — **not** to full normal form. Do not assume or assert full normalization of pin contents. (Reaver path. A PLAN v1 seed holds a normal value, so under the v1 target `bootstrap.emit_v1.link`, and the PinIds computed from it, normalise fully.)
- Every user-facing diagnostic (`ParseError`, `ScopeError`, `TypecheckError`, `CodegenError`) carries a `Loc` and prints `file:line:col: error: <msg>`. New error sites in user-reachable paths must plumb a `Loc` through. Bare-message errors are reserved for compiler-internal invariants the user can't trigger.

## Bootstrap Codegen Pitfalls (read before touching `bootstrap/codegen.py`)

The bootstrap codegen has had several recurring classes of bugs around
constructor pattern matching. All are now fixed and pinned with regression
tests in `tests/bootstrap/test_codegen.py` and `test_coverage_gaps.py`. Read
the fix log in `DECISIONS.md §"Bootstrap Compiler"` before writing new
constructor match patterns — the same shapes keep surfacing edge cases.

**Wildcard arm drop (`_compile_single_arm_field_bind`).** When a constructor
match has exactly one non-wildcard arm and a wildcard, `_compile_con_match`
routes to `_compile_single_arm_field_bind`. The wildcard arm *must* be passed
through to `_compile_adt_dispatch`; if it is not, all constructors (being
PLAN Apps) match the single arm and the wildcard body is silently unreachable.
Pattern: `| Con x → body | _ → default`. Symptom: `f(OtherConstructor)`
returns the same result as `f(Con ...)`. Fix: pass `wild_arm` explicitly.
This first surfaced for `planval_is_nat`, `planval_is_app`, etc., and was
later rediscovered in the **binary single-arm** path inside
`_build_field_arm_law` (line ~2759): the unary single-arm path correctly
synthesised a tag check around the arm body, but the binary path did not,
so `match e { | Foo a b → A | _ → B }` returned A for *every* 2-field App.
This bit `cg_is_lam` directly — it claimed `EApp` was an `ELam`, breaking
`cg_flatten_lam` for nested lambdas (every multi-param function in
`Compiler.gls` was at risk).  Fix: wrap the binary single-arm body in
`_build_tag_chain` when `wild_body is not None`.  Pinned by
`test_binary_single_arm_tag_check_*` in `tests/bootstrap/test_codegen.py`.

**Mixed-arity binary path (`_build_field_arm_law`).** When a type has both
unary (arity=1) and binary (arity=2) field-bearing constructors, the binary
path is active (max_arity=2). Unary constructors encode as `A(Nat(tag), field)`
— their `outer_fun` is a bare Nat. The inner Case_ Nat dispatch (`z`/`m`) fires
for them, *not* the App handler. The unary tag=0 case uses the unary arm body
as `z_body`; the unary tag>0 case uses a lambda-lifted `m_body` sub-law. Both
cases are now implemented and tested (`test_match_mixed_arity_*`).

**`first_tag > 0` in `_build_tag_chain`.** When the
field-bearing constructors all have tag > 0 (e.g. `type Tree = | Leaf | Node X
| Branch X Y` where Leaf is nullary tag=0), the inner tag dispatch's
multi-arm branch previously ignored `first_tag` and used `tag_val_pairs[0][1]`
as the `zero_val` of an op2 dispatch. The single-arm branch handled this
correctly; the multi-arm branch did not. Symptom: `Branch a b` arms returned
`<0>` (P(0)). Fix: when `first_tag > 0`, set `z_val = wild`, shift all tags
down by 1, and recurse. (F11 from the field-feedback follow-ups.)

**Outer locals dropped in mixed nullary/field dispatch
(`_compile_adt_dispatch`).** When a type has ≥2 explicitly-named nullary
constructors *and* ≥1 field-bearing constructor, the secondary nullary arms
(tags > 0) used to be compiled with `pred_env = Env(globals=env.globals,
arity=1)` — discarding `env.locals` and any `self_ref_name`. Arm bodies that
referenced an outer-lambda parameter raised `CodegenError: unbound
variable`. Pattern: `type XY = | X | Y | Extra Nat; λ t v → match t { | X →
0 | Y → v | Extra n → n }`. Fix: mirror `make_succ_law`'s capture pattern —
collect free vars across `remaining_nullary` bodies plus `wild_body`, build
a lifted law of arity `n_cap + 1`, partial-apply at the outer env's
perspective. (AUDIT.md A1; regression tests `test_a1_*` in
`tests/bootstrap/test_codegen.py`.)

**Same-constructor literal-field disambiguation (`_compile_con_match`).**
Two arms that match the *same* constructor and differ only by a literal
in a field position (`match p { | MkPair 0 _ → A | MkPair n r → B }`) used
to silently miscompile: both arms got grouped under the same tag, the
dispatch had no mechanism to inspect field values, and the first arm fired
unconditionally. Root cause of the Phase G3 300s timeout — `parse_decl`
used this shape, so the `MkPair 0 _ → MkPair (DLet 0 (EVar 0)) toks`
sentinel always won and the parser never advanced. The codegen now rejects
this pattern at compile time with a clear error pointing at the workaround:
extract the literal-bound field into a variable in a single arm, then
dispatch on it with a nested `match`. Canonical workaround:
`compiler/src/Compiler.gls::parse_lambda_params`. A full codegen fix
(group same-tag arms, synthesise a nested field dispatch) is future work;
the current behaviour is fail-loud rather than fail-silent. Regression
tests: `test_same_constructor_literal_field_rejected` and
`test_same_constructor_no_literal_still_ok` in
`tests/bootstrap/test_codegen.py`. AUDIT.md D9.

The **prelude types** (Option, Result, List) only use 2-constructor matches.
The above bugs surface in user-defined types with three or more constructors
in mixed-arity combinations — write tests when you add such a type.
