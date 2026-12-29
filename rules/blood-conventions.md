---
description: Blood language conventions — naming, refinement/view types, Option over nullable, the needs/provide effects system, structured concurrency (all/race/race_ok/scope), @derive over hand-rolled serialization, testing with property tests and model checking. Fires on `**/*.blood`, `**/package.blood`, `**/workspace.blood`.
paths:
  - "**/*.blood"
  - "**/package.blood"
  - "**/workspace.blood"
---

# Blood Conventions

> Blood (blood-lang.org, source at `github.com/anomalyco/blood`) is a systems language with refinement types, view borrowing, an explicit effects system (`needs`/`provide`), and built-in model checking. **The language is pre-alpha.** Syntax and stdlib shape can churn between releases; prefer `blood --help` and the installed stdlib headers over what this rule claims when the two disagree, and update this rule when the authoritative source shifts.
>
> This rule covers only what is specific to Blood. For cross-language rules — algorithmic complexity, defensive assertions, lint suppression, black-box testing — the always-on references in `CLAUDE.md` still apply.

## Principles

- **Make effects explicit.** Every function that touches the filesystem, clock, network, randomness, or any other ambient resource declares it in a `needs` clause. Do not smuggle effects in through globals, module-level state, or a thin wrapper that hides the real dependency — the point of the system is that tests can swap implementations, and hidden effects defeat that.
- **Borrow by default, own when you must.** Return `view T` whenever the caller only reads; only return owned `T` when the function produces a value that must outlive the inputs. The compiler proves `view` cannot outlive its source, so there is no lifetime-annotation tax to pay.
- **Prove invariants in the type.** When a value has a bounded range, wrap it with a refinement type (`type Month = u8 where self >= 1 && self <= 12`). Pushing the check into the type turns "forgot to validate" into a compile error.
- **Structured concurrency only.** Use `all { .. }`, `race { .. }`, `race_ok { .. }`, and `scope(max_concurrency: N) { .. }`. Do not reach for ad-hoc fork-and-forget — a `fork` without a `scope` leaks tasks that the compiler and the runtime cannot reason about.
- **Trust the verifier.** When a `view`, `needs`, or borrow error fires, fix the design rather than casting around it. Blood's safety is compile-time; there is no `unsafe` escape hatch in user code, and reaching for one is a signal the shape is wrong.
- **Derive, don't hand-roll.** JSON, CLI parsing, SoA layout, and HTTP service definitions all have `@derive` macros. Writing them by hand is both more verbose and loses the compile-time guarantees the macros provide.

## Project layout

```
my-project/
├── package.blood           -- package manifest
├── src/
│   └── main.blood          -- entry point (binary) or lib.blood (library)
└── tests/                  -- optional; `test` blocks may also live alongside source
```

Multi-package repos add a `workspace.blood` at the root; member packages each keep their own `package.blood`. This layout is what `blood new <name>` scaffolds — do not invent a different one.

## Naming

| Kind | Convention | Example |
|---|---|---|
| Types, structs, enums, type aliases | `PascalCase` | `Observation`, `Vault`, `Month`, `IoError` |
| Enum variants | `PascalCase`, dot-accessed when context is clear | `.East`, `.Err`, `.Proved` |
| Functions, methods | `snake_case` | `save_note`, `write_atomic`, `try_explore` |
| Variables, parameters, fields | `snake_case` | `path`, `max_concurrency`, `interlock` |
| Modules, submodules | `snake_case`, dot-separated | `std.sys.Fs`, `std.sim.SimDisk` |
| Constants | Follow the surrounding kind — a module-level typed constant is `snake_case`; a type-level variant is `PascalCase` |

Do not stutter the module in a type name (`std.Json.JsonValue` is wrong — it is `std.Json.Value`). Do not prefix types with `T` or interfaces with `I`.

## Types

### Refinement types

Prefer a refinement over an untyped primitive whenever the value has a real constraint:

```blood
type Month = u8 where self >= 1 && self <= 12
type NonEmpty<T> = [T] where self.len() > 0
```

Compile-time literals are checked at the construction site; runtime inputs go through `.check()`, which returns a `Result` and must be handled.

### View (borrowed) types

Return `view T` when the result is a reference into one of the inputs:

```blood
fn longer(x: str, y: str) -> view str {
  if x.len() >= y.len() { x } else { y }
}
```

Do not annotate lifetimes — the compiler infers them. If the compiler refuses a `view` return, the correct response is usually to return an owned value or to tighten the input's lifetime, not to fight the inference.

### Option and Result

- `Option<T>` for *expected-absent* values (an optional field, a lookup that may miss).
- `Result<T, E>` for *fallible* operations; the function signature spells out which errors via `fails { .. }`.
- The `?` operator propagates errors; prefer it over explicit `match` on `Result` unless the handler is substantive.
- `try <expr>` evaluates a fallible expression without propagating — use it in tests that assert on the error case (`let saved = try save_note(..); assert saved is .Err`).

## Effects: `needs` and `provide`

Every function that depends on an external capability declares it:

```blood
fn save_note(path: str, body: [u8]) -> u64
  needs { std.sys.Fs, std.sys.Clock }
  fails { std.sys.IoError }
{
  let ts = std.sys.Clock.now()
  std.sys.Fs.write_atomic(path, body)?
  ts
}
```

Rules:

- **List every capability a function transitively needs** — the compiler checks this; do not try to launder a `Clock` dependency through a helper to keep the signature short.
- **Tests inject replacements via `provide`:**

  ```blood
  test "save a note" {
    provide { std.sys.MemFs, std.sys.Clock.Fixed } {
      assert save_note("/a.txt", b"hi")? == 0
    }
  }
  ```

- Do not write a parallel "test mode" branch inside the function — the whole point is that production code stays unchanged and the test supplies different implementations for the same capabilities.
- `fails { .. }` is part of the contract. Widening it is a breaking change for callers that exhaustively match; narrow it only when the body actually cannot produce the removed error.

## Concurrency

Blood's concurrency is structured — every forked task is scoped to a block that joins or cancels it. Pick the primitive by what "done" means:

| Primitive | Semantics |
|---|---|
| `all { .. }` | Fork all branches; wait for every one to complete; propagate the first error. |
| `race { .. }` | Fork all branches; the first to finish wins; cancel the rest. |
| `race_ok { .. }` | Fork all branches; the first *successful* result wins; ignore failures until all branches fail. |
| `scope(max_concurrency: N) { .. }` | Scope block that caps parallelism to `N`; all `fork`s inside auto-join at block exit. |

```blood
let (a, b, c, d) = scope(max_concurrency = 2) {
  let a = fork { fetch(.East)? }
  let b = fork { fetch(.Eu)? }
  let c = fork { fetch(.West)? }
  let d = fork { fetch(.Asia)? }
  (a.join(), b.join(), c.join(), d.join())
}
```

Do not call `fork` outside a `scope`, `all`, `race`, or `race_ok` block. The compiler will refuse — resist adding `unsafe`-style workarounds, and instead widen the scope to cover the caller.

## Metaprogramming (`@derive`)

Use the built-in derives rather than hand-writing the boilerplate:

```blood
@derive(std.Json)
struct Observation {
  @std.Json(rename: "target")
  name: str,
  @std.Json(omit_empty: true)
  crater: Option<str>,
}
```

Common derives:

- `@derive(std.Json)` — JSON encode/decode with per-field attributes (`rename`, `omit_empty`, `flatten`).
- `@derive(cli.Command)` — CLI argument parsing from a struct.
- `@derive(std.SoA)` — structure-of-arrays layout for cache-friendly iteration.
- `@derive(http.Api)` — HTTP service wiring from a trait-shaped definition.

If a derive almost-but-not-quite fits, prefer attribute customization (`@std.Json(..)` on the field) over abandoning the derive and writing it by hand.

## Testing

Blood's test story has three layers; use the smallest that catches the bug.

### Example tests

Named by behavior, not by function. Prefer sentences the failure message can quote:

```blood
test "save a note" {
  provide { std.sys.MemFs, std.sys.Clock.Fixed } {
    assert save_note("/a.txt", b"hi")? == 0
  }
}
```

### Property tests

Randomized inputs with automatic shrinking to a minimal counterexample. Reach for these whenever the invariant is universal ("for all X, Y holds") rather than illustrative:

```blood
test "a locked balance never decreases"
  (seed: u64, mut random: std.Tape)
{
  let mut v = Vault { balance: 0, locked: false }
  for _ in 0..random.pick(10) {
    let before = v
    apply(mut v, random.draw<Action>())
    assert v.balance >= before.balance
  }
}
```

### Model checking

For state machines with a finite reachable state space, use `verify.spec` to prove the invariant across every reachable state — not sample it:

```blood
test "both doors must never be open together" {
  let lock = Airlock { interlock: false }
  let model = verify.spec<Airlock, State, Action>(lock)
  let report = model.try_explore(.{ name: "airlock" })
  assert report.verdict is verify.Proof.Proved { .. }
}
```

Guidance:

- Example tests for happy paths and specific regressions.
- Property tests for algebraic laws, round-trips, and invariants that must hold universally.
- Model checks for protocol correctness (locks, state machines, handshakes) — they prove rather than sample.
- Every test that touches an effect declares it with `provide { .. }`; a test that quietly inherits the real filesystem is a bug.

## Memory and performance

- No `unsafe` in user code. Bounds checks, SIMD, borrowing, and loop vectorization are the compiler's job.
- Use `std.simd` types (`u8x32`, etc.) directly — the compiler proves alignment and length.
- Prefer slice operations (`data[pos..]`, `.any { .. }`) over hand-rolled loops when both are available; the slice form carries more information for the optimizer.
- Incremental compilation reuses type info across body changes — do not disable it to "force a clean build" unless chasing a compiler bug.

## Tooling

- `blood new <name>` — scaffold a project. Do not hand-roll the layout.
- `blood test` — run the test suite (example, property, and model-check tests all).
- `blood run` — build and run the entry point.
- Follow the compiler's warnings; silencing one needs the same bar as any other lint suppression (see `rules/lint-suppression.md`).

## Unknowns (as of pre-alpha)

The following are **not documented on the landing page or main README** at the time of writing — defer to the compiler/formatter/linter output rather than guessing:

- **Comment syntax** — if a formatter emits one form, match it; do not sprinkle a second form alongside.
- **Visibility modifiers** (public/private/crate-scoped) — the exact keyword and defaults have not been pinned down publicly.
- **Trait/interface syntax** — `@derive(http.Api)` hints at a trait-shaped mechanism, but the authoring syntax is not spelled out.
- **Formatter / linter CLIs** — if `blood fmt` or `blood lint` exist, prefer their output over handwritten style; if they do not, keep style changes conservative and consistent with the file.

When you discover authoritative answers (from the installed toolchain, the compiler source, or an official doc update), update this rule rather than scattering the knowledge across individual files.
