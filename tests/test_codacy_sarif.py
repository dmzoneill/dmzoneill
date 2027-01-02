"""Tests for the SARIF preparation step in the central Codacy workflow."""

import copy
import json
import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "codacy.yaml"


def workflow_permissions(block, indent):
    """Read one permissions mapping from the workflow."""
    marker = "\n" + " " * indent + "permissions:\n"
    result = {}
    for line in block.split(marker, 1)[1].splitlines():
        if not line.startswith(" " * (indent + 2)) or line.lstrip().startswith("steps:"):
            break
        key, value = line.strip().split(": ", 1)
        result[key] = value
    return result


def workflow_field(step, key, value):
    """Store a scalar workflow field."""
    if key == "with":
        step[key] = {}
    elif value in ("true", "false"):
        step[key] = value == "true"
    else:
        step[key] = value


def workflow_step(block):
    """Read one step from this workflow."""
    name, _, rest = block.partition("\n")
    step = {"name": name, "with": {}}
    lines = rest.splitlines()
    current = ""
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        if line.startswith("        ") and not line.startswith("         ") and not line.lstrip().startswith("#"):
            current, _, value = line.strip().partition(":")
            value = value.strip()
            if current == "run" and value == "|":
                body = []
                while index < len(lines) and (not lines[index] or lines[index].startswith("          ")):
                    body.append(lines[index])
                    index += 1
                step["run"] = textwrap.dedent("\n".join(body)).rstrip("\n") + "\n"
            else:
                workflow_field(step, current, value)
        elif current == "with" and line.startswith("          ") and ": " in line:
            key, value = line.strip().split(": ", 1)
            step["with"][key] = value
    return step


def load_workflow():
    """Read the fields tested here from this workflow without third-party dependencies."""
    text = WORKFLOW.read_text(encoding="utf-8")
    top, jobs = text.split("\njobs:\n", 1)
    job_header, steps_text = jobs.split("\n    steps:\n", 1)
    blocks = ("\n" + steps_text).split("\n      - name: ")
    return {
        "permissions": workflow_permissions(top, 0),
        "jobs": {
            "codacy-security-scan": {
                "permissions": workflow_permissions(job_header + "\n", 4),
                "steps": [workflow_step(block) for block in blocks[1:]],
            }
        },
    }


def make_run(tool, entries, rules=None):
    """Build a Codacy-style run. Each entry is (rule index, file index, message)."""
    if rules is None:
        rules = [{"id": "R1", "name": tool + " rule"}]
    files = []
    results = []
    for rule_index, file_index, message in entries:
        while len(files) <= file_index:
            files.append({"location": {"uri": f"{tool}-{len(files)}.txt"}})
        results.append(
            {
                "ruleIndex": rule_index,
                "ruleId": rules[rule_index]["id"] if rule_index >= 0 else "unknown",
                "message": {"text": message},
                "level": "warning",
                "locations": [
                    {
                        "physicalLocation": {
                            "artifactLocation": {
                                "index": file_index,
                                "uri": files[file_index]["location"]["uri"],
                            },
                            "region": {"startLine": 1},
                        }
                    }
                ],
                "partialFingerprints": {"primaryLocationLineHash": message},
            }
        )
    return {
        "tool": {"driver": {"name": tool, "version": "1.0", "rules": rules}},
        "results": results,
        "invocations": [{"executionSuccessful": True, "workingDirectory": {"uri": "file:///codacy"}}],
        "artifacts": files,
    }


def document(*runs):
    """Wrap runs in a SARIF document."""
    return {"version": "2.1.0", "runs": list(runs)}


def resolved_results(doc):
    """Resolve each result's tool, rule and files for comparison."""
    resolved = []
    for run in doc["runs"]:
        driver = run["tool"]["driver"]
        for original in run.get("results", []):
            result = copy.deepcopy(original)
            index = result.pop("ruleIndex", -1)
            rule = driver["rules"][index] if index >= 0 else None
            for location in result.get("locations", []) + result.get("relatedLocations", []):
                artifact = location["physicalLocation"]["artifactLocation"]
                if artifact.get("index", -1) >= 0:
                    artifact["index"] = run["artifacts"][artifact["index"]]
            resolved.append(json.dumps([driver["name"], rule, result], sort_keys=True))
    return sorted(resolved)


class CodacySarifTest(unittest.TestCase):
    """Execute the workflow script as GitHub Actions does."""

    def setUp(self):
        """Load the workflow and create temporary directories."""
        self.workflow = load_workflow()
        self.steps = self.workflow["jobs"]["codacy-security-scan"]["steps"]
        self.prepare = next(step for step in self.steps if step.get("id") == "prepare_sarif")
        temp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, temp)
        self.work = temp / "work"
        self.runner = temp / "runner"
        self.work.mkdir()
        self.runner.mkdir()

    def execute(self, content):
        """Run the preparation script and return selected output and logs."""
        if isinstance(content, (dict, list)):
            content = json.dumps(content).encode("utf-8")
        source = self.work / "results.sarif"
        if content is not None:
            source.write_bytes(content)
        output = self.runner / "github-output"
        output.write_text("", encoding="utf-8")
        env = dict(os.environ, RUNNER_TEMP=str(self.runner), GITHUB_OUTPUT=str(output))
        process = subprocess.run(
            ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", self.prepare["run"]],
            cwd=self.work,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        selected = output.read_text(encoding="utf-8").strip().removeprefix("sarif_file=")
        path = self.work / selected
        if content is not None:
            self.assertEqual(source.read_bytes(), content)
        return path, process.stdout

    def normalized(self, doc):
        """Return successfully normalized SARIF."""
        path, log = self.execute(doc)
        self.assertEqual(path, self.runner / "codacy-results.sarif", log)
        return json.loads(path.read_text(encoding="utf-8"))


class MergeTests(CodacySarifTest):
    """Verify merging, index remapping and category assignment."""

    def test_merge_preserves_all_findings_and_references(self):
        """Repeated tools merge while retaining rule, file and finding details."""
        tool = "Eslint-8 (reported by Codacy)"
        first = make_run(tool, [(0, 0, "one"), (1, 1, "two")], [{"id": "A"}, {"id": "B"}])
        second = make_run(
            tool,
            [(0, 0, "three"), (1, 1, "one"), (-1, 0, "four")],
            [{"id": "B"}, {"id": "C"}],
        )
        second["results"][0]["relatedLocations"] = copy.deepcopy(second["results"][1]["locations"])
        second["results"][1]["properties"] = {"artifactLocation": {"index": 99}}
        other = make_run("Bandit (reported by Codacy)", [(0, 0, "one")])
        empty = make_run("Trivy (reported by Codacy)", [])
        original = document(first, other, second, empty, copy.deepcopy(second))
        result = self.normalized(original)

        self.assertEqual(resolved_results(original), resolved_results(result))
        self.assertEqual(
            [run["tool"]["driver"]["name"] for run in result["runs"]],
            [tool, "Bandit (reported by Codacy)", "Trivy (reported by Codacy)"],
        )
        merged = result["runs"][0]
        self.assertEqual(len(merged["results"]), 8)
        self.assertEqual(len(merged["invocations"]), 3)
        self.assertEqual([rule["id"] for rule in merged["tool"]["driver"]["rules"]], ["A", "B", "C"])
        self.assertEqual(result["runs"][2]["results"], [])
        categories = [run["automationDetails"]["id"] for run in result["runs"]]
        self.assertEqual(len(categories), len(set(categories)))
        self.assertEqual(self.normalized(result), result)

    def test_more_than_twenty_runs(self):
        """Reduce the 21 runs seen in a Seedarr scan to one run per tool."""
        names = ["Trivy"] * 6 + ["Opengrep"] * 5 + ["ESLint"] * 2 + ["PMD"] * 2
        names += ["Stylelint", "Markdownlint", "Shellcheck", "Jackson", "Agentlinter", "SonarC#"]
        original = document(
            *[make_run(name + " (reported by Codacy)", [(0, 0, f"finding-{i}")]) for i, name in enumerate(names)]
        )
        result = self.normalized(original)
        self.assertEqual(len(original["runs"]), 21)
        self.assertEqual(len(result["runs"]), 10)
        self.assertEqual(resolved_results(original), resolved_results(result))

    def test_single_and_empty_runs(self):
        """Single runs and documents without runs remain valid."""
        single = document(make_run("Bandit", [(0, 0, "one")]))
        result = self.normalized(single)
        self.assertEqual(resolved_results(single), resolved_results(result))
        self.assertEqual(self.normalized(document()), document())
        empty_tool = document(make_run("Bandit", []))
        self.assertEqual(self.normalized(empty_tool)["runs"][0]["results"], [])

    def test_category_collisions_and_versions(self):
        """Different tools, versions and existing categories get distinct categories."""
        first = make_run("Tool A", [(0, 0, "one")])
        second = make_run("Tool-A", [(0, 0, "two")])
        third = copy.deepcopy(first)
        third["tool"]["driver"]["version"] = "2.0"
        fourth = make_run("Other", [])
        fourth["automationDetails"] = {"id": "codacy/tool-a/", "guid": "existing"}
        result = self.normalized(document(first, second, third, fourth))
        categories = [run["automationDetails"]["id"] for run in result["runs"]]
        self.assertEqual(len(categories), 4)
        self.assertEqual(len(set(categories)), 4)
        self.assertEqual(result["runs"][3]["automationDetails"], fourth["automationDetails"])

    def test_conflicting_rule_definitions_are_retained(self):
        """Rules with the same ID but different definitions are both preserved."""
        first = make_run("Bandit", [(0, 0, "one")], [{"id": "A", "name": "first"}])
        second = make_run("Bandit", [(0, 0, "two")], [{"id": "A", "name": "second"}])
        original = document(first, second)
        result = self.normalized(original)
        self.assertEqual(len(result["runs"][0]["tool"]["driver"]["rules"]), 2)
        self.assertEqual(resolved_results(original), resolved_results(result))

    def test_unmergeable_runs_are_preserved(self):
        """Unsupported or broken references keep the original runs separately."""
        for change in ("unsupported", "bad-index"):
            with self.subTest(change=change):
                first = make_run("Bandit", [(0, 0, "one")])
                second = make_run("Bandit", [(0, 0, "two")])
                if change == "unsupported":
                    second["logicalLocations"] = [{"name": "example"}]
                else:
                    second["results"][0]["ruleIndex"] = 42
                path, log = self.execute(document(first, second))
                result = json.loads(path.read_text(encoding="utf-8"))
                self.assertIn("::warning::Could not merge", log)
                self.assertEqual(len(result["runs"]), 2)
                for run, expected in zip(result["runs"], [first, second]):
                    restored = dict(run)
                    restored.pop("automationDetails")
                    self.assertEqual(restored, expected)


class InvalidAndWorkflowTests(CodacySarifTest):
    """Verify fallback behavior and unchanged workflow settings."""

    def test_empty_and_invalid_files_fall_back_without_failing(self):
        """Invalid input is left for the existing non-blocking upload step."""
        cases = [
            None,
            b"",
            b'{"version":"2.1.0","runs":[',
            b"\xff\xfe",
            b"[]",
            b"null",
            b'{"version":"2.1.0"}',
            b'{"version":"2.1.0","runs":[{}]}',
            b'{"version":"2.1.0","runs":null}',
            b'{"version":"2.0.0","runs":[]}',
            b'{"version":"2.1.0","runs":[],"value":NaN}',
        ]
        for content in cases:
            with self.subTest(content=content):
                path, log = self.execute(content)
                self.assertEqual(path, self.work / "results.sarif")
                self.assertIn("::warning::Could not prepare Codacy SARIF", log)

    def test_workflow_remains_nonblocking(self):
        """Scanning and uploading retain their permissions and non-blocking behavior."""
        job = self.workflow["jobs"]["codacy-security-scan"]
        self.assertEqual(self.workflow["permissions"], {"contents": "read"})
        self.assertEqual(job["permissions"], {"actions": "read", "contents": "read", "security-events": "write"})
        scan = next(step for step in self.steps if step["name"] == "Run Codacy Analysis CLI")
        upload = next(step for step in self.steps if step["name"] == "Upload SARIF results file")
        for step in (scan, self.prepare, upload):
            self.assertTrue(step["continue-on-error"])
        self.assertEqual(self.prepare["if"], upload["if"])
        self.assertLess(self.steps.index(self.prepare), self.steps.index(upload))
        expected = "${{ steps.prepare_sarif.outputs.sarif_file || 'results.sarif' }}"
        self.assertEqual(upload["with"]["sarif_file"], expected)


if __name__ == "__main__":
    unittest.main()
