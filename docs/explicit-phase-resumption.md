# Explicit Workflow Phase Resumption and State Checkpointing

WPT-Gen's test generation pipeline is composed of several major phases (Context Assembly, Requirements Extraction, Coverage Audit, and Test Generation). By default, running the `generate` command starts this workflow from the beginning. 

However, there are many scenarios where you might want to skip earlier, time-consuming phases and start directly from a specific point. For example:
- You want to retry generating tests without re-running the expensive requirements extraction and coverage audit LLM calls.
- A workflow was interrupted, and you want to resume exactly where it left off.

To support this, WPT-Gen automatically checkpoints its state after every major phase and provides CLI flags to explicitly resume the workflow.

## Automatic State Checkpointing

As WPT-Gen completes each major phase, it automatically serializes the structured output to your system's cache directory (or a custom directory if provided). The key artifacts saved include:

1. **`requirements.json`**: Saved after Phase 2 (Requirements Extraction). Contains the extracted technical requirements from the specification. Phase 3 saves it again with each requirement's audit verdict; resuming reads the requirements, not the verdicts.
2. **`test_suggestions.json`**: Saved after Phase 3 (Coverage Audit). Contains the audit response and the test suggestions wpt-gen built from it, one per uncovered requirement.
3. **`test_plan.json`**: Saved at the end of Phase 4. Groups the test suggestions into the test files to write. Resuming reuses it while it still fits the suggestions.
4. **`generated_tests.json`**: Saved after Phase 4 (Test Generation). Contains the raw generated test code and file paths, the requirement ids each test covers, and each test's final local run.

These artifacts act as the "memory" of the workflow, allowing `wpt-gen` to seamlessly pick up where it left off.

## CLI Usage

You can explicitly resume a workflow using the `--resume-from` and `--state-dir` flags on the `generate` or `audit` commands.

### `--resume-from <phase>`

This flag tells WPT-Gen to skip all phases prior to the specified phase and begin execution there. Valid phases are:
- `context_assembly` (Phase 1)
- `requirements_extraction` (Phase 2)
- `related_tests` (between Phases 2 and 3, with `--find-related-tests`)
- `coverage_audit` (Phase 3)
- `generation` (Phase 4)

### `--state-dir` (or `--tests-dir`)

This optional flag allows you to explicitly specify the directory where WPT-Gen should look for the checkpointed artifacts. If omitted, WPT-Gen will look in its default internal cache directory.

## Common Workflows & Examples

### Example 1: Resuming from the Audit Phase
If you've already extracted requirements but want to re-run the Coverage Audit (perhaps with a different LLM or temperature), you can point `wpt-gen` to the directory containing your `requirements.json`:

```bash
wpt-gen generate popover \
  --resume-from coverage_audit \
  --state-dir ./my-saved-state/
```

WPT-Gen will load the requirements, skip Phase 1 and 2, and immediately begin Phase 3 (Coverage Audit).

If the state directory has no Phase 1 output, as after a `--suggestions-only` run (which deletes its resume file), WPT-Gen gathers the context again before resuming. That step makes no LLM calls, and the requirements, suggestions and test plan in the directory are kept. Pass the same `--spec-urls` as the original run, so the context matches.

### Example 2: Implicit Resumption
If a workflow fails unexpectedly (e.g., due to a network error or API timeout), you can simply use the `--resume` flag without specifying a phase. WPT-Gen will look at its default cache, figure out which phases completed successfully, and automatically resume from the next logical step.

```bash
wpt-gen generate popover --resume
```