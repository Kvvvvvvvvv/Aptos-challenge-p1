"""Write machine-readable and readable evidence for a harness execution."""
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import uuid


def new_report(config, dataset_seed):
    try:
        commit = subprocess.run(["git", "rev-parse", "HEAD"], check=True, capture_output=True,
                                text=True, timeout=3).stdout.strip()
    except Exception:
        commit = "unknown"
    return {
        "run_id": str(uuid.uuid4()), "dataset_seed": dataset_seed,
        "application_version": commit,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "ended_at": None,
        "configuration": config,
        "checks": {name: {"status": "NOT RUN"} for name in (
            "workload", "invariants_before", "invariants_during", "invariants_after",
            "idempotency_replays", "crash_injection", "saga_recovery", "reservation_expiry",
            "allocation_benchmarks", "regression_suite",
        )},
        "errors": [],
    }


def finalize_report(report, output_dir):
    report["ended_at"] = datetime.now(timezone.utc).isoformat()
    root = Path(output_dir)
    root.mkdir(parents=True, exist_ok=True)
    json_path = root / f"{report['run_id']}.json"
    markdown_path = root / f"{report['run_id']}.md"
    json_path.write_text(json.dumps(report, indent=2, default=str) + "\n", encoding="utf-8")
    lines = [f"# Verification run {report['run_id']}", "",
             f"- Dataset seed: `{report['dataset_seed']}`",
             f"- Git commit: `{report['application_version']}`",
             f"- Started: {report['started_at']}", f"- Ended: {report['ended_at']}", "",
             "## Checks", "", "| Check | Result |", "|---|---|"]
    for key, check in report["checks"].items():
        lines.append(f"| {key.replace('_', ' ').title()} | **{check.get('status', 'NOT RUN')}** |")
    for key, check in report["checks"].items():
        lines.extend(["", f"## {key.replace('_', ' ').title()}", "", "```json",
                      json.dumps(check, indent=2, default=str), "```"])
    if report["errors"]:
        lines.extend(["", "## Errors", "", "```json", json.dumps(report["errors"], indent=2), "```"])
    markdown_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return json_path, markdown_path
