# PR Label Workflow Reliability Design

## Intent

Resolve the failing label and PR Agent checks on PR #169 while preserving
automatic semantic label suggestions and restricting PR Agent to existing
repository labels.

## Goals

- Make the `actions/labeler@v5` configuration valid while retaining the current
  label names and path/branch matching rules.
- Pass PR Agent's custom-label configuration in the mapping format expected by
  the pinned `v0.41.1` action.
- Keep labeler-owned labels excluded from PR Agent's generated label choices.

## Non-goals

- Change compiler code or the scope of PR #169.
- Change the repository's label taxonomy or the intent of its labeling rules.
- Remove semantic label generation or alter PR review behavior.

## Approaches

1. **Preserve both label paths (chosen):** correct the labeler configuration and
   provide PR Agent with a valid existing-label mapping. This fixes the two
   workflow failures while retaining the intended semantic labeling behavior.
2. **Use only deterministic labels:** correct the labeler configuration and
   remove `/generate_labels` from PR Agent. This is simpler, but loses semantic
   label suggestions, so it does not meet the selected behavior.

## Design

- Keep the current label names and path/branch matching rules. Remove the
  top-level `changed-files-labels-limit: 6` entry: `actions/labeler@v5` has no
  such input, and the action treats that key as a label definition.
- Continue loading repository labels at workflow runtime, excluding labels
  owned by `.github/labeler.yml`.
- Generate a temporary root `pyproject.toml` with
  `[tool.pr-agent.config] enable_custom_labels = true` and a
  `[tool.pr-agent.custom_labels."<label>"]` table for each eligible label.
  This uses the configuration path loaded by PR Agent `v0.41.1` and avoids the
  currently failing `@json` environment string.
- Preserve `/review` and `/generate_labels`. Do not broaden permissions beyond
  those required by existing workflows.

## Validation

Verify the labeler accepts the configuration, the PR Agent receives a mapping
containing only existing non-labeler labels, and both workflow paths complete
successfully. Run the repository's existing checks if code outside workflow
configuration is changed.

## Left to the builder

Choose the smallest maintainable helper/test split for generating and
validating the runtime TOML configuration.
