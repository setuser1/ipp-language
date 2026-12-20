# Codegen Refactor and Regression Coverage Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Complete the focused codegen refactors in #155–157 and add regression coverage for the new pipeline in #159 without changing supported compilation behavior.

**Architecture:** Add one shared type-system module and one type-lowering module, with existing codegen stages delegating to them. Keep optimizer passes in `optimizer.py`, but make their context, read/mutation declarations, ordering, and change results explicit; add tests around the extracted operations and mutation-safe traversal.

**Tech Stack:** Python 3.12, `unittest`, llvmlite, existing compiler AST and LLVM pipeline.

**Spec:** [2026-12-20-codegen-refactor-and-tests-design.md](../specs/2026-12-20-codegen-refactor-and-tests-design.md)

## Global Constraints

- Follow the repository's existing Python and `unittest` patterns.
- Give shared parameter normalization and LLVM type mapping one authoritative implementation.
- Keep expression dispatch in `lowering_optimizer.py`; move cohesive type conversion and coercion operations to `type_lowering.py`.
- Keep optimizer passes together initially; do not split them without a justified boundary.
- Preserve supported compilation behavior and make unsupported constructs fail intentionally.
- Do not migrate legacy generator responsibilities or redesign the high-level-to-mid-level contract.

## Review Focus

- **Malformed parameter tuples and unsupported type names:** test accepted 2-/3-item parameter forms, reject malformed values, map supported scalar/pointer types, and reject unknown types (Task 1).
- **Signed/unsigned and mixed numeric conversions:** assert the selected LLVM conversion op and target type for signed extension, zero extension, float conversion, and pointer casts (Task 2).
- **Replacing nested AST expressions:** verify folding a return expression updates its parent and the resulting AST remains usable (Task 3).
- **Removing adjacent AST children:** verify removing multiple neighboring empty compounds does not skip nodes during traversal (Task 3).
- **Handoff and unsupported-node behavior:** verify import metadata survives the high-to-mid-level handoff and unsupported assembly nodes produce an explicit lowering diagnostic (Task 4).

---

### Task 1: Centralize Shared Type Utilities

**Files:**
- Create: `src/codegen/type_system.py`
- Modify: `src/codegen/higher.py`
- Modify: `src/codegen/midlevel.py`
- Modify: `src/codegen/lowering_optimizer.py`
- Test: `test/test_type_system.py`

**Interfaces:**
- Produces: `normalize_parameter(parameter) -> tuple[str, str]`; `llvm_type(type_name: str) -> ir.Type`.
- `normalize_parameter` accepts tuple/list inputs of length 2 or 3, validates the first two entries are strings, and returns only `(type, name)`.
- `llvm_type` preserves existing whitespace normalization, scalar/pointer mappings, and `ValueError` for unsupported types.

- [ ] **Step 1: Write failing type-system tests**

Add these `unittest` cases in `test/test_type_system.py`:

```python
def test_normalize_parameter_accepts_two_and_three_item_parameters(self):
    self.assertEqual(normalize_parameter(("int", "value")), ("int", "value"))
    self.assertEqual(normalize_parameter(["long", "items", 4]), ("long", "items"))

def test_normalize_parameter_rejects_malformed_parameters(self):
    for parameter in (("int",), ("int", "value", 1, 2), ("int", 3)):
        with self.subTest(parameter=parameter), self.assertRaises(ValueError):
            normalize_parameter(parameter)

def test_llvm_type_maps_supported_types_and_normalizes_whitespace(self):
    self.assertEqual(str(llvm_type(" unsigned   int ")), "i32")
    self.assertEqual(str(llvm_type("long")), "i64")
    self.assertEqual(str(llvm_type("char *")), "ptr")

def test_llvm_type_rejects_unsupported_types(self):
    with self.assertRaisesRegex(ValueError, "unsupported LLVM type"):
        llvm_type("struct Point")
```

- [ ] **Step 2: Run the focused tests and verify they fail**

Run in PowerShell:

```powershell
$env:PYTHONPATH = "src;src\codegen"
python -m unittest discover -s test -p "test_type_system.py"
```

Expected: import/test failures because `type_system` and its functions do not exist yet.

- [ ] **Step 3: Implement the shared functions and update callers**

Implement `normalize_parameter` and `llvm_type` in `src/codegen/type_system.py`. Replace the implementations in `higher.front` with calls to the shared functions, and update the callers in `midlevel.py` and `lowering_optimizer.py`. Remove the old private implementations after confirming there are no remaining repository references; do not retain forwarding wrappers without a real caller.

- [ ] **Step 4: Run focused and existing pipeline tests**

Run:

```powershell
$env:PYTHONPATH = "src;src\codegen"
python -m unittest discover -s test -p "test_type_system.py"
python -m unittest discover -s test -p "test_ir_module.py"
```

Expected: both commands pass, including the existing function declaration, parameter validation, and pipeline cases.

### Task 2: Separate Type Conversion from Expression Lowering

**Files:**
- Create: `src/codegen/type_lowering.py`
- Modify: `src/codegen/lowering_optimizer.py`
- Test: `test/test_type_lowering.py`

**Interfaces:**
- Consumes: `type_system.llvm_type`.
- Produces: `cast_value(value, target_type, unsigned, builder, target_unsigned=None)`, `coerce_pair(left, right, left_unsigned, right_unsigned, builder)`, `common_value_type(left_type, right_type)`, `is_numeric_type(value_type)`, `is_unsigned_type(type_name)`, and `pointee_type(type_name)`.
- Conversion helpers raise `ValueError`; the lowering mixin translates these into `MidLevelLoweringError` so current diagnostics remain stable.
- Keep expression-dependent operations such as expression dispatch, `_expression_is_unsigned`, and `_pointer_target_type` in `lowering_optimizer.py`.

- [ ] **Step 1: Write failing conversion tests**

Add `unittest` cases in `test/test_type_lowering.py` for:

- `test_cast_value_uses_signed_or_unsigned_integer_extension`: a signed 8-bit source extends with `sext`; an unsigned source extends with `zext`.
- `test_cast_value_preserves_integer_float_and_pointer_conversions`: assert the appropriate LLVM instructions/return type for integer-to-float, float-to-integer, and pointer bitcast cases.
- `test_coerce_pair_promotes_mixed_numeric_operands`: an `i32` and `i64` pair become two `i64` values.
- `test_common_value_type_rejects_incompatible_types`: pointer and floating types raise `ValueError`.
- `test_pointee_type_maps_pointer_and_string_types`: `int *` maps to `i32`; `string` maps to `i8`; a non-pointer maps to `None`.

- [ ] **Step 2: Run the focused tests and verify they fail**

Run in PowerShell:

```powershell
$env:PYTHONPATH = "src;src\codegen"
python -m unittest discover -s test -p "test_type_lowering.py"
```

Expected: import/test failures because `type_lowering` does not exist yet.

- [ ] **Step 3: Implement type-lowering helpers and delegate from the mixin**

Move the cohesive conversion/coercion logic from `LoweringOptimizerMixin` into `type_lowering.py`. Keep thin mixin methods only where they preserve the existing lowering error boundary or call sites; they must delegate rather than duplicate conversion logic. Move `_pointee_type` logic to `pointee_type` and update expression lowering to use the shared helper.

- [ ] **Step 4: Run focused and existing lowering tests**

Run:

```powershell
$env:PYTHONPATH = "src;src\codegen"
python -m unittest discover -s test -p "test_type_lowering.py"
python -m unittest discover -s test -p "test_ir_module.py"
```

Expected: both commands pass, including existing signedness, pointer arithmetic, casts, calls, and diagnostic assertions.

### Task 3: Define the Optimizer Pass Contract and Safe AST Mutation

**Files:**
- Modify: `src/codegen/optimizer.py`
- Modify: `src/struct_layout.py`
- Test: `test/test_optimizer.py`

**Interfaces:**
- Produces: `OptimizationContext` holding the AST, structurer, layouts, change report, and pass-local analysis state.
- Produces: `OptimizationPass(name, reads, mutates, run)`, where `run(context) -> bool` reports whether the AST changed. Analysis passes declare their writes to context metadata and return `False` when they do not transform the AST.
- `Optimizer.optimize()` retains the existing `OptimizationResult` shape and runs a declared, ordered pass sequence.

- [ ] **Step 1: Write failing optimizer tests**

Add these `unittest` cases in `test/test_optimizer.py`:

- `test_optimizer_runs_passes_in_declared_order`: assert typedef/static-symbol collection precedes transformations, and return-path validation is last.
- `test_constant_fold_replaces_return_expression`: optimize `return 1 + 2;` and assert the return expression is the folded literal and the result reports a change.
- `test_dead_code_pass_removes_adjacent_empty_compounds`: place two empty compounds next to each other and assert both are removed.
- `test_struct_layout_analysis_records_layout_without_replacing_ast`: assert layout metadata is populated and the original struct node remains in the AST.
- `test_unsupported_constant_expression_is_left_unchanged`: assert division by zero remains unfurled and does not crash optimization.

- [ ] **Step 2: Run the focused tests and verify the behavior gaps**

Run in PowerShell:

```powershell
$env:PYTHONPATH = "src;src\codegen"
python -m unittest discover -s test -p "test_optimizer.py"
```

Expected: tests expose the missing pass contract/test coverage and the current node-location/traversal gaps.

- [ ] **Step 3: Implement the shared context, pass descriptors, and explicit pipeline**

Move optimizer state into `OptimizationContext`. Represent each existing phase with an `OptimizationPass` declaring its name, read set, mutation set, and callable. Keep transformations and analyses in `optimizer.py`; have transformation passes return whether they changed the AST. Use parser AST literals for evaluation and replacements, and recognize parser `StructDef` nodes.

- [ ] **Step 4: Make replacement and removal location discovery match AST traversal**

Use the existing child-attribute definition as the source for parent-child location discovery, including scalar child attributes such as `Return.expr`, and iterate over stable child snapshots where a pass can remove list elements. Normalize parser struct-field tuples in `compute_layout`. Ensure nested expression replacement, adjacent removals, and struct padding are covered by the failing tests.

- [ ] **Step 5: Run optimizer tests and then the full Python unit suite**

Run:

```powershell
$env:PYTHONPATH = "src;src\codegen"
python -m unittest discover -s test -p "test_optimizer.py"
python -m unittest discover -s test -p "test_*.py"
```

Expected: both commands pass.

### Task 4: Close Pipeline Regression Gaps and Audit Changed Modules

**Files:**
- Modify: `test/test_ir_module.py`

**Interfaces:**
- Consumes: shared type APIs and the optimizer pass contract from Tasks 1–3.
- Produces: explicit regression coverage for the high-to-mid-level metadata handoff and unsupported-node diagnostics, while retaining existing integration tests for scopes, calls, control flow, imports, assembly fixtures, and end-to-end compilation.

- [ ] **Step 1: Add focused handoff and unsupported-construct regressions**

Add `test_front_tracks_using_import_metadata` to assert a parsed `UsingDecl` appears in the IR handoff with its item, source, and alias unchanged. Add `test_midlevel_rejects_asm_block_with_explicit_diagnostic` to assert an `AsmBlock` in a function body raises `UnsupportedMidLevelLoweringError`, rather than producing malformed IR.

- [ ] **Step 2: Run the tests and compiler fixture suite**

Run:

```powershell
$env:PYTHONPATH = "src;src\codegen"
python -m unittest discover -s test -p "test_*.py"
```

Run `make test` in an environment with `make` available. If it is unavailable on Windows, use a PowerShell loop matching the Makefile rules: compile every `test\*.ix` except skip `window_rect.ix` (SDL2 headers required), and verify that `allocate_int_small_overflow.ix` is rejected while all other fixtures succeed. The existing assembly and import fixtures are part of this run.

Expected: all unit tests and supported compiler fixtures pass; expected rejection and SDL2 skip behavior match the Makefile.

- [ ] **Step 3: Check changed-file health, references, and dead code**

Run `python -m py_compile` on every changed Python module and test file, `python -m pyflakes src test`, and the focused/full unit commands above. Search all repository references to the old type helpers and moved conversion methods; remove only duplicated implementations made obsolete by this work. Confirm each created module is imported by an active code path and no new dead helper or stale import remains.

Expected: compilation and lint succeed, no obsolete duplicate implementations remain, and the worktree contains only the design, plan, implementation, and test files for this scope.

---

## Self-Review

- **Spec coverage:** Task 1 addresses shared type utilities (#155); Task 2 addresses type conversion separation (#156); Task 3 addresses pass interface, explicit ordering, change reporting, and mutation-safe traversal (#157); Tasks 1–4 add focused and integration regression coverage (#159).
- **Step scan:** Each test, implementation, and verification step has a named module, behavior, or command. No legacy codegen migration or high/mid-level contract redesign is included.
- **Type consistency:** The shared type module provides normalization and LLVM mapping; type-lowering functions consume LLVM types/builders; optimizer passes consume one `OptimizationContext` and return a Boolean AST-change result.
- **Review focus:** All five identified input/failure classes have named tests in Tasks 1–4.
- **Proportion:** The plan groups work by the three independently reviewable refactors, with a final regression and module-health pass; it does not prescribe unrelated cleanup or commits.
