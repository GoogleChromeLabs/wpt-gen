# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Data models and parsers for generating WPT coverage reports."""

import re
from dataclasses import dataclass, field
from typing import Any
from bs4 import BeautifulSoup
from jinja2 import Environment, PackageLoader, select_autoescape

from wptgen.models import CSS_REQUIREMENT_CATEGORIES, REQUIREMENT_CATEGORIES


@dataclass
class RequirementAudit:
    """Represents the audit result for a single requirement."""

    id: str
    category: str
    text: str
    status: str  # "COVERED" or "UNCOVERED"
    tests: list[str] = field(default_factory=list)


@dataclass
class SuggestionData:
    """Represents a suggested test blueprint."""

    description: str
    title: str | None = None
    test_type: str | None = None
    pre_conditions: str | None = None
    steps: list[str] = field(default_factory=list)
    expected_result: str | None = None


def parse_audit_worksheet(worksheet_text: str) -> list[RequirementAudit]:
    """Parses the semi-structured audit worksheet text.

    Expected format:
    [Category Name]
    R1: Requirement text -> [COVERED by file.html]
    R2: Requirement text -> [UNCOVERED]

    A row can also be a list item, have a bold id, span lines, or have a note
    after its status.
    """
    results = []
    current_category = "Uncategorized"

    # Regex to match lines like "R1: text -> [COVERED by file.html]"
    row_start = r"^(?:[-*]\s+)?\**(R\d+)\**:\**\s*"
    row_start_re = re.compile(row_start)
    row_re = re.compile(
        row_start + r"(.*?)\s*->\s*\[(COVERED|UNCOVERED)(?:\s*by\s*([^\]]*))?\]"
    )

    lines: list[str] = []
    for line in filter(None, map(str.strip, worksheet_text.splitlines())):
        # A row without a status yet continues on the next line.
        if (
            lines
            and row_start_re.match(lines[-1])
            and not row_re.match(lines[-1])
            and not row_start_re.match(line)
        ):
            lines[-1] += f" {line}"
        else:
            lines.append(line)

    for line in lines:
        # Check if it's a category header
        if line.startswith("[") and line.endswith("]") and "->" not in line:
            current_category = line[1:-1].strip()
            continue

        match = row_re.match(line)
        if match:
            req_id = match.group(1)
            req_text = match.group(2)
            status = match.group(3)
            tests_str = match.group(4)

            tests = []
            if tests_str:
                # Handle comma-separated list of tests if present
                tests = [t.strip() for t in tests_str.split(",")]

            results.append(
                RequirementAudit(
                    id=req_id,
                    category=current_category,
                    text=req_text,
                    status=status,
                    tests=tests,
                )
            )

    return results


def parse_test_suggestions(suggestions_xml: str) -> list[SuggestionData]:
    """Parses the structured XML test suggestions."""
    results = []
    soup = BeautifulSoup(f"<root>{suggestions_xml}</root>", "xml")

    for suggestion in soup.find_all("test_suggestion"):
        description = suggestion.find("description")
        if not description:
            continue

        title = suggestion.find("title")
        test_type = suggestion.find("test_type")
        pre_conditions = suggestion.find("pre_conditions")
        expected_result = suggestion.find("expected_result")

        steps = []
        steps_tag = suggestion.find("steps")
        if steps_tag:
            steps = [step.text.strip() for step in steps_tag.find_all("step")]

        results.append(
            SuggestionData(
                description=description.text.strip(),
                title=title.text.strip() if title else None,
                test_type=test_type.text.strip() if test_type else None,
                pre_conditions=(
                    pre_conditions.text.strip() if pre_conditions else None
                ),
                steps=steps,
                expected_result=(
                    expected_result.text.strip() if expected_result else None
                ),
            )
        )

    return results


class MarkdownReportRenderer:
    """Renders parsed audit data into a specific Markdown format."""

    def __init__(self) -> None:
        self.env = Environment(
            loader=PackageLoader("wptgen", "templates"),
            autoescape=select_autoescape(),
        )
        self.template = self.env.get_template("report_render.jinja")

    def render(
        self,
        audit_rows: list[RequirementAudit],
        suggestions: list[SuggestionData],
    ) -> str:
        """Renders the report based on structured data."""
        data = self._prepare_data(audit_rows, suggestions)

        # Generate rule-based summary
        total = len(audit_rows)
        covered = sum(1 for row in audit_rows if row.status == "COVERED")
        uncovered = total - covered

        conclusion = (
            "No test suggestions found. This feature has great test coverage!"
            if uncovered == 0
            else "Some test suggestions are available. See below."
        )

        summary = (
            f"The audit analyzed {total} requirements extracted from the "
            f"specification. {covered} requirements are covered by existing "
            f"tests, and {uncovered} requirements lack test coverage."
        )

        data["conclusion"] = conclusion
        data["summary"] = summary

        return self.template.render(**data)

    def _prepare_data(
        self,
        audit_rows: list[RequirementAudit],
        suggestions: list[SuggestionData],
    ) -> dict[str, Any]:
        """Groups and maps data into the structure expected by the template."""

        css_names = {name for name, _ in CSS_REQUIREMENT_CATEGORIES}
        known = (
            CSS_REQUIREMENT_CATEGORIES
            if any(row.category in css_names for row in audit_rows)
            else REQUIREMENT_CATEGORIES
        )
        categories: dict[str, dict[str, Any]] = {
            cat_name: {
                "status": "No test suggestions applicable",
                "records": [],
            }
            for cat_name, _ in known
        }

        for row in audit_rows:
            cat_name = row.category or "Uncategorized"
            if cat_name not in categories:
                categories[cat_name] = {"status": "Not Covered", "records": []}

            evidence = "None"
            gaps = "None"
            if row.status == "COVERED":
                evidence = (
                    f'✅ Verified in `{", ".join(row.tests)}`'
                    if row.tests
                    else "✅ Verified"
                )
            else:
                gaps = f"❌ Missing test coverage for: {row.text}"

            categories[cat_name]["records"].append(
                {"requirement": row.text, "evidence": evidence, "gaps": gaps}
            )

        for _, cat_data in categories.items():
            if not cat_data["records"]:
                cat_data["status"] = "No test suggestions applicable"
                continue

            all_covered = all(
                item["gaps"] == "None" for item in cat_data["records"]
            )
            all_uncovered = all(
                item["evidence"] == "None" for item in cat_data["records"]
            )

            if all_covered:
                cat_data["status"] = "Covered"
            elif all_uncovered:
                cat_data["status"] = "Not Covered"
            else:
                cat_data["status"] = "Partially Covered"

        return {
            "categories": categories,
            "suggestions": suggestions,
        }
