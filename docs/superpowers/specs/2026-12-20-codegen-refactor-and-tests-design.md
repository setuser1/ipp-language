# Codegen Refactor and Regression Coverage

## Intent

Complete the focused refactoring and test work in issues #155–157 and #159.
Keep the newer codegen pipeline easier to reason about and test while preserving
its current compilation behavior.

## Goals

- Give shared LLVM type mapping and parameter normalization one neutral owner.
- Separate type conversion/coercion from expression dispatch.
- Make optimizer pass inputs, mutations, and ordering explicit and testable.
- Add focused tests for the extracted responsibilities and optimizer passes,
  plus regression coverage for representative pipeline behavior.
- Keep AST traversal safe when a pass replaces or removes nodes.

## Non-goals

- Do not migrate responsibilities from the legacy C generator (#160).
- Do not redesign the high-level-to-mid-level contract (#158).
- Do not split optimizer passes into separate modules without a justified
  boundary or change supported language behavior.

## Approaches

1. **Tests-first, staged extraction (chosen):** characterize existing type,
   coercion, and optimizer behavior, then extract shared type utilities, extract
   type lowering helpers, and define the optimizer pass/context interface in
   separate, test-verified steps. This makes regressions attributable to a
   small stage and fits the incremental issue boundaries.
2. **Refactor first, test afterward:** perform the same extractions before
   adding coverage. This is less protective against accidental behavior
   changes.
3. **Broader codegen redesign:** change stage boundaries and migrate legacy
   generator behavior as well. This exceeds the selected issues and risks a
   disruptive rewrite.

## Constraints and implementation calls

- Follow the repository's existing Python and `unittest` patterns.
- Add a `type_system` module for genuinely shared parameter normalization and
  LLVM type mapping; keep temporary compatibility wrappers only if callers
  require them.
- Add a `type_lowering` module for cohesive type conversion and coercion
  operations; leave expression dispatch and expression-to-IR generation in
  the existing lowering component.
- Keep optimizer passes together initially. Introduce a lightweight shared
  context and consistent pass interface, declare pass order explicitly, and
  report changes where useful. Treat analyses differently from mutating
  transformations when their behavior warrants it.
- Test existing behavior before moving code, then add direct tests for new
  interfaces and end-to-end coverage where practical. Unsupported constructs
  touched by the new tests should fail intentionally rather than emit malformed
  IR.

## Validation

Run focused tests during each stage, then the repository's lint and test
commands. Inspect references and imports for dead or duplicated code introduced
by the extractions, and verify each changed module imports and its focused tests
pass.

## Left to the builder

Choose exact pass/context type names and the smallest useful test split after
checking existing call sites. Preserve compatibility only where a real caller
depends on the old entry point.
