"""No linkedin-mdp workflow may run on a schedule; legacy report and sync jobs are manual-only."""

from __future__ import annotations

from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def _workflow_files() -> list[Path]:
    files = sorted(WORKFLOWS.glob("*.yml")) + sorted(WORKFLOWS.glob("*.yaml"))
    assert files, "missing .github/workflows"
    return files


def _active_text(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    return "\n".join(line.split("#", 1)[0] for line in text.splitlines())


def _workflow_text(name: str) -> str:
    path = WORKFLOWS / name
    assert path.is_file(), f"missing workflow {path}"
    return _active_text(path)


def test_no_workflow_declares_a_scheduled_trigger() -> None:
    offenders = []
    for path in _workflow_files():
        text = _active_text(path)
        if "schedule:" in text or "cron:" in text:
            offenders.append(path.name)
    assert offenders == [], f"scheduled workflows remain: {offenders}"


def test_google_doc_report_workflow_is_manual_only() -> None:
    text = _workflow_text("morning-report.yml")
    assert "schedule:" not in text
    assert "cron:" not in text
    assert "workflow_dispatch:" in text
    assert "vars.GOOGLE_DOC_REPORT_ENABLED" not in text


def test_legacy_connections_sync_workflow_is_manual_only() -> None:
    text = _workflow_text("sync-linkedin.yml")
    assert "schedule:" not in text
    assert "cron:" not in text
    assert "workflow_dispatch:" in text
