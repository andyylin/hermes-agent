"""Fork PRs must resolve runners GitHub Hosted will actually start.

NousResearch runners (``blacksmith-*`` and the 32-core larger labels) are not
registered on this fork. A bare label queues with ``runner_id`` 0 and no
steps. A job-level ``if`` that reads ``matrix`` is rejected before any job
exists (run 42258444666). These checks evaluate the workflow files.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.ci import _gha_expr as gha

_REPO = Path(__file__).resolve().parents[2]
_WORKFLOWS = _REPO / ".github" / "workflows"
_FREE = frozenset({
    "ubuntu-latest",
    "ubuntu-24.04",
    "ubuntu-24.04-arm",
    "ubuntu-22.04",
    "ubuntu-22.04-arm",
    "windows-latest",
    "macos-latest",
    "macos-15",
    "macos-14",
    "macos-13",
})
_MATRIX_IF = re.compile(r"(^|[^.\w-])matrix\.")


def _yaml(path: Path) -> dict:
    yaml = pytest.importorskip("hermes_yaml")
    return yaml.safe_load(path.read_text(encoding="utf-8-sig"))


def _on(doc: dict) -> dict:
    # YAML 1.1 loaders read a bare "on:" key as boolean True.
    raw = doc.get("on") or doc.get(True) or {}
    return raw if isinstance(raw, dict) else {}


def _pull_request_unfiltered(doc: dict) -> bool:
    pull = _on(doc).get("pull_request")
    if pull is None and "pull_request" not in _on(doc):
        return False
    if not isinstance(pull, dict):
        return True
    return "paths" not in pull and "paths-ignore" not in pull


def _called_by_ci() -> set[str]:
    names = set()
    for job in _yaml(_WORKFLOWS / "ci.yaml")["jobs"].values():
        uses = job.get("uses")
        if isinstance(uses, str) and uses.startswith("./.github/workflows/"):
            names.add(uses.rsplit("/", 1)[-1])
    return names


def _reachable() -> list[Path]:
    called = _called_by_ci()
    found = []
    for path in sorted(_WORKFLOWS.glob("*.yml")) + sorted(_WORKFLOWS.glob("*.yaml")):
        doc = _yaml(path)
        if path.name in called or path.name == "ci.yaml" or _pull_request_unfiltered(doc):
            found.append(path)
        elif path.name == "ci-review-comment.yml":
            # workflow_run on CI, read from the default branch once this lands.
            found.append(path)
    return found


def _runner_labels(job: dict) -> list[str]:
    matrix = (job.get("strategy") or {}).get("matrix") or {}
    include = matrix.get("include") or []
    labels = []
    for row in include:
        if not isinstance(row, dict):
            continue
        if isinstance(row.get("runner"), str):
            labels.append(row["runner"])
        target = row.get("target")
        if isinstance(target, dict) and isinstance(target.get("runner"), str):
            labels.append(target["runner"])
    return labels or ["blacksmith-4vcpu-ubuntu-2404"]


def _context(owner: str, label: str) -> dict:
    return {
        "github": {"repository_owner": owner, "event_name": "pull_request"},
        "matrix": {"runner": label, "target": {"runner": label}},
        "inputs": {"runner": label, "bundle-arch": "amd64", "arch": "amd64"},
    }


def test_dependency_review_stays_when_the_graph_exists():
    """A missing dependency graph skips the action. Any other probe result still fails."""
    job = _yaml(_WORKFLOWS / "candidate-deploy-safety.yml")["jobs"]["dependency-review"]
    review = next(step for step in job["steps"] if step.get("uses", "").startswith("actions/dependency-review-action@"))
    assert review["if"] == "steps.graph.outputs.available == 'true'"
    probe = next(step for step in job["steps"] if step.get("id") == "graph")
    script = probe["run"]
    assert 'code" = "404"' in script or '[ "$code" = "404" ]' in script
    assert "exit 1" in script


def test_fork_docker_arm64_builds_on_native_arm():
    """linux/arm64 on this fork uses the free standard arm64 runner, not x64 ubuntu-24.04."""
    doc = _yaml(_WORKFLOWS / "docker.yml")
    for job_name in ("build", "publish"):
        job = doc["jobs"][job_name]
        rows = job["strategy"]["matrix"]["include"]
        arm = next(row for row in rows if row["arch"] == "arm64")
        amd = next(row for row in rows if row["arch"] == "amd64")
        assert arm["platform"] == "linux/arm64"
        assert gha.render(job["runs-on"], _context("andyylin", arm["runner"])) == "ubuntu-24.04-arm"
        assert gha.render(job["runs-on"], _context("NousResearch", arm["runner"])) == arm["runner"]
        assert gha.render(job["runs-on"], _context("andyylin", amd["runner"])) == "ubuntu-24.04"


def test_current_head_safety_job_runs_the_exact_sha_check():
    """The head job always runs the exact-SHA check. The historical row is a skipped job."""
    jobs = _yaml(_WORKFLOWS / "candidate-deploy-safety.yml")["jobs"]
    head = jobs["safety"]
    assert head["name"] == "deploy safety (head)"
    assert "strategy" not in head
    check = next(step for step in head["steps"] if step["name"] == "Run exact-SHA deploy-safety checks")
    assert "if" not in check
    guard = next(step for step in head["steps"] if step["name"] == "Current-head exact-SHA check completed")
    assert "steps.safety.outcome" in guard["run"]
    historical = jobs["safety-historical"]
    assert "matrix." not in historical["if"]
    ordinary = {"github": {"event_name": "pull_request", "head_ref": "cursor/v023-release-identity-2bae"}}
    evidence = {"github": {"event_name": "pull_request", "head_ref": "cursor/v0230-deploy-safety-7fa2"}}
    assert gha.condition(historical["if"], ordinary) is False
    assert gha.condition(historical["if"], evidence) is True


def test_job_level_if_does_not_read_matrix():
    """GitHub rejects the workflow file when a job ``if`` names ``matrix``."""
    offenders = []
    for path in sorted(_WORKFLOWS.glob("*.yml")) + sorted(_WORKFLOWS.glob("*.yaml")):
        for name, job in (_yaml(path).get("jobs") or {}).items():
            cond = job.get("if")
            if isinstance(cond, str) and _MATRIX_IF.search(cond):
                offenders.append(f"{path.name}:{name}")
    assert offenders == []


def _pull_request_any(doc: dict) -> bool:
    return "pull_request" in _on(doc)


def _path_filtered_pr() -> list[Path]:
    """PR workflows behind a ``paths`` filter: they run only when those files change."""
    reachable = set(_reachable())
    return [path for path in sorted(_WORKFLOWS.glob("*.yml")) + sorted(_WORKFLOWS.glob("*.yaml"))
            if path not in reachable and path.name not in _KNOWN_PAID_PATH_FILTERED
            and _pull_request_any(_yaml(path))]


# Pre-existing gaps, not started by the v1.0.2 merge PR. This set may only shrink.
_KNOWN_PAID_PATH_FILTERED = frozenset({"pm-bundle.yml", "sandbox-image.yml"})


def test_fork_pr_runners_are_free_hosted_labels():
    """This fork keeps NousResearch's labels and resolves its own to free runners."""
    _assert_free_on_fork(_reachable())


def test_path_filtered_pr_runners_are_free_hosted_labels():
    """A tag merge touches every path filter, so those jobs must also start on this fork.

    The v1.0.2 merge PR (#86) left ``Cold Windows SDK`` queued forever on
    ``blacksmith-4vcpu-windows-2025`` and ``windows-latest-32-arm-core``.
    """
    _assert_free_on_fork(_path_filtered_pr())


def _assert_free_on_fork(paths: list[Path]) -> None:
    paid_on_fork = []
    rewritten_upstream = []
    for path in paths:
        for name, job in _yaml(path)["jobs"].items():
            runs_on = job.get("runs-on")
            if not isinstance(runs_on, str):
                continue
            uses_matrix = "matrix." in runs_on or "inputs.runner" in runs_on
            for label in _runner_labels(job):
                fork = gha.render(runs_on, _context("andyylin", label))
                upstream = gha.render(runs_on, _context("NousResearch", label))
                if fork not in _FREE:
                    paid_on_fork.append(f"{path.name}:{name} {label!r} -> {fork!r}")
                if uses_matrix and (
                    label.startswith("blacksmith-") or "windows-latest-32" in label
                ) and upstream != label:
                    rewritten_upstream.append(f"{path.name}:{name} {label!r} -> {upstream!r}")
                if not uses_matrix and "blacksmith-" in runs_on and not str(upstream).startswith("blacksmith-"):
                    rewritten_upstream.append(f"{path.name}:{name} -> {upstream!r}")
    assert paid_on_fork == []
    assert rewritten_upstream == []
