"""CI must use free or explicit CLB runners, without executing untrusted fork code.

The policy is in AGENTS.md, "GitHub Actions runner policy".
"""

import re
from pathlib import Path

import pytest

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
# Standard GitHub-hosted runners, free for this public repository. Larger runners are billed.
HOSTED = {"ubuntu-latest", "ubuntu-24.04", "windows-latest"}
# (workflow file, job) of jobs that need CLB network storage, a GPU or an installed HEC-RAS.
SELF_HOSTED_JOBS = set()
TRUSTED = (
    "github.event_name != 'pull_request' || "
    "github.event.pull_request.head.repo.full_name == github.repository"
)


def _jobs(text):
    """Read only job-level fields, leaving step scripts and YAML values untouched."""
    jobs = text.split("\njobs:\n", 1)[1]
    headers = list(re.finditer(r"(?m)^  ([\w-]+):\s*$", jobs))
    for index, header in enumerate(headers):
        end = headers[index + 1].start() if index + 1 < len(headers) else len(jobs)
        yield header[1], jobs[header.start() : end]


@pytest.mark.parametrize(
    "workflow", sorted(WORKFLOWS.glob("*.yml")), ids=lambda p: p.name
)
def test_jobs_use_standard_hosted_runners_or_existing_protected_manual_routes(workflow):
    text = workflow.read_text(encoding="utf-8")
    for name, job in _jobs(text):
        match = re.search(r"(?m)^    runs-on: (.+)$", job)
        assert match, (workflow.name, name)
        route = match[1]
        if workflow.name == "fast-hdf-macos.yml":
            assert name == "native-macos" and route == "macos-15"
            assert (
                "github.event_name == 'workflow_dispatch' && inputs.include_macos"
                in job
            )
            assert not re.search(
                r"(?m)^  (push|pull_request|schedule|workflow_run):", text
            )
            continue
        if workflow.name == "native-dss-macos.yml":
            assert name == "native-dss-macos" and route == "${{ matrix.runner }}"
            runners = re.findall(r"(?m)^\s+- runner: (.+)$", job)
            assert runners == ["macos-15", "macos-15-intel"]
            assert (
                "if: github.event_name == 'workflow_dispatch' && inputs.include_macos\n"
                in job
            )
            assert re.search(r"(?m)^        default: false$", text)
            assert not re.search(
                r"(?m)^  (push|pull_request|schedule|workflow_run|workflow_call|release):",
                text,
            )
            continue
        if (workflow.name, name) in SELF_HOSTED_JOBS:
            labels = [value.strip(" \"'") for value in route.strip("[]").split(",")]
            assert "self-hosted" in labels, (workflow.name, name, route)
            assert any(label.startswith("clb-ci-") for label in labels)
        elif route == "${{ matrix.runner }}":
            runners = re.findall(r"(?m)^\s+(?:- )?runner: (.+)$", job)
            assert runners and set(runners) <= HOSTED, (workflow.name, name, runners)
            assert len(runners) == len(re.findall(r"(?m)^\s+- os: ", job))
        else:
            assert route in HOSTED, (workflow.name, name, route)


@pytest.mark.parametrize(
    "workflow", sorted(WORKFLOWS.glob("*.yml")), ids=lambda p: p.name
)
def test_pull_request_jobs_do_not_execute_fork_code(workflow):
    text = workflow.read_text(encoding="utf-8")
    if not re.search(r"(?m)^  pull_request:", text):
        return
    for name, job in _jobs(text):
        condition = re.search(r"(?m)^    if: (.+)$", job)
        # Packaging's build/validate inherit the fork guard via needs: plan.
        if workflow.name == "packaging-dry-run.yml" and name in {"build", "validate"}:
            assert re.search(r"(?m)^    needs:.*plan", job)
            assert condition is None
            continue
        if workflow.name == "fast-hdf.yml" and name == "bounded-codeql":
            assert (
                "github.event_name == 'workflow_dispatch' && inputs.qualify_codeql"
                in condition[1]
            )
            continue
        assert condition and TRUSTED in condition[1], (workflow.name, name)


def test_dss_coverage_and_release_authorization_are_retained():
    dss = (WORKFLOWS / "native-dss.yml").read_text(encoding="utf-8")
    assert len(re.findall(r"backend: default", dss)) == 2
    assert "engine $expect" in dss and "--expect-backend auto" in dss
    assert len(re.findall(r"backend: native", dss)) == 2
    assert len(re.findall(r"backend: shadow", dss)) == 1
    assert "- os: linux" in dss and "- os: windows" in dss
    assert "--min-passed 600 $extra" in dss
    assert "python scripts/ci/native_dss_ci_guard.py engine" in dss
    release = dict(_jobs((WORKFLOWS / "publish-pypi.yml").read_text(encoding="utf-8")))[
        "publish"
    ]
    condition = re.search(r"(?m)^    if: (.+)$", release)[1]
    assert "vars.PUBLISH_PYPI == 'true'" in condition
    assert "github.event_name == 'workflow_dispatch'" in condition
    assert "github.event_name == 'release'" in condition
    assert "needs: validate" in release
    assert "name: pypi" in release
