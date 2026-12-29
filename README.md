# WPT-Gen: AI-Powered Web Platform Test Generation

[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)

**WPT-Gen** is an agentic CLI tool designed to increase browser interoperability by automating the creation of [Web Platform Tests (WPT)](https://web-platform-tests.org/).

To bridge the gap between W3C Specifications and local WPT repositories, WPT-Gen uses Large Language Models (LLMs) to proactively identify testing gaps and generate high-quality, compliant test cases.

## Forging a Unified Web

Browser interoperability is critical for the web. While the W3C and WHATWG write specifications, translating those specs into exhaustive tests is historically manual and error-prone. **WPT-Gen** tackles this challenge by:
- **Reducing Manual Effort:** Automating the tedious process of mapping spec assertions to existing tests.
- **Ensuring High Coverage:** Identifying missing edge cases and suggesting specific test scenarios.
- **Standardizing Compliance:** Generating tests that adhere to strict WPT style guides and directory structures.

![wpt-gen](https://github.com/user-attachments/assets/9ef29fac-4e22-40ff-a3d1-ef27d18461e9)

## Key Features

*   **Context Assembly:** Automatically resolves Web Feature IDs (via `web-features`) to fetch specification and MDN documentation (if available), using BeautifulSoup and Markdownify to preserve critical code blocks and semantic structure.
*   **Deep Local Analysis:** Uses WPT's web-features manifest for your local checkout to identify a feature's existing tests and their dependencies.
*   **Gap Analysis:** Compares technical requirements synthesized from specifications against current test coverage to pinpoint missing assertions.
*   **Test Suggestions:** Brainstorms specific, actionable test scenarios (test suggestions) that address identified gaps.
*   **Automated Generation:** Produces atomic, WPT-compliant HTML and JavaScript test files based on user-approved test suggestions using an autonomous agent powered by `google-adk`.
*   **Multi-Provider Support:** Built-in support for Google Gemini (via `google-genai` and thinking models), OpenAI, and Anthropic models.

**Also for ChromeStatus Integration:** Optionally, you can provide a ChromeStatus feature ID instead of a Web Feature ID. This pulls data directly from the ChromeStatus API (`chromestatus.com`) to drive the requirements extraction and coverage audit phases.

## How it Works

WPT-Gen follows a structured, multi-phase agentic workflow. Each phase is designed to build upon the last, culminating in high-quality, verified test cases.

```mermaid
flowchart TD
    subgraph Phase1[Phase 1: Context Assembly]
    subgraph CS[Alternative ChromeStatus Workflow]
            I[ChromeStatus Feature] --> J[Specs/Explainers]
            I --> K[Extract Existing Tests]
        end
        subgraph WF[Web Features Workflow]
            C[Local WPT Repo] --> D[Index Existing Tests]
            A[Web Feature] --> B[Scrape Specs/MDN]
        end
        
    end

    subgraph Phase2[Phase 2: Requirement Extraction]
        B & J --> E{{Requirements Extraction}}
    end

    subgraph Phase3[Phase 3: Coverage Audit]
        E & D & K --> F{{Coverage Audit}}
        F --> G[test suggestions]
    end

    subgraph Phase4[Phase 4: Test Generation]
        G --> P{{Plan Test Files}}
        P --> H{{Generate WPT Tests}}
    end

    subgraph Phase5[Phase 5: Web Features Mapping]
        H --> M[Map Tests in WEB_FEATURES.yml]
    end

    classDef llm fill:#4B0082,stroke:#333,stroke-width:2px;
    class E,F,P,H llm;
```

### Workflow Phases

For an in-depth explanation of the internal logic, inputs, outputs, and LLM integrations for each phase, see the [Workflow Phases Documentation](docs/workflow-phases.md).

1.  **Phase 1: Context Assembly:** Aggregates the "Source of Truth" from external documentation (W3C Specs, MDN) or ChromeStatus feature entries, and identifies existing test coverage in the local WPT repository.
2.  **Phase 2: Requirements Extraction:** Uses an LLM to synthesize specification text into structured, granular technical requirements. Supports categorized and iterative extraction modes.
3.  **Phase 3: Coverage Audit:** Performs a delta analysis by comparing the synthesized requirements against the local test suite. This phase outputs an audit worksheet and high-level test suggestions.
4.  **Phase 4: Test Generation:** Groups the test suggestions into test files, and translates the ones you approve into functional WPT-compliant code (Testharness, Reftests, or Crashtests) using an autonomous agent powered by `google-adk`, which leverages specialized file-system tools and style guide instructions.
5.  **Phase 5: Web Features Mapping:** Maps each generated test to its web features in `WEB_FEATURES.yml`, after you confirm the mappings, and checks the result with WPT's web-features manifest. `--no-wf-yml-update` turns it off.

## Prerequisites

*   **Python 3.11+**
*   **Local WPT Repository:** A local checkout of [web-platform-tests/wpt](https://github.com/web-platform-tests/wpt).
*   **API Key:** An API key for a supported LLM (Gemini, OpenAI, or Anthropic).

## Installation

### From PyPI (Recommended)

```bash
pip install wpt-gen
```

### From Source (Development)

```bash
# Clone the repository
git clone https://github.com/GoogleChromeLabs/wpt-gen.git
cd wpt-gen

# Install the package (using a virtual environment is recommended)
python -m venv .venv
source .venv/bin/activate
make install
```

## Configuration

WPT-Gen uses a combination of a YAML configuration file and environment variables.

### 1. Environment Variables
You must export the API key for your chosen provider. These are never stored on disk.

```bash
export GEMINI_API_KEY="your_gemini_api_key"
# OR
export OPENAI_API_KEY="your_openai_api_key"
# OR
export ANTHROPIC_API_KEY="your_anthropic_api_key"
```

### 2. YAML Configuration (`wpt-gen.yml`)
Run `wpt-gen init` to generate a `wpt-gen.yml` configuration file with sensible defaults:

```bash
wpt-gen init --wpt-path /path/to/your/local/wpt
```

This will create a configuration file that looks like this:

```yaml
default_provider: gemini
wpt_path: /path/to/your/local/wpt  # Path to your local WPT checkout

providers:
  gemini:
    default_model: gemini-4-neon
    categories:
      lightweight: gemini-4-hydrogen
      reasoning: gemini-4-neon
  openai:
    default_model: gpt-5.2-high
    categories:
      lightweight: gpt-5-mini
      reasoning: gpt-5.2-high
  anthropic:
    default_model: claude-opus-4-6
    categories:
      lightweight: claude-sonnet-4-6
      reasoning: claude-opus-4-6


phase_model_mapping:
  requirements_extraction: reasoning
  coverage_audit: reasoning
  generation: lightweight
```

By default, wpt-gen uses WPT's own tools in `wpt_path`: `./wpt run` and `./wpt lint` for tests, and `./wpt web-features-manifest` to find the tests mapped to a feature. To use other tools, use these options:

| Setting | Description |
| :--- | :--- |
| `test_command` | Command that runs one test, as a list of arguments. It must write a raw (mozlog) log to `{log_path}`. wpt-gen reads the results from that file and reports an error if the runner doesn't write it. |
| `lint_command` | Command that lints one test, as a list of arguments. |
| `command_cwd` | Folder the two commands run in. Defaults to the current folder. |
| `test_timeout` / `lint_timeout` | Defaults: 60 and 15. |
| `wpt_tools_path` | Folder holding WPT's `tools/`, if not `wpt_path`. wpt-gen builds the web-features manifest and classifies test files with these tools. |
| `python_command` | The Python that classifies test files, and builds the manifest when `wpt_tools_path` is set or on Windows. It needs PyYAML. Defaults to wpt-gen's own Python. |

The commands may use `{wpt_path}`, `{test_path}` (relative to `wpt_path`) and `{abs_test_path}`, and must pass one of the last two, since wpt-gen runs and lints one test at a time. `test_command` also takes `{log_path}`. Relative paths are relative to the current folder.

### 3. Managing Configuration via CLI
You can use the built-in `config` command group to view or modify your settings without opening the YAML file manually.

- **View Configuration:**
  ```bash
  wpt-gen config show
  ```
- **Update Configuration:** Use dot-notation to set specific values.
  ```bash
  wpt-gen config set default_provider "openai"
  wpt-gen config set providers.gemini.default_model "gemini-4-neon"
  ```

## Usage

The primary interface is the `generate` command, which requires a **Web Feature ID** (as defined in the [web-features](https://github.com/web-platform-dx/web-features) repository).

### Basic Generation

```bash
wpt-gen generate font-family
```

### Common Options

| Option | Shorthand | Description |
| :--- | :--- | :--- |
| `web_feature_id` | (Arg) | **Required.** The ID of the feature (e.g., `font-family`, `popover`). |
| `--provider` | `-p` | Override the default LLM provider (`gemini`, `openai`, `anthropic`). |
| `--wpt-dir` | `-w` | Override the path to the local web-platform-tests repository. |
| `--draft` | | Enable fetching metadata from the draft features directory. |
| `--config` | `-c` | Path to a custom `wpt-gen.yml` file. |

**Note:** You can run `wpt-gen generate --help` to see a full list of all 20+ options (including manual overrides). For more detailed information, see the [CLI Command Reference](docs/cli.md).

### Single Test Generation

The `generate-single` command allows you to bypass the audit phases and directly generate a single WPT test from a behavior description.

```bash
wpt-gen generate-single "description of the behavior to test" --spec-urls https://example.com/spec
```

### Common Options

| Option | Shorthand | Description |
| :--- | :--- | :--- |
| `description` | (Arg) | **Required.** The specific behavior description to test. |
| `--spec-urls` | | Comma-separated list of specification URLs for the feature. **(Required if `--web-feature-id` is not provided)** |
| `--web-feature-id` | `-f` | Optional web feature ID (e.g., `grid`, `popover`). **(Required if `--spec-urls` is not provided)** |
| `--title` | `-t` | Optional title for the test suggestion. |
| `--test-type` | | Optional test type (e.g., `testharness`, `wdspec`). |
| `--provider` | `-p` | Override the default LLM provider. |
| `--wpt-dir` | `-w` | Override the path to the local web-platform-tests repository. |

## ChromeStatus Usage

The `chromestatus` command allows for a more targeted workflow by leveraging ChromeStatus feature entries directly. This is useful for features that may not yet be fully represented in the `web-features` repository.

### Basic Generation

```bash
wpt-gen chromestatus <feature_id>
```

### Common Options

| Option | Shorthand | Description |
| :--- | :--- | :--- |
| `feature_id` | (Arg) | **Required.** The numeric ID of the ChromeStatus feature. |
| `--provider` | `-p` | Override the default LLM provider. |
| `--wpt-dir` | `-w` | Override the path to the local web-platform-tests repository. |
| `--config` | `-c` | Path to a custom `wpt-gen.yml` file. |

**Note:** The `chromestatus` command fetches data from `chromestatus.com/api/v0/features/{feature_id}` and uses the feature's name and summary to drive the requirements extraction and coverage audit phases.

## Other Commands

*   `wpt-gen audit`: Perform a gap analysis and generate coverage blueprints without generating WPT files.
*   `wpt-gen clear-cache`: Clear the existing cached data for wpt-gen.
*   `wpt-gen config`: Manage WPT-Gen configuration.
*   `wpt-gen doctor`: Verify that all system prerequisites are met.
*   `wpt-gen init`: Initialize a new wpt-gen configuration file interactively.
*   `wpt-gen list-models`: Display the configured LLM models for the active provider.
*   `wpt-gen version`: Print the version of wpt-gen.

## Running Inside a Chromium Checkout

WPT-Gen can write and run tests in Chromium's copy of WPT with Chromium's own tools. Run it from `chromium/src` with this `wpt-gen.yml`:

```yaml
wpt_path: third_party/blink/web_tests/external/wpt
wpt_tools_path: third_party/wpt_tools/src
python_command: vpython3
test_timeout: 180
lint_timeout: 30
test_command: ["vpython3", "third_party/blink/tools/run_wpt_tests.py", "-t", "Default", "-p", "headless_shell", "--no-show-results", "--no-retry-failures", "--ignore-default-expectations", "--skipped=ignore", "--log-raw={log_path}", "external/wpt/{test_path}"]
lint_command: ["vpython3", "third_party/wpt_tools/src/wpt", "--venv=third_party/wpt_tools/src", "--skip-venv-setup", "lint", "--repo-root={wpt_path}", "--ignore-glob=*-expected.txt", "--ignore-glob=*.ini", "--ignore-glob=*DIR_METADATA", "--ignore-glob=*OWNERS", "--ignore-glob=config.tmpl.json", "{abs_test_path}"]
```

*   `-t Default` runs your own `out/Default` build, so tests run against your unlanded changes too.
*   `test_command` needs `run_wpt_tests.py --log-raw`.
*   Results are always judged from the log, so `-expected.txt` baselines don't hide failures.


## Development

### Running Tests
We use `pytest` for unit and integration testing. Run tests easily via:

```bash
make test
```

### Linting & Formatting
We use `ruff` to maintain code quality and `mypy` for type checking. You can run these using `make` commands:

```bash
# Lint and format
make lint-fix

# Type check
make typecheck

# Run all checks (format, lint, typecheck, tests)
make check

# Prepare for PR (runs lint-fix, typecheck, and test)
make presubmit
```

### Release Process

WPT-Gen utilizes a CI/CD pipeline via GitHub Actions. Creating and publishing a new **GitHub Release** (e.g., `v1.0.0`) automatically triggers the `publish.yml` workflow, which securely builds and uploads the package to PyPI. For more details, see the [Contributing Guide](docs/contributing.md).

## AI Assistant Integration

This repository includes a `GEMINI.md` and a suite of AI skills in the `.agents/skills/` directory to help AI assistants (like Gemini Code Assist) better understand the project's architecture, dependencies, and testing standards. You can point your AI assistant to `GEMINI.md` for a comprehensive overview of how to contribute accurately to the codebase.

## License

Apache 2.0. See [LICENSE](LICENSE) for more information.

## Source Code Headers

Every file containing source code must include copyright and license information.

Apache header:

    Copyright 2026 Google LLC

    Licensed under the Apache License, Version 2.0 (the "License");
    you may not use this file except in compliance with the License.
    You may obtain a copy of the License at

        https://www.apache.org/licenses/LICENSE-2.0

    Unless required by applicable law or agreed to in writing, software
    distributed under the License is distributed on an "AS IS" BASIS,
    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
    See the License for the specific language governing permissions and
    limitations under the License.
