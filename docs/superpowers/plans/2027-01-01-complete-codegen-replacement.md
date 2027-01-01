# Complete Codegen Replacement Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Finish separating language resolution from code emission and make the LLVM pipeline the only code generator.

**Architecture:** The structurer owns all name, import, type, compile-time, and scope resolution. It rebuilds one clean core tree (`CoreProgram`) whose nodes are core components and resolved runtime calls. The LLVM emitter consumes only that core tree. Remove the legacy C generator fallback and the dual parser-AST paths from emitters and `main.py`.

**Tech Stack:** Python 3.12, `unittest`, `llvmlite`, GCC, NASM, Makefile.

**Spec:** `docs/superpowers/specs/2026-12-31-structurer-model-design.md`

## Global Constraints

- "Codegen consumes only this core output."
- "Neither emitter resolves names or reads the relationship graph."
- Keep the graph (`Caller`, `Callee`, `Line`, scope lookup metadata) inside the structurer. It must not appear on `CoreProgram` or reach an emitter.
- Keep Linux x86_64 ELF as the only target. Keep generic preprocessing and existing CLI flags.
- Preserve current compilation behavior and diagnostics unless this plan explicitly changes them.
- Follow `AGENTS.md`: absolute imports, 4 spaces, max 120 columns, no trailing whitespace, pyflakes clean.

## Current Gaps

- `CoreProgram` still carries `source_program`, `imports`, `exposes`, and `scoped_symbols` for the legacy generator.
- `src/revised_codegen/higher.py` and `midlevel.py` still unwrap a parser `Program` and resolve names, functions, locals, and types themselves.
- `src/codegen/codegen.py` still emits C from `source_program`, and `main.py` still selects it when `llvmlite` is missing.
- Resolved call metadata is attached as `Call.resolved_call` and only partially used.
- Assembly blocks are validated by the structurer, but the legacy path still owns its own assembly blocks.
- `structure.py` holds only `StructInfo` and `TypedefInfo`; those types should move to the core or LLVM side when the legacy generator is removed.

## Review Focus

- A test must prove that an emitter works from `CoreProgram` only and reads no graph node.
- Removing the graph or renaming a structurer type must not break `higher.py`, `midlevel.py`, or `backend.py`.
- Every resolved call in the core tree must carry its final symbol, signature, result type, and boundary. Emitters must use that data instead of resolving names again.
- Missing `llvmlite` must produce one clear error; it must not silently select another generator.
- Inline assembly must still assemble and link on Linux x86_64.

---

### Task 1: Define the final core tree

**Files:**
- Create: `src/core_ir.py` (or keep in `src/structurer.py` if smaller)
- Modify: `src/structurer.py`
- Test: `test/test_structurer.py`

**Interfaces:**
- `CoreProgram` owns one clean tree, its validated `asm_blocks`, and no graph or legacy fields.
- Core node classes represent literals and compile-time values, primitive operations, loads and stores, control flow, helpers, resolved runtime calls, declarations, functions, and assembly blocks.
- `CoreCall` is a real node with `symbol`, `signature`, `result_type`, and `boundary`.

- [ ] **Step 1: Add a test that checks the core tree shape**

Assert that `CoreProgram` has no `graph`, `source_program`, `imports`, `exposes`, or `scoped_symbols` fields. Assert that a call in the core tree is a `CoreCall` with `symbol`, `signature`, and `result_type`, and that variables are resolved symbols without scope-parent links.

- [ ] **Step 2: Introduce the core node classes and rebuild the tree**

Replace the parser-AST rebuild in `structurer.py` with the core node classes. Keep one tree rebuilt from the resolved program. Do not keep a second source tree.

- [ ] **Step 3: Set real line locations**

Attach source line and column data from parser tokens where available. Do not leave every `SourceLocation` at `0:0`; if the parser does not expose positions, add the minimum parser metadata needed for declarations and calls.

- [ ] **Step 4: Re-run the structurer tests**

Run: `PYTHONPATH=src:src/codegen python -m unittest discover -s test -p 'test_structurer.py' -v`

Expected: PASS. Update tests that inspect parser nodes in the core tree.

- [ ] **Step 5: Commit**

```bash
git add src/core_ir.py src/structurer.py test/test_structurer.py
git commit -m "Define the clean core tree for codegen"
```

### Task 2: Move remaining resolution into the structurer

**Files:**
- Modify: `src/structurer.py`
- Modify: `src/revised_codegen/imports.py`
- Modify: `src/revised_codegen/type_system.py`
- Test: `test/test_structurer.py`

**Interfaces:**
- The core tree records final symbols, types, struct layouts, enum constants, imports, globals, function declarations, and resolved local bindings.
- `higher.py` and `midlevel.py` receive these facts; they do not call `imports.resolve_ast` or name lookup.

- [ ] **Step 1: Add resolution tests for imports, locals, shadowing, structs, enums, and globals**

Use one fixture per case and assert the core tree contains the final symbol and type. Include a shadowed local and a library call.

- [ ] **Step 2: Move type and import resolution**

Make `imports.resolve_ast` a helper called by the structurer only. Move typedef, struct, enum, and function signature resolution into the structurer. Keep `type_system` as a shared LLVM type mapping helper used during resolution and emission.

- [ ] **Step 3: Remove resolution calls from `higher.front` and `midlevel`**

Delete `imports.resolve_ast` from `higher.front.process`. Remove name-based fallback lookup from `midlevel._lower_call`, `_lower_var`, and expression type helpers. Use core symbols and `CoreCall` fields only.

- [ ] **Step 4: Run focused tests**

Run: `PYTHONPATH=src:src/codegen python -m unittest discover -s test -p 'test_structurer.py' -v` and `test_llvm_pipeline.py`.

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/structurer.py src/revised_codegen/imports.py src/revised_codegen/type_system.py test/test_structurer.py
git commit -m "Move language resolution into the structurer"
```

### Task 3: Rewrite the LLVM emitter for the core tree

**Files:**
- Modify: `src/revised_codegen/higher.py`
- Modify: `src/revised_codegen/midlevel.py`
- Modify: `src/revised_codegen/imports.py`
- Test: `test/test_ir_module.py`
- Test: `test/test_llvm_pipeline.py`

**Interfaces:**
- `higher.front` accepts `CoreProgram`, never a parser `Program` or `Structor`.
- `midlevel` lowers core nodes only. It reads `CoreCall.symbol`, `signature`, and `result_type` directly.

- [ ] **Step 1: Add a guard test for the emitter boundary**

Pass a `CoreProgram` through `higher.front` and `midlevel`, then compile and run a small program. Add a test that changes `CoreCall.symbol` and checks the emitted IR uses the changed symbol.

- [ ] **Step 2: Remove the parser-AST branch from `higher.front`**

Delete the `CoreProgram` unwrap in `higher.front.__init__` and the `_resolved` fallback. Build the IR module from core declarations and types directly.

- [ ] **Step 3: Migrate midlevel expression and statement lowering**

Replace parser node checks with core node checks. Use resolved symbols for locals and globals. Use `CoreCall` metadata for calls, helpers, and boundaries. Remove `getattr(node, "resolved_call", ...)` fallbacks.

- [ ] **Step 4: Update direct unit tests**

Update `test_ir_module.py` helpers to build core nodes or build `CoreProgram` from small source strings. Keep coverage for signed/unsigned arithmetic, casts, ternary, switch, loops, varargs, strings, and arrays.

- [ ] **Step 5: Verify the LLVM pipeline**

Run: `PYTHONPATH=src:src/codegen python -m unittest discover -s test -p 'test_llvm_pipeline.py' -v`

Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add src/revised_codegen test/test_ir_module.py test/test_llvm_pipeline.py
git commit -m "Consume only core output in the LLVM emitter"
```

### Task 4: Remove the legacy C generator and fallback

**Files:**
- Delete: `src/codegen/codegen.py`
- Modify: `src/main.py`
- Move: `src/codegen/assembler.py` and `src/codegen/nasmgen.py` (inline assembly helpers used by the CLI and backend)
- Review: `src/codegen/optimizer.py`
- Modify: `src/revised_codegen/higher.py`
- Modify: `src/revised_codegen/midlevel.py`
- Modify: `src/structure.py`
- Test: `test/test_preprocessor.py`
- Test: `test/test_llvm_pipeline.py`

**Interfaces:**
- `main.py` has one codegen path: `Structurer -> CoreProgram -> higher -> midlevel -> backend`.
- Missing `llvmlite` raises one clear error that names the package and install command.
- Inline assembly helpers are imported from one module shared by the CLI and LLVM backend.

- [ ] **Step 1: Add a test for the missing dependency behavior**

Run the CLI in a subprocess with `llvmlite` blocked from import. Assert a clear error and no fallback C output.

- [ ] **Step 2: Remove the fallback branch and legacy imports from `main.py`**

Delete `import codegen` and the `ModuleNotFoundError` fallback. Import `llvmlite` once in `main.py` and raise a clear `RuntimeError` if it is missing. Move the inline assembly modules to a shared location and update `backend.py` and `main.py` imports.

- [ ] **Step 3: Delete legacy generator code and dead metadata**

Delete `src/codegen/codegen.py`. Remove `optimizer.py` if no active caller remains; otherwise move the used passes to `revised_codegen`. Remove `StructInfo`/`TypedefInfo` from `structure.py` after moving the needed data to the core or LLVM side, then delete `structure.py`.

- [ ] **Step 4: Update build configuration**

Update `Makefile`, `makefile`, and packaging commands so `llvmlite` is required and inline assembly helpers ship with the binary. Keep Linux x86_64 ELF only.

- [ ] **Step 5: Verify both CLI paths**

Compile and run `test/baseline.ix`, `test/full_c11.ix`, and a `constexpr`/`fexpr` sample with `python3 src/main.py -c`. Run `-p` and `-a` modes. Check `test_asm_param_len.ix` when `nasm` is installed.

- [ ] **Step 6: Commit**

```bash
git add -A src Makefile makefile test
git commit -m "Remove legacy codegen fallback"
```

### Task 5: Clean the core boundary and docs

**Files:**
- Modify: `src/structurer.py`
- Modify: `src/revised_codegen/backend.py`
- Modify: `docs/compiler.md`
- Modify: `AGENTS.md`
- Test: `test/test_structurer.py`
- Test: `test/test_backend.py`

**Interfaces:**
- Assembly emission consumes validated `CoreProgram.asm_blocks` and only serializes them.
- No compatibility aliases remain from the old structurer or legacy generator.

- [ ] **Step 1: Remove compatibility scaffolding**

Delete `build_from_ast`, parser-AST rebuild helpers, source-tree transforms, and any legacy fields still on `CoreProgram`. Remove the unreachable cycle or recursive classification branches if one boundary rule covers both cases.

- [ ] **Step 2: Make the backend serialize core assembly blocks directly**

Pass `CoreProgram.asm_blocks` to the backend and assembler. Do not re-read parser nodes or validate again.

- [ ] **Step 3: Update docs**

Update `docs/compiler.md`, `AGENTS.md`, and `docs/errors.md` to describe one pipeline, one core tree, the required `llvmlite` package, and the structurer ownership rules.

- [ ] **Step 4: Run full validation**

Run:
`PYTHONPATH=src:src/codegen python -m unittest discover -s test -p 'test_*.py' -v`
`python -m pyflakes src test`
`git diff --check`

Expected: all tests pass, no lint errors, no whitespace errors.

- [ ] **Step 5: Commit**

```bash
git add -A
git commit -m "Finalize core output boundary and docs"
```
