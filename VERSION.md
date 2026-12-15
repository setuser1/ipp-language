0.021.09

i++ compiler version (X.XXX.XX)

---

# Format:
##   X    major: 0 while pre-stable; becomes 1 only at 1.000.00 (gates below)
##   XXX  shipped language features + stdlib modules (counted below)
##   XX   immediate patches in the current cycle (resets to 00 on release cut)

### XXX counts only IMPLEMENTED user-facing language features and stdlib
### modules, one per distinct capability. Toolchain internals (lexer /
### parser / codegen stages, packaging, editor extension) and raw commit
### counts do NOT count. Documentation-only / unimplemented features do
### not count.

---

## Current XXX = 21
###   Language features (18):
###     1  C11 primitive types
###     2  Pointers
###     3  Arrays (multidim, initializers, designators)
###     4  string (first-class, auto-managed)
###     5  auto (inferred type)
###     6  dynam arrays (push/pop/remove)
###     7  len() builtin
###     8  Plain structs (incl. string/dynam members)
###     9  Unions
###     10 Enums
###     11 typedef (+ size_t aliases)
###     12 Storage qualifiers + sizeof
###     13 Control flow (if/else/while/do/for/switch/case/default/break/continue/return/goto)
###     14 Functions (definitions, calls, prototypes, variadic, casts)
###     15 Heap allocation (allocate/free)
###     16 Inline assembly (x86_64 Linux NASM blocks)
###     17 Namespaces (space declaration, @ access)
###     18 Selective imports (using/expose, used-only insertion)
###   Standard library (3): iodine printd/printfs; iodine string/streamer
###     libs; plus fork (pr138-fork) stdlib additions.

---

## Not counted (not yet implemented, per AGENTS.md): tuple, lamb, typed
###   struct inheritance, struct init/end + member functions, autoremove,
###   Robbery.

---

## XX = 09 immediate patches (current audit cycle): -t/--tokens wiring,
###   makefile .ix targets + test rule, bad-extension exit code, -a ASM
###   arch detection, -c -o .c clobber fix, CI PYTHONPATH scope, container
###   recipe syntax/paths, English header warning, ARM64-syscall revert.

---

## Recompute after changes:
###   - Ship a language feature or stdlib module -> XXX += 1 (list above).
###   - Ship an urgent small fix -> XX += 1 (list above).
###   - Cut a release -> XX = 00.
###   - X becomes 1 (version 1.000.00) only when ALL gates pass: compiler
###     stable (no open correctness bugs), struct classes implemented
###     (init/end + member functions), x86_64 assembly solid with the
###     deprecated ARM64/Mach-O backend removed, self-hosting ready.
