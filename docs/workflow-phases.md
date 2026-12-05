# WPT-Gen Workflow Phases

The `wpt-gen generate` command orchestrates a complex, multi-phase agentic workflow to create Web Platform Tests. This document details the internal logic, responsibilities, inputs, outputs, and LLM integrations for each individual phase located in the `wptgen/phases/` module.

## Phase 1: Context Assembly (`context_assembly.py`)

*   **Responsibility:** Aggregates the "Source of Truth" from external documentation (W3C Specs, MDN) and identifies existing test coverage in the local WPT repository.
*   **Inputs:** `web_feature_id` (string), `Config` object, `UIProvider`.
*   **Outputs:** A hydrated `WorkflowContext` object containing the web-features metadata, scraped specification context, and local WPT tree paths.
*   **Spec sections:** A spec URL with a `#fragment` is cut down to that section: the section element or heading the anchor is in, up to the next heading at the same level. If the anchor isn't found, the whole document is used, with a warning.
*   **Spec anchors:** While converting a spec to Markdown, wpt-gen records where each definition, heading and section id falls in the text (`WorkflowContext.spec_anchors`), so a spec quote can later be traced to the anchors it falls under.
*   **LLM Integration:** None. This phase is entirely focused on gathering local and remote factual data deterministically to feed the subsequent phases.

## Spec Expansion (`spec_expansion.py`, with `--expand-specs`)

*   **Responsibility:** Adds spec sections that define the feature's behavior beyond the ones it links, so a user doesn't have to find them and pass them with `--spec-urls`. For example, `display: flow-root` links one css-display-3 section, but CSS 2 defines how its block formatting context behaves. Runs between Phase 1 and Phase 2, only with `--expand-specs`.
*   **Steps:**
    1. The candidates are the section headings (`h2`–`h4`, without boilerplate such as the index) of the feature's own specs, of up to 5 specs its sections link to, most linked first, and of the specs its mapped tests link to with `<link rel="help">`. The sections already read, and those that contain them, are left out. Each heading notes its size in characters and how many mapped tests link to it; sections too big to add are left out.
    2. One model call (`spec_expansion_system.jinja`, `spec_expansion.jinja`) picks up to 6 sections that define the feature's behavior, preferring small, specific ones that fit the size limit.
    3. Each picked section is fetched and sliced like the feature's own, and added to the spec text extraction reads, up to 30,000 characters in all. The added sections are printed.
*   **LLM Integration:** Uses the `spec_expansion` phase's model.

## Phase 2: Requirements Extraction (`requirements_extraction.py`)

*   **Responsibility:** Synthesizes specification text into structured, granular technical requirements. It supports parallel, categorized, and iterative extraction modes for complex or large specs.
*   **Inputs:** `WorkflowContext` (containing the spec context), `Config`, `LLMClient`, `UIProvider`, `jinja_env`, and an optional cache directory `Path`.
*   **Outputs:** A string of XML containing the extracted requirements, which is then attached to `WorkflowContext.requirements_xml`. The same requirements are kept as structured data in `WorkflowContext.requirements` and `requirements.json`, each with the spec URL its quote was found in and the spec `anchors` it falls under: those inside the quote, or else the nearest definition or heading id before it.
*   **LLM Integration:** Uses the LLM extensively to process the raw HTML/text of the spec and transform normative statements into isolated, testable requirements. It utilizes three different versions of prompts depending on configuration flags:
    *   **Categorized (Default):** Extracts requirements in one call per category: Existence, Common Use Cases, Error Scenarios, Invalidation and Integration. A CSS feature, one whose compat data keys are all `css.` keys (or, without keys, whose specs are all CSS specs), uses Values and Layout instead.
        *   **System Prompt:** `requirements_extraction_categorized_system.jinja`
        *   **User Prompt:** `requirements_extraction_categorized.jinja`
    *   **Iterative (via `--detailed-requirements` flag):** Iterates through the specification chunk by chunk for very large and complex specs.
        *   **System Prompt:** `requirements_extraction_iterative_system.jinja`
        *   **User Prompt:** `requirements_extraction_iterative.jinja`
    *   **Single Prompt (via `--single-prompt-requirements` flag):** A simpler approach attempting extraction in a single pass without categorization.
        *   **System Prompt:** `requirements_extraction_system.jinja`
        *   **User Prompt:** `requirements_extraction.jinja`
    *   A request that still fails after the LLM client's retries fails the phase; a failed category is never treated as one with no requirements.
    *   The feature description only sets the scope: the prompts say to follow the spec where they disagree. In categorized extraction, the first category's call also reports claims in the description that the spec contradicts, each with the spec text that contradicts it. A claim is kept only if that text is found in the spec; it's printed as a warning and saved as `description_conflicts` in `requirements.json`.
    *   Categories are extracted in separate calls, so the same rule can come back under two of them. A requirement whose spec quote repeats an earlier one, or contains or is contained in one from another category that is at most twice as long, is dropped, with a message naming the one it repeats.

## Related Tests (`related_tests.py`, with `--find-related-tests`)

*   **Responsibility:** Finds tests in WPT that test the feature's requirements but aren't mapped to it, such as tests mapped only to a broader feature, so the audit doesn't report their requirements as gaps. Runs between Phase 2 and Phase 3, only with `--find-related-tests`.
*   **Steps:**
    1. One model call (`related_tests_terms_system.jinja`, `related_tests_terms.jinja`) picks up to 12 distinctive search terms from the requirements: interface, method, attribute or CSS names.
    2. `git grep` finds the tracked files that use the terms as whole words. Files in `resources/`, `support/` and similar directories, references, and tests already mapped to the feature are left out; WPT's `SourceFile` drops any other non-test files. Files with a `<link rel="help">` to one of the spec sections the run read, or an anchor in them, come first; then those that match the most distinct terms, then the most matches. The first 40 are kept.
    3. A second model call (`related_tests_judge_system.jinja`, `related_tests_judge.jinja`) reads the requirements and the numbered lines around each file's matches, and names the files that assert a requirement, with the requirement ids and the subtest that tests them. Unknown files and ids are dropped.
    4. Up to 20 confirmed tests, with their dependencies, join the tests the audit reads, in a `<related_test_batch>` of their own.
*   **Outputs:** `related_tests.json` in the state directory: the terms, each candidate with its matches per term, and each related test with the requirements it covers, the reason and the features it's mapped to today, for reviewing those mappings. `--resume-from related_tests` searches again.
*   **LLM Integration:** Both calls use the `related_tests` phase's model.

## Phase 3: Coverage Audit (`coverage_audit.py`)

*   **Responsibility:** Performs a delta analysis by comparing the synthesized requirements against the local test suite. This phase identifies gaps in coverage and produces high-level test suggestions.
*   **Inputs:** `WorkflowContext` (with requirements and local test tree), `Config`, `LLMClient`, `UIProvider`, `jinja_env`.
*   **Outputs:** A string of XML representing the audit response, saved to `WorkflowContext.audit_response`. The worksheet in it is the only place wpt-gen reads the model's verdicts: they are parsed once into each requirement's `status` (`covered` or `uncovered`) and cited `tests`, saved in `requirements.json`, and everything after the audit, including the worksheet table the CLI prints, reads those. wpt-gen then builds one test suggestion per uncovered requirement, instead of using the suggestions the audit writes, and warns if the audit wrote a different number. Each suggestion keeps its `requirement_id`, `category`, `description` and `spec_quote`, the `spec_url` and spec `anchors` of its requirement, and the audit's `related_tests` and `target_directory`. The target directory holds most of the audited tests mapped to the feature, or most of the related tests if none are mapped. They are saved to `WorkflowContext.test_suggestions` and, beside the audit response, to `test_suggestions.json`, which approval, the generator and benchmarks all read.
*   **LLM Integration:** Uses the LLM to cross-reference extracted requirements with existing test files to intelligently determine what new tests are needed. It automatically partitions requirements into chunks (e.g., `max_threshold=40`) to remain within context limits. The phase fails if any partition's request fails, or if the merged worksheet doesn't have exactly one row per requirement.
    *   **System Prompt:** `coverage_audit_system.jinja`
    *   **User Prompt:** `coverage_audit.jinja`

## Phase 4: Test Generation (`generation.py`)

*   **Responsibility:** Translates user-selected test suggestions into functional WPT-compliant code (e.g., JavaScript tests, Reftests, or Crashtests) using specific style guide instructions.
*   **Planning:** Suggestions stay one per uncovered requirement. Before approval, one model call (`test_planning_system.jinja`, `test_planning.jinja`, on the `planning` phase's model) groups them into plan entries, each a test file and the requirements it `covers`, with an `approach`, and lists any it skips with a reason. It sees the suggestions, a listing of their target directory, the tests the audit found covering other requirements, with what each covers, and the related tests, with what each checks, and prefers extending one of those when the new requirements are variants of what it already checks. wpt-gen checks that every suggestion is placed exactly once: an unknown or repeated id is dropped and a left-out one gets an entry of its own, each with a warning. A single suggestion needs no call. The plan is saved to `test_plan.json` and reused while it still fits the suggestions; `--resume-from planning` plans again. The planner sees the features each existing test is mapped to, and extends only tests mapped to no other feature, because `WEB_FEATURES.yml` maps whole files. An entry whose file is already in the checkout `extends` it. If that file is mapped to another feature, approval warns and asks whether to write a new file instead (the default, also under `--yes-tests`), extend it, or skip it. An entry also names other web features whose rules its assertions check (`also_checks`), such as an interaction whose failure would be a bug in both; approval warns about them with a suggested mapping, and the writer is asked to list them in its feature mappings. The user approves plan entries, and each generator agent receives one entry as a `<test_plan_entry>`: the file, whether it extends an existing test, the approach and the covered `<test_suggestion>` blocks. An extended test keeps the features it's already mapped to (Phase 5).
*   **Inputs:** `WorkflowContext` (with the audit response and `test_suggestions`), `Config`, `LLMClient`, `UIProvider`, `jinja_env`.
*   **Outputs:** A list of generated test files, each represented as a tuple of `(Path, string content, suggestion_xml)`. Saves the initial versions of these files to disk.
*   **Run records:** Every run the agent starts through `run_wpt_test` is recorded. When an agent finishes, each test it wrote gets a final local run: the agent's last run is reused if no file changed after it; otherwise wpt-gen runs the test once more. Each test's final lint, by `wpt lint` and wpt-gen's linter extension, is recorded the same way: the agent's last lint is reused if nothing changed after it. The record (browser and version, overall status, each subtest's result, the agent's attempts, lint findings, and any failures the agent reports as browser bugs) is saved under `run` in `generated_tests.json`. A test whose final run has failed assertions or a harness error, or with lint findings left, is listed under "Needs review" in the summary, as is a suggestion whose agent never reported its files. With `--fail-on-flagged`, either makes the run exit with an error. Manual tests, and every test under `--skip-run`, are recorded as not run.
*   **Evaluation:** `scripts/evaluate_generated_tests.py STATE_DIR` runs `wpt-gen evaluate` on each generated test, three at a time (`--jobs`), with its suggestion's spec URLs. Conformance is judged against the run's `requirements.json` (`evaluate --requirements`) rather than requirements extracted again, and `--skip-lints` is passed when the run record already has the test's lint results. Each test's output goes to a `.log` file beside its report. `--docs-only` leaves out the spec URLs, so only the documentation pass runs.
*   **LLM Integration:** The LLM receives the test suggestion, WPT authoring guidelines, and relevant spec context to generate valid, idiomatic code for the new test files. Each suggestion also lists up to three existing tests the audit cited as covering related requirements (those in the same category first), and the directory that holds most of the audited tests, so the agent can start from them instead of searching. The request also includes the spec text (unless it's over 60,000 characters), the files in that directory and `wpt_style_guide.md`, ahead of the suggestion, so agents in one run share a prompt prefix. Each agent's time, model and tool calls, tokens (including cached ones) and test runs are saved to `agent_usage.json` in the state directory.
    *   **System Prompt:** `test_generation_system.jinja`
    *   **User Prompt:** `test_generation.jinja`


## Phase 5: Web Features Mapping (`mapping.py`)

*   **Responsibility:** Maps each generated test to the web features it covers, in its directory's `WEB_FEATURES.yml` (RFC 237 `rules:` format), and checks the result with WPT's own tooling.
*   **Inputs:** `WorkflowContext` (generated tests, the feature IDs the generator declared for each test, and the manifest resolved at the start of the run), `Config`, `UIProvider`, the state directory.
*   **Steps:**
    1. WPT's `SourceFile` decides which generated files are tests; references and helpers are never mapped.
    2. Each test is mapped to the features the generator declared for it (by default, the target feature only), plus any it was already mapped to.
    3. The planned mappings are listed and confirmed before anything is written. Mappings that need a judgment call are flagged for review: extra features the generator declared (with its reason), existing mappings that are kept, and features the directory's rules add. `--yes-tests` skips the prompt. Feature IDs that aren't in web-features stop the run.
    4. `wptgen/metadata.py` writes the rules as text, keeping comments and rule order.
    5. If any file changed, WPT's web-features manifest is rebuilt from the working tree. The phase fails if a test isn't mapped as planned, or if another test under an edited directory lost a mapping.
*   **Outputs:** `web_features_mapping.json` and `web_features_manifest.after.json` (not cached) in the state directory.
*   **LLM Integration:** None. The generator declares features through `report_generation_complete`.
*   **Opt out:** `--no-wf-yml-update`. Not run for ChromeStatus IDs.
