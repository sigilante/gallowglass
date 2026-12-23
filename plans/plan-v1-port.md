# PLAN v1 port: notes and status

Target: Gallowglass emits PLAN v1 (Ben's `plan.md`, `seed.md`) directly.
Sire (v1) is deferred, not dropped (Neal, 2026-12-23: "Let's stick to
emitting PLAN for now, don't sweat Sire yet").  Reference runtimes:
`marduk.v1` (marduk-plan 0.3.0) and Ben's planchez.

## The probe (`dev/harness/v1.py`)

A third harness backend.  It translates the bootstrap's Reaver-era PLAN
values into v1 and evaluates them on `marduk.v1`, so existing tests run
against v1 with no codegen change:

    PYTHONPATH=~/Code/marduk/packages/marduk:. GALLOWGLASS_BACKEND=v1 \
        python3 -m pytest <files that import dev.harness.eval>

The module docstring states the translation rules.  Evaluation is by need
by default (`V1_STRATEGY=name` for by name).

## Findings

1. **Translation is sound for what the prelude uses.**  The prelude reaches
   two BPLAN ops only, `Elim` (426 sites) and `Inc` (38); its arithmetic is
   its own Gallowglass laws.  Body rules map one to one, except that every
   constant must be quoted in v1 (a bare pin or law body is a selector, a
   bare `(2 t)` a primop, a bare `(1 x)` a memo).

2. **Jets need pins.**  120 of the prelude's 126 top-level values are
   unpinned laws.  v1 jets (spec and Marduk) fire on pinned laws only, so
   on v1 nothing in the prelude is jetted, and `text_concat "ab" "c"`
   exhausts the stack in Peano `add`.  The probe pins the jetted laws; the
   v1 back end must pin every top-level law it wants jetted (and pins are
   also the unit of seeds and hashes).

3. **Short law names collide under name+arity jets.**  Laws are named by
   `decl.name` (`add`, not `Core.Nat.add`).  `Core.Text.Prim.text_len` and
   `text_nat` are both `text_field`/1 with different bodies; any user law
   `add`/2 would get `Core.Nat.add`'s jet.  The v1 back end should name
   laws by FQ name (or otherwise unique names) while jets match by name.

4. **Results.**  On the 16 test files that go through `dev.harness.eval`
   (excluding `tests/reaver`): v1 363 passed, 12 failed, 1 xfailed; the
   default (Marduk 0.0.1) backend 375 passed, 1 xfailed.  All 12 failures
   are `emit_bind`/`emit_program` tests in `tests/compiler/test_emit.py`
   and `test_selfhost.py`.

5. **The 12 failures are a stale jet, not v1.**  On the default backend
   `Compiler.emit_program` is replaced by `_emit_program_jet`
   (`dev/harness/bplan.py`), which writes the old `(#bind "<nat>" ..)`
   format, and the goldens in `tests/compiler/golden/` record that.  On v1
   the jet is skipped (it calls the legacy evaluator), so the real
   self-hosted emitter runs: its output for the curated snippet has the
   current format and matches `bootstrap.emit_pla.emit_program` on 8 of 9
   bindings byte for byte, the ninth (`Test_succ`) differing only in
   writing the `inc` pin inline where Python names `Core_PLAN_inc`; the
   order of bindings differs.  So on the default backend those tests check
   the jet, not the compiler.

## Design experiments (2026-12-23)

The Poet's design consultation proposed nine shapes; the cheap kill tests:

- **Pin every top-level law** (`V1_PIN_ALL=1`): same results (363/375),
  same time (9.0 s).  Prelude: 517 pins reachable instead of 333, total
  seed bytes 30,997 instead of 26,501 (+17%).
- **FQ law names** (`V1_FQ_NAMES=1`): removes both real jet ambiguities
  (`pow2`/1: `Compiler.pow2` vs `Core.Text.pow2`; `text_field`/1:
  `text_len` vs `text_nat`).  Without it, name+arity jets also land on
  `Core.Nat.div_nat`, `mod_nat`, `gte` and `Compiler.pred`, `is_zero`;
  harmless only because the meanings happen to agree.  What remains with
  FQ names is aliasing (`inst_Eq_Nat_eq` is the same law object as
  `nat_eq`), not collision.  Both together: 523 pins, 32,729 bytes.
- **A shared body builder in codegen**: `bootstrap/codegen.py` builds
  bodies by hand at about 134 sites (91 `bapp(`, 39 raw `A(N(0) ..)`, 4
  lets), spread through the match code; the GLS compiler already goes
  through `cg_bapp`/`cg_quote_nat`.  A medium refactor, not a cheap seam.
- **Seeds**: `marduk.v1.seed` writes a seed for the whole translated
  prelude; not yet loaded into planchez.
- v1 let tables are recursive (`plan.md` `lets`: every binding sees all
  holes); PinIds change anyway (BLAKE3 to SHA-256).

## Not yet covered

- Tests that call `dev.harness.plan`/`bplan` directly (most of
  `tests/bootstrap`, `tests/prelude/test_core_nat.py`, ...) do not go
  through the backend switch and were not run on v1.
- RPLAN (I/O) has no v1 translation; `Trace` returns its second argument.
- No seeds or pin hashes yet; nothing checked against planchez yet.

## Log

- 2026-12-23: probe backend written; findings 1-5 above.
- 2026-12-23: design experiments recorded (pin-all, FQ names, body sites, seeds).
