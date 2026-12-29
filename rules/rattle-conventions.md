---
description: Rattle language conventions — Rust-like dependently-typed language with requires/ensures contracts, AnTT proofs, linear types, no-overflow/no-bounds-at-runtime semantics, Bazel-based build, and formatter idempotence. Covers the two dialects (`.rt` plain Rattle vs `.rs` Rust dialect), AnTT notation (`≡` `×` `⊎` `→` `ℕ` `ℤ`), and the proof-authoring workflow. Fires on `**/*.rt`, `**/*.antt`.
paths:
  - "**/*.rt"
  - "**/*.antt"
---

# Rattle Conventions

> [Rattle](https://github.com/anthropics/rattle) is a Rust-like, dependently-typed language with end-to-end verification and a verified backend. **It is a research preview, is not maintained, is not security-audited, and supports only x86-64 Linux with AVX2.** Do not use it for production or for verifying untrusted code, do not promise behavior on other platforms, and do not open PRs against the upstream repo — it is not accepting contributions.
>
> Contracts and proofs are written in AnTT, a companion dependent type theory. AnTT files (`.antt`) live under `specs/`, `proofs/`, and `lemmas/` in each crate. This rule covers both Rattle source and the AnTT text that surrounds it. For cross-language rules — algorithmic complexity, defensive assertions, lint suppression, black-box testing — the always-on references in `CLAUDE.md` still apply.

## Principles

- **Prove where the type system cannot.** Overflow, divide-by-zero, shift-out-of-range, index-out-of-bounds, slice-out-of-bounds, narrowing casts, and float-NaN are *proof obligations*, not runtime checks. If the compiler leaves a goal open, the correct response is to prove it, strengthen a precondition, or switch to a wrapping/saturating variant — not to paper over it.
- **A crate's promise is its contracts, its `specs/`, and its Bazel rule.** Nothing else. Proofs are checked for you by AnTT; a reader never has to open `proofs/` to understand what a function guarantees. Keep contracts explicit and complete — do not rely on code comments to carry obligations the compiler should know about.
- **Linear by default.** A value with no `Drop`/`Copy` must be consumed exactly once. Do not reach for `#[derive(Drop)]` on every type to get Rust-like ergonomics; the linear discipline is the point of the design on types that model resources, protocols, or capabilities.
- **`unsafe` is verified, not trusted.** An `unsafe` block is where the borrow checker stops carrying the proof — the proof continues in the logic. Do not use `unsafe` as an escape hatch, and when adding one, expect to write a [by-hand proof](https://github.com/anthropics/rattle/blob/main/rattle/docs/BY_HAND.md) in separation logic.
- **Confinement is part of the contract.** `#[total]`, `#[never_panics]`, and `#[unconfined]` are obligations that propagate through callers. Widening a function from `#[total]` to `#[unconfined]` is a breaking change for every caller, even one that never observed the stronger behavior. Choose the strongest effect the function actually needs; do not default to `#[unconfined]` just because it's easier.
- **Format with the tool, not by hand.** The formatter's output is checked against a proven spec that preserves tokens, comments, and syntax. Hand-formatting is noise against that spec.

## Crate layout

```
my-crate/
├── BUILD.bazel          -- rattle_library / rattle_binary rule; the crate's name is the rule's
├── src/
│   ├── lib.rt           -- library root (or main.rt for a binary)
│   ├── module.rt        -- plain Rattle code + contracts
│   └── helper.rs        -- Rust-dialect code (no contracts allowed)
├── specs/
│   ├── Lib.antt         -- AnTT definitions that contracts import (`specs.name`)
│   └── Impls.antt       -- handwritten trait-impl specs (Ord, PartialEq, ...)
├── proofs/
│   ├── Lib.antt         -- proofs of the crate's goals
│   ├── Invariants.antt  -- loop invariants and termination measures
│   └── Impls.antt       -- proofs of trait laws
└── lemmas/              -- proofs that other crates may import, listed by specs/Lemmas.antt
```

Rules:

- The crate's name comes from the Bazel rule, not the folder, and must not be a keyword. A second rule over the same source (e.g. an `o3` build) is named `NAME.o3`.
- A Bazel package takes that package's `src/`, `specs/`, and `proofs/` by default — do not share one folder across a library and its binary; give each a package of its own.
- In `specs/`, `proofs/`, and `lemmas/`, every folder `NAME/` requires a sibling file `NAME.antt` listing its children with `pub mod`. `proofs/Invariants.antt` is the one exception.
- Pin the target explicitly: `#![targets("x86_64-linux")]` in the crate root. Without it, goals must hold for a 32-bit `usize` too, which breaks a lot of otherwise-correct code.

## Dialects: `.rt` vs `.rs`

| File | Semantics |
|---|---|
| `.rt` plain Rattle | Linear-by-default; overflow/bounds/NaN are proof obligations; contracts allowed; the whole language. |
| `.rt` with `#![dialect(Rust)]` | Rust-like: overflow panics, NaN allowed, every declared type is droppable. Proves memory safety only. |
| `.rs` | Same as `#![dialect(Rust)]`, and **contracts are refused.** Handwritten `Eq`/`Ord` impls still go in `specs/Impls.antt` and `proofs/Impls.antt`. |

Guidance:

- Starting from Rust? Begin in `.rs`. The compiler proves memory safety without you writing a contract or a proof — this is the point of the dialect.
- Adding a first contract to a large `.rs` file? Move the single function or type into a new `.rt` file instead of flipping the whole file.
- Unconfined crate trap: a root that is `.rs` or has `#![dialect(Rust)]` with a macro-written `main` makes **every** uncontracted function in the crate `#[unconfined]`, and confined code can't call any of them. If a library needs to be callable from confined code, give it a plain root (`mod all; pub use all::*;`) with the dialect attribute inside `all`.
- The two dialects can call each other, but the plain side has to supply the proofs the Rust side skips.

## Contracts

```rattle
#[total]
pub fn max(x: u8, y: u8) -> u8
    ensures { result ≡ specs.larger x y }
{
    if x < y { y } else { x }
}
```

Clauses go after the signature and any `where`, in any order. Text inside the braces is AnTT and is never executed.

| Clause / attribute | Meaning |
|---|---|
| *(no contract)* | No undefined behavior, no IO except through arguments or a static. May panic, may not return. |
| `requires { P }` | Every caller must prove `P`. Not checked at runtime. |
| `ensures { Q }` | `Q` holds if the function returns. |
| `requires io { .. }` / `always io { .. }` / `ensures io { .. }` | Preconditions / invariants / postconditions on the caller's system-call log. |
| `requires* { .. }` / `ensures* { .. }` | Raw-memory footprint. Needs a by-hand proof in separation logic. |
| `canceled { .. }` | On an `async fn`: holds if the future is dropped before completion. |
| `total_if { .. }` / `panics_only_if { .. }` | Conditional totality / panic-freedom. `panics_only_if { ⊥ }` means "never panics". |
| `spec { .. }` | A `limited_to`-style bound on what the function may do. |
| `#[total]` | No panic, terminates, no IO (and therefore no blocking syscalls). |
| `#[never_panics]` | No panic, but may do IO and may run forever. |
| `#[unconfined]` | May exit, may do any IO. Can't have `ensures`. Needed for `main` that calls `println!`. |
| `#[partial]` | Opts out of a crate-level `#![total]`, including on `main`. |

Guidance:

- A named clause (`ensures name { .. }`) lets callers refer to that specific postcondition — pick a name instead of letting goals default to `.ensures.value`.
- Clause bodies see `self.now` (for `&self`) or `self.old`/`self.new` (for `&mut self`); use them to describe change, e.g. `ensures { self.new ≡ self.old ++ [ value ] }`.
- Generic `#[total]` / `#[never_panics]` assume the same of every trait-method bound, including methods never called. If the function calls none of them, write `total_if { ⊤ }` and `panics_only_if { ⊥ }` to free callers from proving the bounds.
- Closures inherit the crate's default mark. To let a closure panic inside a `#![never_panics]` crate, give it its own `panics_only_if { ⊤ }`.
- Pick the strongest confinement the function actually needs. Promoting `#[total]` → `#[unconfined]` later is a breaking change for callers.

## AnTT notation in contracts

| Written | Means |
|---|---|
| `≡` | equality |
| `×` | logical AND |
| `⊎` | logical OR |
| `→` | implies |
| `⊤` / `⊥` | true / false |
| `ℕ` | natural number (`u8`..`u64`, `usize`) |
| `ℤ` | signed integer (`i8`..`i64`, `isize`) — has its own ops: `x <ℤ pos 100`, `x +ℤ pos 1`; write `-5` as `pos 0 -ℤ pos 5` |
| `specs.name` | the crate's own AnTT definitions (from `specs/Lib.antt`) |
| `types.LIMIT` | compiler-generated type definitions |
| `result` | return value (in `ensures`) |
| `x.now`, `x.old`, `x.new` | current / pre-call / post-call view of a reference |
| `f x y` | function application — no parens, AnTT-style (= `f(x, y)` in Rust) |
| `λ x. body` | anonymous function (= `|x| body`) |

AnTT applies functions without parentheses; `specs.larger x y` is not `specs.larger(x, y)` — it's three tokens. Watch for this when translating a Rust-shaped expression into a clause.

**Reserved words need marks.** A parameter whose name collides with AnTT must be written `«name»` in the contract and `proofs/`:

```
data record module package open elim axiom
abbrev unfold unfolding unfoldable ruleset
mutual infix infixl infixr
Type coe fcoe tcoe com hcom
```

A proved function's parameter cannot be named `deriving` under any syntax.

## Types

Rattle has three kinds, which differ in scope-exit behavior:

- **Linear (the default)** — must be consumed exactly once. Letting a value go out of scope is a compile error. Use for resources, protocols, capabilities.
- `Drop` — affine, like Rust. Add `#[derive(Drop)]` to let a value go out of scope; implement `fn drop(&mut self)` for a destructor. A `Drop` type cannot have a linear field.
- `Copy` — freely duplicable via `memcpy`, no destructor.

Generic code that drops a `T` needs a `T: Drop` bound; without one, the borrow checker refuses the drop. Linearity does not rule out leaks — a value trapped in a static or an `Rc` cycle still counts as "not dropped" rather than "leaked."

**Operators that need proofs** (write `wrapping_add` / `saturating_mul` / `checked_sub` to skip the proof):

| You write | You prove |
|---|---|
| `a + b`, `a - b`, `a * b`, `-a` | No overflow. |
| `a / b`, `a % b` | `b ≠ 0` and no overflow. |
| `a << n`, `a >> n` | `n` is non-negative and less than `a`'s bit width. |
| `a[i]`, `&a[i..j]` | Index/range is in bounds (and lands on a char boundary for `str`). |
| `n as u8` | The value fits. `usize` is 32-bit unless the crate pins `x86_64-linux`. |
| `f32` / `f64` arithmetic (not `mul_add`, `hypot`, etc.) | The result is not NaN. Use `std::num::MaybeNan<f64>` if NaN is acceptable. |

A panic aborts with `SIGILL` — there is no unwinding, no destructors run. A stack overflow aborts with `SIGTRAP`. `panic!` and `assert!` print a message only in the Rust dialect.

## Writing proofs

Proofs are AnTT values of the compiler-generated goal record:

```antt
from RattleGenerated.Prelude use ThisTarget
mod proofs ⦃this_target : ThisTarget⦄ where

use Rattle.a.crate.needs as needs
from std.Logic use inl, inr

pub max {𝓁} : needs.max-needs {𝓁}
max = record { returns = λ known. elim known.if-x-y.branch
  [ inl way ↦ grind_qf
  | inr way ↦ grind_qf
  ] }
```

Guidance:

- **Start with `?`.** Write `?` for any unfinished proof; the next build prints the goal and the facts in scope. Do not guess the form — read what the compiler asks for.
- **Set a default tactic** in `proofs/Lib.antt`:
  ```
  pub from Rattle.core.specs.Lemmas.Auto use auto as default_tactic
  ```
  It attempts every goal you don't prove explicitly. `grind_qf` is the standard first try for arithmetic + equality goals.
- **Hoist a shared fact with `prove!`** instead of re-proving it in every goal:
  ```rattle
  let (left, right) = (a / 2, b / 2);
  prove! { left + right < 256 };
  ```
  Later goals can reach it as `known.prove`.
- **Loops and recursion** need an invariant (holds every iteration) and a measure (decreases every iteration). Both live in `proofs/Invariants.antt`.
- **Raw pointers** require a by-hand proof in separation logic — do not reach for them casually.
- **Axioms are opt-in and crate-level.** List `Prim.Axiom.lem` (excluded middle) / `Prim.Axiom.ac` (choice) in the Bazel rule's `axioms` attribute; every downstream crate must list the same ones. A crate cannot define its own axioms.

## Bazel rules and iteration

```starlark
load("@rattle//bazel:rules.bzl", "rattle_binary")

rattle_binary(
    name = "program",
    deps = ["@rattle//library/std"],
)
```

Common attributes:

| Attribute | When to set |
|---|---|
| `o3 = True` | Release build. Default is dev. |
| `whole_program = True` | With `o3`, optimize all crates together. |
| `profile = "..."` | PGO file for `o3`. |
| `const_eval = True` | The crate has a constant, static, or `thread_local!` that calls into another crate (e.g. `AtomicUsize::new(0)`). |
| `proved = False` | Skip proofs for this crate and its deps. No proved crate may depend on it. |
| `unproved = [...]` | Modules whose proofs are skipped; everything else still verifies. |
| `axioms = [...]` | Allow specific AnTT axioms (must be listed by every downstream crate). |
| `logic = "..."` | A `rattle_logic` target when specs or proofs import other AnTT libraries. |
| `sliced = True` | Trim verdicts to reached items — faster for a large library. |

Iteration:

- `bazel run //PACKAGE:NAME.dev` — recheck only what changed; no verdict. Narrow with `-- --only PREFIX`.
- `bazel run //PACKAGE:NAME.tests.dev` — same for tests.
- `rattle build --unproved` — skip proofs, work without Bazel. Add `--incremental` for Enter-to-rebuild, `--watch` for file-change rebuilds. **Makes no guarantees, even for safe code** — use for iteration only.
- `rattle build --unproved` patches the executable, so bytes differ from a fresh build but behavior matches. Full builds still need Bazel.

Go by Bazel's **exit status**, not by whether `bazel-bin/PACKAGE/NAME` exists — the binary from the last successful build persists after a failed one.

## Tests

- `#[test]` functions are verified like any other function in a proved crate. List them in `unproved_tests` on the Bazel rule only when you deliberately want to skip their proofs.
- Dependencies used only by tests go in `test_deps`, not `deps`.
- A test that calls a function with `io` clauses must open its own IO permission: `always io { ⊤ }` in the test's clauses.

## Formatter

```sh
bazel run //tools/format/cli:rattle_format -- FILE..
```

The formatter's output is checked against a proved spec: input tokens, comments, and abstract syntax are preserved; commas and whitespace may change. **Format is idempotent** (format twice → no change), and the spec forbids sorting or merging imports and reflowing AnTT text or macro arguments.

Guidance:

- Do not hand-format Rattle. If the formatter produces something you don't like, either (a) use `#[rattlefmt::skip]` on the offending item (opts out of the proven spec, falls back to tested-only behavior) or (b) restructure the code.
- The formatter cannot reflow AnTT inside a clause — long AnTT clauses have to start below their `{`, so break them at logical boundaries (`×`, `→`, equality steps).
- A file that starts with a BOM or `#!` line is refused — strip those.
- Mixed line endings (CRLF inside a comment) are a known limit — stick to LF.

## Standard library notes

- `Mutex<T>` by default may deadlock. `Mutex<T, Leveled>` with lock levels gets you the deadlock-freedom proof, but only if `main` is `#[total]`.
- `Relaxed` atomics behave like acquire/release — stricter than Rust.
- `lock()` and `join()` return the value directly — no `.unwrap()` needed.
- `str`, `[T]`, and `dyn Trait` are not types themselves; pointers like `&[T]` and `Box<dyn Trait>` are two-word library structs. A generic item accepts them only with explicit support.
- `Simd<T, N>` operations don't need proofs — integer lanes wrap, float lanes may be NaN, divide-by-zero still panics.

## Limitations to design around

The compiler is a research preview. Expect these — do not treat them as bugs:

- **No procedural macros, no build scripts, no package manager.** Everything goes through Bazel.
- **No `static mut`, `union`, `repr(packed)`, `repr(C)` on enums, `asm!`, `core::arch`, `include_bytes!`.**
- **No `mmap`, no `io_uring`.** `os::linux` has a subset of syscalls.
- **Functional contracts for most of `std` are missing** — you can prove safety, but not what an iterator yields.
- **FFI calls take their contract as an axiom.** A program that foreign code calls into needs `proved = False`.
- **Proof generation is incomplete.** Some safe code can't be proved by the current compiler, and very large functions or crates can exceed AnTT's step limit (raise `proof_megabytes` / `threads` / `large` on the rule).
- **Executables have function names but no line or unwind tables** — profiler and debugger output shows inlined functions under the caller's name.

When the compiler asks for something the current docs don't cover, prefer reading `compiler/proving/statements/README.md`, `compiler/proving/derivation/README.md`, and the per-module READMEs under `library/` in the upstream repo over inventing syntax.
