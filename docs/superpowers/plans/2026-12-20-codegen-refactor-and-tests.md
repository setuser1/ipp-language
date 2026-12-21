# Codegen Refactor and Regression Coverage Implementation Plan

**Goal:** Complete the focused codegen refactors in #155–157 and add regression coverage for the new pipeline in #159 without changing supported compilation behavior.

**Architecture:** Add shared type-system and type-lowering modules, and make optimizer context, pass ordering, and change results explicit. Existing codegen stages delegate to the shared modules.

**Tech Stack:** Python 3.12, `unittest`, llvmlite, existing compiler AST and LLVM pipeline.

**Spec:** [2026-12-20-codegen-refactor-and-tests-design.md](../specs/2026-12-20-codegen-refactor-and-tests-design.md)

## Global Constraints

- Follow the repository's Python and `unittest` patterns.
- Give parameter normalization and LLVM type mapping one authoritative implementation.
- Keep expression dispatch in `lowering_optimizer.py`; move type conversion and coercion to `type_lowering.py`.
- Keep optimizer passes in `optimizer.py`.
- Preserve supported compilation behavior and make unsupported constructs fail intentionally.
- Do not migrate legacy generator responsibilities or redesign the high-to-mid-level contract.

## Review Focus

- Malformed and accepted parameter forms; supported and unsupported LLVM type names.
- Signed/unsigned and mixed numeric conversions, including selected LLVM op names.
- Nested AST replacement and adjacent child removal during traversal.
- Import metadata handoff and explicit unsupported assembly diagnostics.

## Tasks

### Task 1: Centralize Shared Type Utilities

- Files: create `src/codegen/type_system.py`; update `src/codegen/higher.py`, `src/codegen/midlevel.py`, `src/codegen/lowering_optimizer.py`; test `test/test_type_system.py`.
- Add `normalize_parameter(parameter) -> tuple[str, str]` for 2-/3-item tuple/list parameters.
- Add `llvm_type(type_name) -> ir.Type` for supported scalar and pointer types with whitespace normalization and `ValueError` on unknown types.
- Replace private implementations in `higher.front` and update all callers.

### Task 2: Separate Type Conversion from Expression Lowering

- Files: create `src/codegen/type_lowering.py`; update `src/codegen/lowering_optimizer.py`; test `test/test_type_lowering.py`.
- Move `cast_value`, `coerce_pair`, `common_value_type`, `is_numeric_type`, `is_unsigned_type`, and `pointee_type`.
- Conversion helpers raise `ValueError`; mixin wrappers translate to `MidLevelLoweringError` to keep diagnostics stable.
- Keep expression dispatch, `_expression_is_unsigned`, and `_pointer_target_type` in the mixin.

### Task 3: Define the Optimizer Pass Contract and Safe AST Mutation

- Files: update `src/codegen/optimizer.py`, `src/struct_layout.py`; test `test/test_optimizer.py`.
- Add `OptimizationContext` for AST, structurer, layouts, changes, typedefs, and static-symbol analysis.
- Add ordered `OptimizationPass` entries with Boolean transformation results.
- Keep `OptimizationResult` and existing pass names/order.
- Use parser AST nodes for constant folding, preserve float precision and large integer width, and normalize struct-field tuples in `compute_layout`.
- Make node replacement and removal location discovery follow `_CHILD_ATTRIBUTES`, including scalar child attributes and tuple-safe traversal.

### Task 4: Close Pipeline Regression Gaps

- Files: update `test/test_ir_module.py`.
- Cover `UsingDecl` metadata in the IR handoff and explicit `UnsupportedMidLevelLoweringError` for `AsmBlock` statements.
- Run unit tests, `python -m pyflakes src test`, and the compiler fixture suite (`make test`).
- Verify unsupported fixture rejection and SDL2 fixture skip behavior.

## Validation

Run focused tests after each task, then `make lint` and `make test`. Confirm created modules are imported by active code paths and no stale helpers or imports remain.
