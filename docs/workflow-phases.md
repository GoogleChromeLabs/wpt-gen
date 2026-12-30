# WPT-Gen Workflow Phases

The `wpt-gen generate` command orchestrates a complex, multi-phase agentic workflow to create Web Platform Tests. This document details the internal logic, responsibilities, inputs, outputs, and LLM integrations for each individual phase located in the `wptgen/phases/` module.

## Phase 1: Context Assembly (`context_assembly.py`)

*   **Responsibility:** Aggregates the "Source of Truth" from external documentation (W3C Specs, MDN) and identifies existing test coverage in the local WPT repository.
*   **Inputs:** `web_feature_id` (string), `Config` object, `UIProvider`.
*   **Outputs:** A hydrated `WorkflowContext` object containing the web-features metadata, scraped specification context, and local WPT tree paths.
*   **Spec sections:** A spec URL with a `#fragment` is cut down to that section: the section element or heading the anchor is in, up to the next heading at the same level. If the anchor isn't found, the whole document is used, with a warning.
*   **Spec anchors:** While converting a spec to Markdown, wpt-gen records where each definition, heading and section id falls in the text (`WorkflowContext.spec_anchors`), so a spec quote can later be traced to the anchors it falls under.
*   **LLM Integration:** None. This phase is entirely focused on gathering local and remote factual data deterministically to feed the subsequent phases.

## Phase 2: Requirements Extraction (`requirements_extraction.py`)

*   **Responsibility:** Synthesizes specification text into structured, granular technical requirements. It supports categorized, iterative and single-prompt extraction modes.
*   **Inputs:** `WorkflowContext` (containing the spec context), `Config`, `LLMClient`, `UIProvider`, `jinja_env`, and an optional cache directory `Path`.
*   **Outputs:** A string of XML containing the extracted requirements, which is then attached to `WorkflowContext.requirements_xml`. The same requirements are kept as structured data in `WorkflowContext.requirements` and `requirements.json`, each with a verbatim `spec_quote`, the spec URL the quote was found in and the spec `anchors` it falls under: those inside the quote, and the nearest definition or heading id before it if the quote's first paragraph has none.
*   **LLM Integration:** Uses the LLM extensively to process the raw HTML/text of the spec and transform normative statements into isolated, testable requirements. It utilizes three different versions of prompts depending on configuration flags:
    *   **Categorized (Default):** Extracts requirements in one call that sorts each into one category: Existence, Common Use Cases, Error Scenarios, Invalidation or Integration. Requirements are numbered in category order, and the call names the categories it found none in, with a reason. A feature whose compat data keys are all CSS properties or types uses Values and Layout instead.
        *   **System Prompt:** `requirements_extraction_categorized_system.jinja`
        *   **User Prompt:** `requirements_extraction_categorized.jinja`
    *   **Iterative (via `--detailed-requirements` flag):** Iterates through the specification chunk by chunk for very large and complex specs.
        *   **System Prompt:** `requirements_extraction_iterative_system.jinja`
        *   **User Prompt:** `requirements_extraction_iterative.jinja`
    *   **Single Prompt (via `--single-prompt-requirements` flag):** A simpler approach attempting extraction in a single pass without categorization.
        *   **System Prompt:** `requirements_extraction_system.jinja`
        *   **User Prompt:** `requirements_extraction.jinja`
    *   A request that still fails after the LLM client's retries fails the phase. So does a categorized response that was cut off.
    *   The feature description only sets the scope: the prompts say to follow the spec where they disagree. In categorized extraction, the call also reports claims in the description that the spec contradicts, each with the spec text that contradicts it. A claim is kept only if that text is found in the spec; it's printed as a warning and saved as `description_conflicts` in `requirements.json`.
    *   In categorized extraction, normative text includes plain statements of behavior, values in tables, "equivalent to" definitions and algorithm steps with an observable result, as well as MUST and SHALL. Each rule is asked for once, but requirements that share a spec quote are all kept: one algorithm can define several behaviors that tests check separately.

## Related Tests (`related_tests.py`, with `--find-related-tests`)

*   **Responsibility:** Finds tests in WPT that test the feature's requirements but aren't mapped to it, such as tests mapped only to a broader feature, so the audit doesn't report their requirements as gaps. Runs between Phase 2 and Phase 3, only with `--find-related-tests`.
*   **Steps:**
    1. One model call (`related_tests_terms_system.jinja`, `related_tests_terms.jinja`) picks up to 12 distinctive search terms from the requirements: interface, method, attribute or CSS names.
    2. `git grep` finds the tracked files that use the terms as whole words. Files in `resources/`, `support/` and similar directories, references, and tests already mapped to the feature are left out; WPT's `SourceFile` drops any other non-test files. Files with a `<link rel="help">` to one of the spec sections the run read, or an anchor in them, come first; then those that match the most distinct terms, then the most matches. The first 40 are kept.
    3. A second model call (`related_tests_judge_system.jinja`, `related_tests_judge.jinja`) reads the requirements and the numbered lines around each file's matches, and names the files that assert a requirement, with the requirement ids and the subtest that tests them. Unknown files and ids are dropped.
    4. Up to 20 confirmed tests, with their dependencies, join the tests the audit reads, in a `<related_test_batch>` of their own.
*   **Outputs:** `related_tests.json` in the state directory: the terms, each candidate with its matches per term, and each related test with the requirements it covers, the reason and the features it's mapped to today, for reviewing those mappings. `--resume-from related_tests` searches again. An audit run without the option doesn't read the related tests of an earlier run.
*   **LLM Integration:** Both calls use the `related_tests` phase's model.

## Phase 3: Coverage Audit (`coverage_audit.py`)

*   **Responsibility:** Performs a delta analysis by comparing the synthesized requirements against the local test suite. This phase identifies gaps in coverage and produces high-level test suggestions.
*   **Inputs:** `WorkflowContext` (with requirements and local test tree), `Config`, `LLMClient`, `UIProvider`, `jinja_env`.
*   **Outputs:** A string of XML representing the audit response, saved to `WorkflowContext.audit_response`. wpt-gen parses the worksheet in it once, into each requirement's `status` (`covered` or `uncovered`) and cited `tests` in `requirements.json`. It then builds one test suggestion per uncovered requirement, instead of using the suggestions the audit writes, and warns if the audit wrote a different number. The suggestions keep their requirement's id, quote, spec URL and anchors, and are saved to `WorkflowContext.test_suggestions` and, beside the audit response, to `test_suggestions.json`.
*   **LLM Integration:** Uses the LLM to cross-reference extracted requirements with existing test files to intelligently determine what new tests are needed. It automatically partitions requirements into chunks (e.g., `max_threshold=40`) to remain within context limits. The phase fails if any partition's request fails, or if the merged worksheet doesn't have exactly one row per requirement.
    *   **System Prompt:** `coverage_audit_system.jinja`
    *   **User Prompt:** `coverage_audit.jinja`

## Test Planning (`planning.py`)

*   **Responsibility:** Between Phases 3 and 4, groups the test suggestions into test files, so that one generator agent writes each file instead of one agent per suggestion.
*   **Inputs:** `WorkflowContext` (with `test_suggestions`, the audit's verdicts and any related tests), `Config`, `LLMClient`, `UIProvider`, `jinja_env`.
*   **Steps:**
    1. One model call (`test_planning_system.jinja`, `test_planning.jinja`) reads the suggestions, the files in the target directory, and up to 20 existing tests with what each covers and the features it's mapped to. A single suggestion needs no call.
    2. wpt-gen checks that the plan places every suggestion exactly once: in a file, or skipped with a reason. A suggestion that the plan leaves out gets a test of its own. Other features the plan says a file also checks are dropped if web-features doesn't have them.
    3. A planned file that already exists is extended. The planner is asked to extend only tests that aren't mapped to another feature, because WPT maps whole files. If it plans to extend one anyway, approval offers a new file instead, and `--yes-tests` picks that.
*   **Target directory:** `--output-dir` if it's set, or else the directory with most of the tests mapped to the feature. If none are mapped, the one with most of the related tests.
*   **Outputs:** `WorkflowContext.test_plan` and `test_plan.json`: the target directory, each planned file with the requirements it covers, and the skipped requirements.
*   **LLM Integration:** The call uses the `planning` phase's model.

## Phase 4: Test Generation (`generation.py`)

*   **Responsibility:** Asks the user to approve each planned test file, and translates the approved ones into functional WPT-compliant code (e.g., JavaScript tests, Reftests, or Crashtests) using specific style guide instructions.
*   **Inputs:** `WorkflowContext` (with the audit response, `test_suggestions` and `test_plan`), `Config`, `LLMClient`, `UIProvider`, `jinja_env`.
*   **Outputs:** A list of generated test files, each represented as a tuple of `(Path, string content, suggestion_xml)`. Saves the initial versions of these files to disk. `agent_usage.json` in the state directory has each agent's time, model calls, tool calls and tokens.
*   **Run records:** When an agent finishes, each test it wrote gets a final run and lint. The agent's last ones are reused if no file changed after them. `generated_tests.json` has the results under `run`: the browser and its version, each subtest's result, the agent's earlier attempts, any lint findings, and the failures the agent blames on the browser. Tests that fail their final run or lint are listed under "Needs review" in the summary, and so are planned tests whose agent never reported any files. `--fail-on-flagged` makes either one exit with an error. Manual and visual tests, and every test under `--skip-run`, are linted but not run.
*   **LLM Integration:** One agent per planned file, with the `wpt-generator` skill and tools to search, write, lint and run tests. It starts with what it would otherwise look up: the spec sections (if they're 60,000 characters or less together), the files in the target directory and the WPT style guide.
    *   **System Prompt:** `adk_test_generator_system.jinja`
    *   **User Prompt:** `adk_test_generator.jinja`


## Phase 5: Web Features Mapping (`mapping.py`)

*   **Responsibility:** Maps each generated test to the web features it covers, in its directory's `WEB_FEATURES.yml` (RFC 237 `rules:` format), and checks the result with WPT's own tooling.
*   **Inputs:** `WorkflowContext` (generated tests, the feature IDs the generator declared for each test, and the manifest resolved at the start of the run), `Config`, `UIProvider`, the state directory.
*   **Steps:**
    1. WPT's `SourceFile` decides which generated files are tests; references and helpers are never mapped.
    2. Each test is mapped to the features the generator declared for it (by default, the target feature only), plus any it was already mapped to.
    3. The planned mappings are listed and confirmed before anything is written. Mappings that need a judgment call are flagged for review: extra features the generator declared (with its reason), existing mappings that are kept, and features the directory's rules add. `--yes-tests` skips the prompt. Feature IDs that aren't in web-features stop the mapping before anything is written.
    4. `wptgen/metadata.py` writes the rules as text, keeping comments and rule order.
    5. If any file changed, WPT's web-features manifest is rebuilt from the working tree. It's a problem if a test isn't mapped as planned, or if another test under an edited directory lost a mapping; those edits are left for review.
    6. If the rules can't all be written, or WPT can't build the manifest with them, the `WEB_FEATURES.yml` files are put back as they were, so later runs aren't blocked.
*   **Problems:** Mapping problems never fail the run, since the generated tests are kept either way. They're listed at the end of the run, and the resume file is kept, so `wpt-gen generate <feature> --resume` retries the mapping alone.
*   **Outputs:** `web_features_mapping.json` and `web_features_manifest.after.json` (not cached) in the state directory.
*   **LLM Integration:** None. The generator declares features through `report_generation_complete`.
*   **Opt out:** `--no-wf-yml-update`. Not run for ChromeStatus IDs.
