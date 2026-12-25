# Linux x86_64-Only Support Design

## Intent

Make the compiler's supported target match the project's Linux x86_64 direction. Remove unsupported Windows-specific handling and ARM assembly/backend paths, while preserving the general C-style preprocessor needed by existing source and standard-library code. Windows is not a supported host, but the compiler will not add a host-OS guard; it can still be invoked wherever Python permits.

## Goals

- Limit inline assembly and generated objects to Linux x86_64 ELF.
- Remove ARM64 and Mach-O backend branches, CLI choices, standard-library implementations, and claims of ARM/Mach-O target support.
- Remove the Windows `AMD64` normalization and its Windows-specific regression test. Do not add a Windows host-OS guard.
- Keep generic `#include`, `#define`, conditional-compilation, and `defined(...)` processing. Replace architecture-selection conditionals in the shipped standard library with the single supported x86_64 implementation.
- Keep macOS-hosted container workflows when they build/run the Linux x86_64 container image; this is host tooling, not macOS or ARM target support.

## Non-goals

- Removing the general C preprocessor or changing C11 preprocessing behavior.
- Removing generic Windows ignore patterns from `.gitignore`; they are templates, not compiler support.
- Removing macOS-hosted container development workflows that target Linux x86_64.
- Reworking unrelated code generation, type lowering, or optimizer behavior.

## Approaches

1. **Linux x86_64 target cleanup (recommended):** Remove ARM/Mach-O target code and Windows-specific accommodations; simplify the standard library to x86_64 implementations; retain generic preprocessing and Linux-container host workflows. This matches the documented target without breaking unrelated preprocessor behavior.
2. **Remove the whole preprocessor:** Delete conditional/macro processing as well as architecture selection. This would require changes to existing C header handling and is broader than platform support, so it is not recommended.

## Design

- The compiler's assembly configuration and CLI expose only x86_64 Linux ELF. Retain existing target/format flags with only their supported values (`x86_64` and `elf`); invalid command-line values are rejected by argument parsing. Unsupported ARM/Mach-O source syntax produces a clear diagnostic rather than falling through to an assembler branch.
- Remove ARM64 code paths from assembly generation and assembly display, and remove ARM-only standard-library source files. Keep only the x86_64 implementation and remove its now-unnecessary architecture-selection wrappers.
- Keep the generic preprocessor API and behavior. Do not define ARM or Windows architecture macros. Define/use only `__x86_64__` as the supported target macro; remove generated-C architecture conditionals that only existed to vary behavior for ARM.
- Remove the Windows `AMD64` test and host-case normalization. Do not add a separate host-OS rejection; the compiler may still be invoked from a macOS container workflow that produces Linux artifacts.
- Update repository platform guidance and assembly/stdlib documentation to describe Linux x86_64 ELF only, distinguishing target support from host container tooling.
- Replace tests that assert ARM acceptance with tests that assert ARM/Mach-O is rejected. Preserve tests for Linux x86_64 assembly and generic preprocessor directives. Run all `.ix` fixtures except `window_rect.ix`, which requires SDL2 headers, and retain expected-failure checks.
- Preserve current Makefile container target names and invocation behavior; those targets produce Linux x86_64 artifacts and are not compiler target support.

## Validation

- Python unit tests, including focused parser/preprocessor/backend tests.
- `pyflakes` and `git diff --check`.
- Compile every applicable `.ix` fixture and verify expected rejections.
- Verify CLI help and generated assembly/backend behavior accept x86_64 Linux ELF and reject ARM/Mach-O.
