# PLAN v1 port: notes and status

Target: Gallowglass emits PLAN v1 (Ben's `plan.md`, `seed.md`) directly.
Sire (v1) is deferred, not dropped (Neal, 2026-12-23: "Let's stick to
emitting PLAN for now, don't sweat Sire yet").  Reference runtimes:
`marduk.v1` (marduk-plan 0.3.0) and Ben's planchez.

## The probe (`dev/harness/v1.py`)

*(2026-12-23 state. Superseded by stage C of "Codegen emits v1 directly"
below: codegen now spells v1 and the backend reads it, with no
translation.)*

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

## Cross-check against planchez (2026-12-24)

Ben (2026-12-24): planchez was a quick test, not load-bearing test
machinery. So this is a one-off sanity check, not a gate; `marduk.v1` is
the harness, and `V1_PLANCHEZ_JETS` stays an experiment (jet names should
follow Ben's jet table when it is published, not planchez's six).

Pin identity is `seed.md`'s: the SHA-256 of a pin's seed (decided by the
user, 2026-12-24). Marduk reproduces `seed.md`'s three worked hashes.

The translated prelude (with `V1_PIN_ALL=1 V1_FQ_NAMES=1`), written as a
`.plan` program with one definition per pin (546 pins), dependencies first:

- `PINHASH` for each of the 124 top-level pins, with expected values from
  `marduk.v1.seed`: 124/124 on planchez and on Marduk's notation reader.
- 30 `F[..]` evaluations (arithmetic, Bool, Text, List, Option, Pair,
  Result, combinators), with expected values from Marduk: 27/30 on
  planchez; the 3 that build text time out.
- The cause is jets: planchez's table matches pinned laws by name and arity
  (Add, Sub, Mul, Div, Equal, SeedHash), so `Core.Nat.mul` and
  `Core.Text.pow2` run as unary arithmetic there (`pow2 16`,
  `mul 3000 3000`: over 30 s).
- `V1_PLANCHEZ_JETS=1` names `Core.Nat.{add,sub,mul,div_nat}` `Add`, `Sub`,
  `Mul`, `Div`: then 154/154 on planchez in 0.9 s. On naturals the laws agree
  with the jets; the jets evaluate both arguments, and `Div` gives 0 for a
  zero divisor where `div_nat` loops.
- Marduk run alone (`notation.run_program`) installs no jets; call
  `jets.install_planchez_jets()` first, or the same 3 cases time out there
  too (with it: 0.05-0.13 s each).
- The probe suite is unchanged by the switch: 363/375, the 12 failures
  being the stale-jet tests that `fix/stale-emit-jet` fixes.
- `mod_nat`, `pow2`, the comparisons and the text primitives have no
  planchez jet yet; they run fast enough here only because `Mul` and `Div`
  carry them.

## The lowering pass (`bootstrap/emit_v1.py`, 2026-12-24)

The probe's translator, moved into the bootstrap as `Lowerer`; the
harness backend (`dev/harness/v1.py`) now uses it too, so there is one
copy. `lower(compiled)` applies the chosen policy: every top-level law
pinned, named by FQ name (the first name of an aliased law), and every
top-level value normalised (a seed holds normal values). Output:
`seeds(lowered)` gives the manifest (FQ name -> pin hash) and the silo
(hash -> seed); `plan_text(lowered)` gives a `.plan` program, one
definition per pin, with a `PINHASH` check per top-level pin.

- `tests/bootstrap/test_emit_v1.py` (15 tests) gates it in the harness CI
  job: the body rules, pinning and naming, normal form, determinism, silo
  hashes, the `.plan` text reading back to the same hashes on marduk, and
  six evaluations. Mutating constant quoting or top-level pinning fails
  two tests each.
- `vendor.lock` now pins marduk `728bac0` (0.3.0), which has `marduk.v1`
  and still exports the API the default backend uses: full suite 1425
  passed, 0 failed (lesson 6 deselected; it times out on master too).
- New CI job `plan-v1-shadow` runs the evaluating tests with
  `GALLOWGLASS_BACKEND=v1`, `continue-on-error`. Expected red until
  PR #115 (stale emit jets) is merged into this branch.

### Review fixes (Angel, Smith, Elf; 2026-12-24)

- Sharing: let bindings and call arguments that are calls are written by
  need, `(1 x)` (plan.md: a v1 call is by name, only a memo is evaluated
  once; Reaver shares both). The probe suite passes by name as well as by
  need, but it passed by name before this too, so no test here shows the
  exponential case; the change rests on the semantics.
- A pinned top-level law referenced from a body was pinned twice (77 of 546
  pins held a pin); now once.
- `P(0..2)` were mapped to the Pin/Law/Elim ops everywhere, so a
  pin-wrapped nullary constructor (`build_modules(pin_wrap=True)`, the
  kernel) became an op. Codegen no longer emits opcode pins (nothing in the
  suites needs the mapping), so it is gone: a pinned natural is data.
- BPLAN `Law` makes a law of arity a+1 (`Plan.hs`: `L (nat a + 1) m b`);
  the lowering called v1 op 1 with a. Fixed.
- `link` (was `lower`): errors name the binding; memoisation is set for
  the call and restored. `build_silo` (was `seeds`) returns a `Silo` with
  `root`, the hash of `root_pin`, a pin of every top-level binding, so a
  change to a non-pin value (`main = 42`) changes the program's identity.
- `.plan` text: one definition per distinct hash (546 objects, 261
  hashes), non-pin values defined too, words from hash prefixes (stable
  under insertion), non-ASCII names mangled without digits, long texts
  printed in full; plus a `PINHASH` check of the root.
- The harness now links with `link_policy` (the back end's), so the shadow
  job runs what `link` emits; the `V1_PIN_ALL` / `V1_FQ_NAMES` /
  `V1_PLANCHEZ_JETS` switches are gone.
- CI: shadow job asserts the backend, has a timeout, and includes
  `test_jupyter_kernel.py`; `vendor.lock` triggers the tutorial tests;
  `pyproject.toml` depends on `marduk-plan>=0.3.0`.
- Results: `test_emit_v1.py` 26 passed; full suite on marduk 0.3.0 1436
  passed, 0 failed (lesson 6 deselected); shadow set 413 passed, 12 failed
  (the stale-jet tests).

Open from the reviews, not done:
- Names follow `compiled` order for aliases (first name wins); codegen
  stating each law's defining name would remove that.
- External stubs and other pinned naturals (e.g. `P(9)`) lower to inert
  data rather than `Untranslatable`.
- Div and Mod by zero: the v1 intrinsics give 0 and the dividend; Reaver
  crashes.
- A local install of the old `marduk` 0.0.1 makes `test_emit_v1.py` fail at
  collection; `marduk-plan` does not replace it, so uninstall it first.
- Design question for the self-host: port this translator to GLS, or
  change the body builders (`bapp`/quote in codegen.py, `cg_bapp`/
  `cg_quote_nat` in Compiler.gls) to emit v1 directly (Elf's preference;
  about 134 sites in codegen.py).

## Codegen emits v1 directly (2026-12-24)

Decision (Neal): change the body builders, not port the translator.
`bootstrap/emit_v1.py`'s Reaver->v1 lowering becomes the test oracle, then
goes. Stages:

- **A (done):** `bootstrap/target.py`. Codegen spells law bodies through
  the current target (`bapp`, `body_nat`, `bquote`, `blet`, the named-op
  wrappers and Elim forms); `ReaverTarget` is the default. Checked
  byte-identical: structural hashes of every `compile_program` result in
  the suite (13,283 bindings, 334 tests) unchanged, and `emit_pla` text of
  the prelude and `Compiler.gls` unchanged. Law bodies built at import
  time (`_NULL_DISPATCH`, `_COMPOSE`, `_COMPOSE_OPEN`, `_FORWARD_K`, the
  Core.Text primitives) are now built per target.
- **B (done):** `bootstrap/target_v1.py`. `V1Target` spells v1 bodies (flat
  calls, shared call arguments and let bindings, flat let tables, quoted
  literals, v1 ops as marduk nodes); `read` turns its output into marduk
  values by shape; `link` applies the same linking policy. Oracle: the same
  seeds as `emit_v1.link` of the Reaver output, for the prelude (126
  bindings) and `Compiler.gls` (722 translatable bindings; the same 5 use
  RPLAN I/O on both sides), same root hash. `Compiler.gls` needs the
  harness's Python jets for its compile-time computations (without them
  `link` runs unary arithmetic for minutes); they serve both sides alike.
  Mutating the memo rule or call flattening fails the oracle tests.
- **B review fixes (2026-12-25, Smith and Elf):**
  - Global values placed raw in a body (a one-byte text `(1 97)` read as a
    memo of 97) now go through `const` (`bconst`).
  - Effect handlers' resume substitution ran after spelling, in Reaver's
    shape: now `target.subst`, which respells under v1.
  - One `link` (`emit_v1.link_with`), so errors name the binding.
  - Oracle cases added: handlers with resume in head, argument, passed,
    let and `once` positions; text and tuple globals; top-level matches.
    Each of these mutants now fails a test: `elim_top` z/m swap, the
    `prim` arity check, `const` as identity, `subst` without flattening
    or sharing, and one cache for both targets.
  - Known, not changed: a raw global `""` (`(0 0)`) in a Reaver body reads
    as a quote of 0, so it evaluates to 0, on Reaver and through the
    Lowerer alike; under `V1Target` it is quoted.  The Reaver target
    keeps `const` as the identity, for byte identity.
- **C (in progress, 2026-12-25):** `bootstrap/v1_ops.py` holds `OPS`
  and `Untranslatable`; `emit_v1` has the public `Reader`, `link` (v1
  codegen output only; a Reaver gateway pin raises), silo and `.plan`
  text; the `Lowerer` is `tests/bootstrap/v1_oracle.py`.
  `GALLOWGLASS_BACKEND=v1` makes V1 the process default target
  (`target.set_default`), and the harness reads with `Reader`.
  - Default backend: full suite 1456 passed, 0 failed.
  - Shadow set: 36 failures beyond the 12 stale-jet ones (#115), plus
    `test_jupyter_kernel.py` failing at collection. Two causes, both tests
    or tools assuming Reaver output:
    - 30 tests run compiled code on the raw Reaver evaluator
      (`dev.harness.plan.evaluate`) or hand-built Reaver laws
      (`make_bplan_law`): `test_core_{option,pair,result,list}`,
      `test_m11`. Before C they passed under `GALLOWGLASS_BACKEND=v1`
      only because they never reached v1.
    - PinIds: `bootstrap.pin.compute_pin_id` serialises a Reaver-era seed,
      which cannot hold v1 op nodes (`test_pin_prelude`, and
      `mcp_server.load_prelude` for the Jupyter kernel).
  - **Part 2 (2026-12-29).** Decisions taken (Neal's question went
    unanswered; the recommended options, easy to reverse):
    - Under the v1 target a PinId is the seed.md SHA-256, hex.
      `pin.pin_ids(compiled, context)` takes it after `emit_v1.link`, so it
      agrees with the silo manifest (tested, including an MCP snippet
      linked with the prelude); `build_manifest`, the MCP server and the
      Jupyter kernel use it. `compute_pin_id` hashes the one value given,
      as compiled; a non-pin gets the hash of its pin. The pin store
      saves seed.md seeds and their subpins, and resolves to `marduk.v1`
      pins. The Reaver path is unchanged, and `test_pin.py` and
      `test_pin_store.py` (hand-built Reaver values) run under the Reaver
      target on every backend.
    - The Reaver-evaluator tests now go through the backend
      (`bevaluate`/`apply`); `dev.harness.eval.prim_law` spells an op for
      the current target, and `evaluate_without_jets` is the unjetted
      reference (the plain PLAN evaluator on legacy/Marduk, as before;
      v1 with jets off). They pass on all three backends.
    - Global references in bodies all go through `bconst` (`P(law)` too),
      so pinned and plain builds spell them alike.
  - Shadow set: 413 passed, 12 failed — the same 12 stale-jet failures
    as before C (#115), now on v1 codegen rather than the translator.
  - The rest of the suite: 11 modules hand codegen output to Reaver-only
    code (the raw Reaver evaluator, `emit_pla`, hand-built Reaver values)
    and never used the backend: `test_codegen`, `test_coverage_gaps`,
    `test_emit_pla`, `test_modules`, `test_programs`, `test_typeclasses`,
    `compiler/test_lexer`, `demos/test_calculator`, `demos/test_prelude_use`,
    `test_core_combinators`, `test_core_nat`. Before C they passed under
    `GALLOWGLASS_BACKEND=v1` by running Reaver; now they say so:
    `pytestmark = pytest.mark.reaver_only` (`tests/conftest.py`) compiles
    them under the Reaver target. Porting them to the backend is open.
    `tests/conftest.py` also imports `dev.harness.eval` once, so the v1
    default target does not depend on import order (`test_emit_pla` alone
    used to run under Reaver, in the full run under V1).
  - Full suite, `GALLOWGLASS_BACKEND=v1`: 1447 passed, 12 failed, the same
    12 as before C. Default backend: 1459 passed, 0 failed; every Reaver
    `Compiler.compile` result identical to `port/plan-v1` (Smith's
    recorder, tutorials on, Lesson06 deselected). Legacy backend: the
    changed test files pass (161).
  - Dwarf review of the v1 pin store (2026-12-29), fixed: a file is
    checked against its name when read (a swapped or edited seed was
    returned silently); a damaged file is rewritten by saving again, and
    writes `fsync` before `os.replace`; subpins are written in postorder;
    `resolve` uses an explicit stack (cold resolves of chains past ~20,000
    pins hit the recursion limit); a store keeps the format of the target
    current when it was made; `save_all` gives the manifest's (linked)
    ids, where `save` hashes the value as given; `build_manifest` links in
    the dict's own order, so aliases are named as in the silo. Tests:
    `tests/sanity/test_pin_store_v1.py`; each fix reverted fails one.
  - Open (Dwarf):
    - Under v1, hashing links, and linking runs top-level computations: a
      divergent one never returns and grows memory (`pin_ids`,
      `compute_pin_id`, `save`). The MCP server and Jupyter kernel run
      under v1 only in the test harness today; a step or time budget is
      needed before they do in earnest.
    - `link` sets marduk.v1's process-wide memoize flag and restores it;
      concurrent `link` calls can leave it on.
    - Saving each pin of a chain separately is quadratic (re-hashing);
      saving the whole linked program is not.
  - Smith review of stage C (2026-12-29, "qualified"), fixed:
    - The shadow job deselects the 12 tests #115 fixes, so a new v1
      failure turns it red (it was red already, so a 13th was invisible);
      still `continue-on-error`. The `#` comment must stay outside the
      folded `run:` scalar, where the shell would end the command at it.
    - `test_manifest_all_pins_resolve` resolves every manifest id from a
      store holding the build (it checked only that ids were hex).
    - `test_m20_syntax` and `compiler/test_driver` evaluated v1 output on
      the Reaver evaluator; they use `bevaluate` now.
    - The MCP prelude cache is per target.
    - Stale comments in `ci.yml` and `bootstrap/target.py`.
  - Open (Smith):
    - `reaver_only` keeps 335 tests off v1; with `evaluate`/`apply`
      routed through the backend, 328 of them pass on v1. Port them and
      narrow the marker to the few that need the Reaver form.
      *(Done 2026-12-29: 10 of the 11 modules evaluate through the
      backend and run v1 under `GALLOWGLASS_BACKEND=v1`; all 331 tests
      pass on legacy, Marduk and v1. Still Reaver: `test_emit_pla`
      (module), the legacy-seed round trips and the `(1 rhs body)` shape
      test in `test_codegen` (compiled under the Reaver target at the
      site), and the plain evaluator's depth-guard test. The shadow job
      runs the 10 modules plus `test_m20_syntax` and `test_driver`: 767
      passed, 12 deselected.)*
    - The `Core.List` jet-parity tests compare unjetted with unjetted on
      v1 (`dev/harness/v1.py` skips `Core.List.*` jets).
    - `test_tutorials.py` evaluates but is not in the shadow list.
    - No golden v1 hash or cross-process check in CI (two processes with
      different `PYTHONHASHSEED` agreed, locally).
  - Angel review of stage C (2026-12-29, "unsanctified" for b03903f),
    fixed in docs and code:
    - `emit_v1`: Reaver input is refused only in part (a gateway pin, or a
      let table below the top, which now raises `Untranslatable` naming
      the binding instead of a bare `ValueError`); other Reaver output can
      be read wrongly. `link` runs the program; without jets it can raise
      `PlanTooDeep` (not "time, not results").
    - `bootstrap/pin.py`: the hash per target, non-pin values (naturals,
      constructor values, partial applications) hashed as their pin, and
      that v1 PinIds run the program. The MCP server reports v1 link
      errors (`Untranslatable`, `PlanCrash`, `PlanDiverge`, `PlanTooDeep`)
      as stage `link`. A divergent snippet still hangs it (open, above).
    - `tests/reaver/` compiles for Reaver under every backend (it emits
      Plan Assembler); `tests/conftest.py` says what runs on v1 and where.
    - Stale wording in `dev/harness/v1.py`, `v1_oracle.py`, `emit_v1.py`
      (`Lowerer`), `mcp_server.py` ("blake3 hex"), this file, and
      `CLAUDE.md` (PinId hash and pin normalisation scoped by target; the
      v1 test command).
- **D:** the same in `Compiler.gls` (`cg_bapp`, `cg_quote_nat`, the let
  and op builders), checked by the GLS emitter against the Python one.
  *(2026-12-29, branch `port/v1-selfhost`.)* Design after the Poet and the
  Hobbit: the gate compares pre-link trees, not text; the builders take the
  dialect explicitly; only Python's `link` makes seeds.
  - `tests/compiler/test_selfhost_tree.py`: the self-host's
    `compile_program_in d` runs under the harness and its decoded trees
    must equal Python's `compile_program` under the same target, binding
    for binding. Fixtures: the 37 Phase G3 sources plus the v1 spelling
    cases of `test_target_v1.py` (globals in bodies, top-level matches,
    handlers with resume in each position). 105 passed, 2 strict xfails
    (tuple literals, which the self-host lacks), on Marduk and v1, about
    a minute. 29 of the 37 G3 fixtures differ between dialects. Each of
    these mutants fails it: no call flattening, no sharing, nested lets,
    raw globals, Reaver subst under v1, Elim z/m swap, wrong op arity.
  - `Compiler.gls`: CEnv carries the dialect (`cenv_dialect`;
    `compile_program_in`, `compile_program` = dialect 0); builders with
    no env take it as an argument. v1: `cg_bapp` flattens and shares,
    `cg_let` makes flat tables, `cg_const` quotes globals (and instance
    dicts) in bodies, `subst_v1` respells, ops and Elim are a new
    `POp gateway (name, arity)` marker, which the gate reads as
    `V1Target.prim` (a v1 op is a marduk value the self-host cannot
    build). `_NoV1` compares by reason. Reaver output unchanged except
    the bug fix below.
  - Found on the way, both predating v1:
    - Marduk harness jets for `Compiler.bytes_*` read unevaluated pairs
      as empty, so under the harness the self-host registered
      `external mod Reaver.BPLAN` items as `BPLAN.*`. Fixed on its own
      branch from master (`fix/marduk-pair-jets`), cherry-picked here.
      *(Superseded: #115 fixed the same bug in the jet wrapper, forcing to
      normal form; #119 now carries only the regression tests, and the
      native jets were dropped here when master came in.)*
    - Bootstrap codegen: in a match with a binary constructor arm, a
      unary constructor no arm names returns 0, not the wildcard
      (`match t { | Bone a b → 2 | _ → 7 }` gives 0 for `Uu 3`). It broke
      the self-host's Reaver resume substitution for handlers whose arm
      bodies hold pinned laws; `subst_reaver` now avoids the shape. Other
      `Compiler.gls` functions of that shape are not yet audited. Not
      fixed in the bootstrap.
  - `compiler/dist` regenerated (Python emit of the new source). Phase H
    on Reaver has not been run on it locally.
  - Open: no v1 check of the whole compiler. The self-host on
    `Compiler.gls` under the harness takes over 50 min, and there is no
    v1 runtime to run it on (Neoreaver does not exist yet, per Neal,
    2026-12-29); Reaver runs only the Reaver dialect. Until then,
    marduk.v1 under the harness is the only v1 evaluator.
  - Reviews of stage D (2026-12-29: Elf, Dwarf, Angel, Smith). Fixed:
    - The marker is `PPrim` (it sat beside the unrelated `POpTag`); its
      first field is the op space (66 BPLAN, 82 RPLAN). The emitters print
      `'!'` for it, as for `PMutual`; `compile_program_in` says emit takes
      dialect 0 only. The comment no longer says Python reads it.
    - One Elim builder, `cg_elim dia app_fn z m scr arity`
      (`cg_elim_reaver`, `cg_elim_v1`); `cg_build_op2` passes id. Dead
      code removed: `cenv_empty`, `cg_build_reflect_app`.
    - `cps_null_dispatch`'s body is the quote `(0 0)`, as Python's, not
      `<0>` (a Pin opcode pin Reaver cannot dispatch); `pure`/`run` now
      agree. This changes dialect 0 output for programs using `run`.
    - `pv_fun` comment: any unary constructor, PNat included, hits #120.
    - Gate: one test over both dialects; binding names compared in order;
      the op space checked in decode; negative control in each dialect,
      through a decoded `PPrim`; G3 collection asserts one source per test;
      new fixtures (two-op and partial handlers, `pure`/`run`, Core.PLAN
      and RPLAN externals) and three strict xfails per dialect (tuples, a
      handler arm using an outer parameter, typeclass instances). 116
      passed, 6 xfailed on Marduk (2 min) and v1 (1 min). Mutants killed:
      no flattening, no sharing, nested lets, raw globals, Reaver subst,
      Elim z/m swap, op arity, op space 0, `pure` in dialect 0, forwarding
      in dialect 0.
    - The shadow job runs the gate under `GALLOWGLASS_BACKEND=v1`; docs:
      `CLAUDE.md`, `compiler/COMPILER.md`, `tests/TESTS.md`, AUDIT D11(b),
      `tests/conftest.py`, `ci.yml`, `dev/harness/marduk.py`.
  - Declined (Elf), for now: a `Dialect` type instead of the Nat 0/1;
    `subst_v1` over a spine list instead of its mode argument; renaming
    `cenv_make`, `cg_make_gateway_prim`, the test module. Each is churn
    without a case that fails today; revisit if a third dialect appears.
  - Open after review:
    - The self-host differs from Python, in both dialects and before
      stage D, on: handler arms using outer parameters (compiled as 0;
      a silent miscompile); typeclass instance methods (law names,
      dictionary pinning); law-name hints for resume arms containing a
      match or if; mutual-SCC members with a nested let; self-calls from a
      `do`-continuation (Angel). Only the first two are fixtures.
    - An extern used as an instance method gives a bare op where Python
      has `P(op)`; same value after `Reader`, but a fixture would fail.
    - The gate has not run in CI: `ci.yml` triggers on PRs to master, and
      the stack's PRs (#116, #117) have no checks. It adds about 2 min to
      the harness job on Marduk.
    - `compiler/dist/MANIFEST.json` names Phase H as its verification;
      Phase H has not run on this seed (it will on the PR to master). The
      seed equals Python's emit of the source (reproduced three times
      with different `PYTHONHASHSEED`s, Smith). The 12 #115 failures remain
    under `GALLOWGLASS_BACKEND=v1`.

## Not yet covered

- Tests that call `dev.harness.plan`/`bplan` directly (most of
  `tests/bootstrap`, `tests/prelude/test_core_nat.py`, ...) do not go
  through the backend switch and were not run on v1. *(Stage C: they are
  `reaver_only` and compile for Reaver under every backend; see below.)*
- RPLAN (I/O) has no v1 translation; `Trace` returns its second argument.
- `Equal` is not mapped (`nat_eq` returns Bool, `Equal` normalises any value).

## Log

- 2026-12-23: probe backend written; findings 1-5 above.
- 2026-12-23: design experiments recorded (pin-all, FQ names, body sites, seeds).
- 2026-12-24: planchez cross-check; `V1_PLANCHEZ_JETS` experiment.
- 2026-12-24: lowering pass `bootstrap/emit_v1.py`; vendor marduk 0.3.0; v1 shadow CI job.
- 2026-12-24: review fixes (sharing, pins, opcode pins, Law arity, root pin, .plan text, CI).
- 2026-12-24: codegen targets: stage A (Reaver, byte-identical) and stage B (V1Target, seed-identical to the oracle).
- 2026-12-25: stage B review fixes (const, subst, link_with, oracle cases).
- 2026-12-25: stage C part 1 (Reader in emit_v1, Lowerer to tests, v1 default target in the harness).
- 2026-12-29: stage C part 2 (v1 PinIds and pin store, backend-neutral prelude tests, reaver_only marker).
- 2026-12-29: stage C review fixes (Dwarf, Smith, Angel): checked pin store, save_all, shadow job deselects the #115 tests, docs; default 1469 passed, v1 1457 passed + the 12 known.
- 2026-12-29: reaver_only narrowed to test_emit_pla; 10 modules ported to the backend. Legacy backend, full suite: 2 failures in test_m12_effects (self-call through an effect), the same on master a6a7f48; CI does not run legacy.
- 2026-12-29: stage D kill tests. On 9 G3-style fixtures, the trees from GLS compile_program, run under the Python harness, equal the trees from Python compile_program on both the marduk and v1 backends (~0.1–0.2 s each; the negative control is unequal). The same check on all of Compiler.gls did not finish in 50 min under the harness, so whole-compiler checks stay on Reaver for now. Ruled out a CEnv dialect flag: 23 of the 39 GLS functions that build bodies have no CEnv in scope.
- 2026-12-29: stage D on `port/v1-selfhost`: the self-host spells v1 bodies; tree gate 105 passed, 2 xfailed, on Marduk and v1. Default suite 1575 passed (before the dist refresh, only the 2 seed checks failed); v1 suite the 12 #115 failures plus those 2.
- 2026-12-29: PR #119 (Marduk bytes jets, from master) and issue #120 (bootstrap unmatched-unary miscompile) opened. No v1 runtime yet (Neoreaver), so whole-compiler v1 checks wait for it or a faster harness.
- 2026-12-29: stage D reviews (Elf, Dwarf, Angel, Smith) applied; see the stage D notes. The CEnv flag ruled out in the kill tests was the flag alone; the design carries the dialect in CEnv and as an argument where no env exists.
- 2026-12-29: draft PR #121 (stage D, stacked on #117); #119 updated (marduk.py docstring); issue #122 (self-host handler arms lose outer parameters).
- 2026-12-29: #115 merged into master; master merged into `port/plan-v1` and `port/v1-body-builders`. The shadow job's 12 deselects are gone; #115's Plan Assembler emitter tests compile their inputs under the Reaver target (`_compile_for_plan_asm`), since the emitters print Reaver's PLAN only. Full suite 1474 passed on Marduk and on v1; shadow command 784 passed.
- 2026-12-30: the `plan-v1-shadow` job is gating (`continue-on-error` removed; job id kept, display name now "PLAN v1 (marduk.v1)"). It ran green locally with nothing deselected: 784 passed.
