# CLI Command Reference

This document provides a detailed reference for all commands and options available in the `wpt-gen` CLI.

## `wpt-gen generate`

Generate Web Platform Tests for a specific web feature.

**Usage:**
```bash
wpt-gen generate [OPTIONS] WEB_FEATURE_ID
```

### Arguments

| Argument | Description |
| :--- | :--- |
| `WEB_FEATURE_ID` | **Required.** The ID of the feature (e.g., `grid`, `popover`) as defined in the `web-features` repository. |

### How existing tests are found

`wpt-gen` reads WPT's own `WEB_FEATURES_MANIFEST.json` to find the tests mapped to a feature, so it always matches WPT's `WEB_FEATURES.yml` rules. At the start of each run it builds the manifest for the checkout's current state (HEAD plus any uncommitted changes) with `./wpt web-features-manifest`.

Manifests are cached per checkout state in `<cache>/web-features-manifest/` and reused by later runs. If the manifest can't be obtained, the run stops. Each run records the checkout it used (HEAD, uncommitted changes) in `wpt_checkout.json` in the state directory, and the `web-features` git ref it read feature data from in `web_features_ref.json`.

After generation, `wpt-gen` maps each new test to the features the generator declared for it, asks you to confirm the mappings (flagging any beyond the target feature), and, if any `WEB_FEATURES.yml` changed, rebuilds the manifest to check the result (about a minute). The rebuilt manifest is saved with the run's outputs rather than cached.

### Options

#### General Options
| Option | Shorthand | Description | Default |
| :--- | :--- | :--- | :--- |
| `--provider` | `-p` | Override the default LLM provider (`gemini`, `openai`, `anthropic`). | From config |
| `--wpt-dir` | `-w` | Override the path to the local web-platform-tests repository. | From config |
| `--config` | `-c` | Path to a custom `wpt-gen.yml` file. | `~/.wpt-gen.yml` |
| `--output-dir` | `-o` | Directory where generated tests will be saved. | Local WPT repo |
| `--wf-yml-update` / `--no-wf-yml-update` | | Map each generated test to the feature in its directory's `WEB_FEATURES.yml` (RFC 237 `rules:` format), then rebuild WPT's web-features manifest to check it. See [Phase 5](workflow-phases.md#phase-5-web-features-mapping-mappingpy). | On |
| `--tentative` | | Generate test files with the `.tentative` flag. | |

#### Execution Control
| Option | Description |
| :--- | :--- |
| `--resume` | Resume the workflow from the last successful phase for this feature ID. |
| `--resume-from` | Resume the workflow explicitly from a specific phase (`context_assembly`, `requirements_extraction`, `related_tests`, `coverage_audit`, `planning`, `generation`). |
| `--state-dir` | Directory containing the necessary artifacts to hydrate the requested phase (alias: `--tests-dir`). |
| `--suggestions-only` | Stop after generating test suggestions. Skip the actual test file generation. |
| `--expand-specs` | Before extracting requirements, add the spec sections that define the feature's behavior beyond its own, chosen by a model from the specs its sections and mapped tests link to. See [Spec Expansion](workflow-phases.md#spec-expansion-spec_expansionpy-with---expand-specs). |
| `--find-related-tests` | Before the audit, search WPT for tests of the feature that aren't mapped to it, and audit those too. See [Related Tests](workflow-phases.md#related-tests-related_testspy-with---find-related-tests). |
| `--brief-suggestions` | Only generate test titles and descriptions for suggestions, omitting detailed test suggestions. |
| `--yes-tokens` | Automatically confirm all prompts related to LLM token counts. |
| `--yes-tests` | Automatically confirm and generate all proposed test suggestions without prompting. |
| `--yes-cache` | Automatically use the cache if it exists without prompting. |
| `--no-cache` | Automatically ignore and overwrite the cache if it exists without prompting. |
| `--max-parallel-requests` | Limit the number of concurrent asynchronous LLM requests. |
| `--skip-run` | Don't run generated tests in the local browser. |
| `--fail-on-flagged` | Exit with an error if any generated test fails its final local run, or an agent ends without reporting its files. See [Phase 4](workflow-phases.md#phase-4-test-generation-generationpy). |
| `--rebuild-manifest` | Build WPT's web-features manifest again instead of using the cached one for the checkout's current state. Not affected by `--no-cache`. |

#### Model Configuration
| Option | Description |
| :--- | :--- |
| `--use-lightweight` | Force the use of the provider's "lightweight" model for all phases. |
| `--use-reasoning` | Force the use of the provider's "reasoning" model for all phases. |
| `--show-responses`, `-s` | Print every raw LLM response to the console (useful for debugging). |
| `--include-thoughts` | Stream the underlying ADK model thoughts to stdout. |
| `--save-traces` | Save LLM interaction traces to the `.wptgen/traces/` directory. |
| `--temperature` | Global temperature setting for all LLM requests (e.g., `0.01`). Overrides phase-specific defaults. |
| `--max-retries` | Maximum number of retries for failed LLM calls. |
| `--timeout` | Timeout for individual LLM requests in seconds. |

#### Feature & Requirement Overrides
| Option | Shorthand | Description |
| :--- | :--- | :--- |
| `--spec-urls` | `-u` | Comma-separated list of W3C Spec URLs to use, bypassing automatic fetching. A URL with a `#fragment` uses only that section, so list several to include more sections, or leave the fragment off to use the whole document. |
| `--description` | `-d` | Provide a manual description/summary of the feature to the agent. |
| `--detailed-requirements` | | Use an iterative process to extract highly granular requirements (slower). |
| `--draft` | | Enable fetching metadata from the draft features directory. |
| `--web-features-ref` | | Git ref (commit, tag, or branch) of `web-platform-dx/web-features` to read feature data from, for both released and draft lookups. Defaults to `web_features_ref` from config, or `main`. |
| `--include-mdn-docs` | | Include MDN documentation in requirements extraction. |
| `--single-prompt-requirements` | | Use a single-prompt requirements extraction process (legacy). |

#### Local Test Runner
| Option | Description |
| :--- | :--- |
| `--run-on-browser` | Browser to use for the local WPT test runner (`chrome`, `firefox`, `safari`). |
| `--run-on-channel` | Release channel to use for the local WPT test runner (`canary`, `nightly`, `stable`, `dev`). |

Generated tests run through WPT's `./wpt run`, which can download a browser into the checkout's virtualenv. With the defaults, run `./wpt install --channel canary chrome browser` once in the WPT checkout. wpt-gen runs `./wpt` with its own Python. Run `./wpt` by hand with that Python too (for example, with wpt-gen's virtualenv active): WPT rebuilds its virtualenv, and removes any browser downloaded into it, when the Python changes. Safari also needs `safaridriver --enable` and WPT's `/etc/hosts` entries (`./wpt make-hosts-file`).

---

## `wpt-gen clear-cache`

Clears the local cache of scraped specifications and LLM responses.

**Usage:**
```bash
wpt-gen clear-cache [OPTIONS]
```

### Options
| Option | Shorthand | Description |
| :--- | :--- | :--- |
| `--config` | `-c` | Path to a custom `wpt-gen.yml` file. |

---

## `wpt-gen version`

Print the current version of `wpt-gen`.

**Usage:**
```bash
wpt-gen version
```

---

## `wpt-gen config`

Manage WPT-Gen configuration without manually editing the YAML file. If run without subcommands, it displays the currently active configuration.

**Usage:**
```bash
wpt-gen config [COMMAND]
```

### Commands

| Command | Description |
| :--- | :--- |
| `show` | Display the currently active, fully resolved configuration. |
| `set` | Update an individual configuration setting using dot-notation. |

### `wpt-gen config set`

Update an individual configuration setting. Modifies the local or global `wpt-gen.yml` file.

**Usage:**
```bash
wpt-gen config set <KEY> <VALUE> [OPTIONS]
```

**Examples:**
```bash
wpt-gen config set default_provider openai
wpt-gen config set providers.gemini.default_model gemini-3.7-flash
wpt-gen config set show_responses true
```

#### Options
| Option | Shorthand | Description |
| :--- | :--- | :--- |
| `--config` | `-c` | Path to a custom `wpt-gen.yml` file. |
