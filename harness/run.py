"""Command-line entry point for reproducible project verification runs."""
import argparse
from dataclasses import asdict
import json
import os
from pathlib import Path
import subprocess
import sys
import traceback

HARNESS_DIR = Path(__file__).resolve().parent
ROOT = HARNESS_DIR.parent
BACKEND = ROOT / "backend"
if not BACKEND.exists():
    # In the backend image, the Django project lives at /app and the harness
    # is mounted/copied separately at /harness.
    ROOT = Path("/app")
    BACKEND = ROOT
    HARNESS_DIR = Path("/harness")
sys.path.insert(0, str(BACKEND))
sys.path.insert(0, str(HARNESS_DIR))


def _load_dotenv(path):
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        os.environ.setdefault(name.strip(), value.strip().strip("\"'"))


_load_dotenv(ROOT / ".env")
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.testing_sqlite")

import django  # noqa: E402

django.setup()

from reports.writer import finalize_report, new_report  # noqa: E402

import importlib.util  # noqa: E402

_config_spec = importlib.util.spec_from_file_location(
    "harness_config", HARNESS_DIR / "config" / "settings.py"
)
_config_module = importlib.util.module_from_spec(_config_spec)
_config_spec.loader.exec_module(_config_module)
HarnessConfig = _config_module.HarnessConfig
validate_config = _config_module.validate_config


def _parser():
    parser = argparse.ArgumentParser(description="Run the Aptos P1 verification harness.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("invariants", help="Run read-only database invariant checks.")

    workload = subparsers.add_parser("workload", help="Run real API reservation and checkout attempts.")
    workload.add_argument("--attempts", type=int)
    workload.add_argument("--concurrency", type=int)
    workload.add_argument("--seed", type=int)

    replay = subparsers.add_parser("idempotency", help="Run cross-replica idempotency replays.")
    replay.add_argument("--count", type=int, default=500)
    replay.add_argument("--concurrency", type=int, default=50)
    replay.add_argument("--seed", type=int)

    crash = subparsers.add_parser("crash", help="SIGKILL one Compose API replica during live traffic.")
    crash.add_argument("--target", choices=("backend-1", "backend-2"), default="backend-1")
    crash.add_argument("--attempts", type=int, default=1000)
    crash.add_argument("--concurrency", type=int, default=100)
    crash.add_argument("--delay", type=float)
    crash.add_argument("--seed", type=int)

    expiry = subparsers.add_parser("expiry", help="Observe real-time reservation expiry (minimum 360 seconds).")
    expiry.add_argument("--seconds", type=int, default=360)

    subparsers.add_parser("allocation", help="Run the deterministic optimizer/greedy benchmark suite.")

    regression = subparsers.add_parser("regression", help="Run the backend pytest suite.")
    regression.add_argument("-k", "--keyword")
    return parser


def _status_for(report):
    statuses = [check.get("status", "NOT RUN") for check in report["checks"].values()]
    if "FAIL" in statuses:
        return "FAIL"
    if "INCONCLUSIVE" in statuses:
        return "INCONCLUSIVE"
    if "PASS" in statuses:
        return "PASS"
    return "NOT RUN"


def main(argv=None):
    args = _parser().parse_args(argv)
    config = HarnessConfig.from_env()
    validate_config(config)
    report = new_report(asdict(config), config.seed)
    checks = report["checks"]

    try:
        if args.command == "invariants":
            from invariant_checks.database import check_database_invariants
            checks["invariants_before"] = check_database_invariants()
        elif args.command == "workload":
            from load_tests.checkout_workload import run_checkout_workload
            result = run_checkout_workload(config, args.attempts, args.concurrency, args.seed)
            checks["workload"] = result
            checks["invariants_before"] = result["invariants_before"]
            checks["invariants_during"] = {
                "status": "FAIL" if any(row.get("status") != "PASS" for row in result["invariants_during"]) else "PASS",
                "samples": result["invariants_during"],
            }
            checks["invariants_after"] = result["invariants_after"]
        elif args.command == "idempotency":
            from scenarios.idempotency_replay import run_replay_suite
            checks["idempotency_replays"] = run_replay_suite(config, args.count, args.concurrency, args.seed)
        elif args.command == "crash":
            from fault_injection.crash_replica import run_crash_during_checkout
            checks["crash_injection"] = run_crash_during_checkout(
                config, args.target, args.attempts, args.concurrency, args.delay, args.seed
            )
        elif args.command == "expiry":
            from scenarios.expiry_observation import run_six_minute_observation
            checks["reservation_expiry"] = run_six_minute_observation(config, args.seconds)
        elif args.command == "allocation":
            from allocation_benchmarks.run_benchmarks import run as run_benchmarks
            run_benchmarks()
            result_path = HARNESS_DIR / "allocation_benchmarks" / "benchmark_results.json"
            results = json.loads(result_path.read_text(encoding="utf-8"))["results"]
            wins = [row for row in results if row["optimizer_feasible"] and row["greedy_feasible"]
                    and row["optimizer_shipments"] < row["greedy_shipments"]]
            unproven = [row for row in results if row["optimizer_feasible"] and not row["optimality_proven"]]
            checks["allocation_benchmarks"] = {
                "status": "PASS" if wins and not unproven else "INCONCLUSIVE",
                "dataset_cases": len(results), "strict_shipment_count_improvements": len(wins),
                "optimality_unproven_cases": unproven, "results_file": str(result_path),
            }
        elif args.command == "regression":
            env = os.environ.copy()
            env["DJANGO_SETTINGS_MODULE"] = os.getenv(
                "HARNESS_TEST_SETTINGS", "config.settings.testing_sqlite"
            )
            command = [sys.executable, "-m", "pytest", "-q"]
            if args.keyword:
                command.extend(["-k", args.keyword])
            completed = subprocess.run(command, cwd=BACKEND, env=env, capture_output=True,
                                       text=True, timeout=1800)
            checks["regression_suite"] = {
                "status": "PASS" if completed.returncode == 0 else "FAIL",
                "exit_code": completed.returncode,
                "stdout": completed.stdout[-12000:], "stderr": completed.stderr[-6000:],
                "settings_module": env["DJANGO_SETTINGS_MODULE"],
            }
    except Exception as exc:
        report["errors"].append({"command": args.command, "error": repr(exc),
                                 "traceback": traceback.format_exc()})
        for key, check in checks.items():
            if check.get("status") == "NOT RUN":
                checks[key] = {"status": "NOT RUN"}
        key = {
            "invariants": "invariants_before", "workload": "workload",
            "idempotency": "idempotency_replays", "crash": "crash_injection",
            "expiry": "reservation_expiry", "allocation": "allocation_benchmarks",
            "regression": "regression_suite",
        }[args.command]
        checks[key] = {"status": "FAIL", "error": repr(exc)}
    json_path, markdown_path = finalize_report(report, config.report_dir)
    status = _status_for(report)
    print(f"Run status: {status}")
    print(f"JSON report: {json_path}")
    print(f"Markdown report: {markdown_path}")
    return {"PASS": 0, "NOT RUN": 2, "INCONCLUSIVE": 2, "FAIL": 1}[status]


if __name__ == "__main__":
    raise SystemExit(main())
