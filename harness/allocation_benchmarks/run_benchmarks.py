"""Seeded synthetic allocation comparisons; writes results next to this file."""
import json
import random
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2] / "backend"
sys.path.insert(0, str(BACKEND))

from apps.allocation.engine import AllocationCandidate, AllocationProblem, greedy_allocate, optimize_allocation  # noqa: E402


def build_case(size, distribution, seed=20261208):
    rng = random.Random(seed + size + sum(map(ord, distribution)))
    nodes = []
    node_count = max(10, min(30, size))
    for node_id in range(node_count):
        caps = {}
        for index in range(size):
            sku = f"SKU-{index:03}"
            if distribution == "concentrated":
                if node_id == 0:
                    caps[sku] = 2
            elif distribution == "spread":
                if node_id == index % node_count:
                    caps[sku] = 1
            elif distribution == "store_heavy":
                if node_id < node_count - 2 and rng.random() < 0.22:
                    caps[sku] = 1
                elif node_id >= node_count - 2:
                    caps[sku] = 2
            elif distribution == "scarce":
                if rng.random() < 0.12:
                    caps[sku] = rng.randint(1, 3)
            elif distribution == "mixed":
                if rng.random() < 0.4:
                    caps[sku] = rng.randint(1, 3)
        nodes.append(AllocationCandidate(node_id + 1, f"NODE-{node_id:02}", caps, float(node_id + 1)))
    demands = {f"SKU-{index:03}": 1 for index in range(size)}
    return AllocationProblem(demands, tuple(nodes), True)


def run():
    rows = []
    for size in (1, 5, 10, 25, 50):
        for distribution in ("concentrated", "spread", "store_heavy", "scarce", "mixed"):
            problem = build_case(size, distribution)
            baseline = greedy_allocate(problem)
            optimized = optimize_allocation(problem, max_states=50_000, max_seconds=0.1)
            rows.append({
                "sku_count": size, "distribution": distribution,
                "greedy_feasible": baseline is not None,
                "greedy_shipments": len(baseline[1]) if baseline else None,
                "greedy_distance_km": baseline[2] if baseline else None,
                "optimizer_feasible": optimized.feasible,
                "optimizer_shipments": optimized.shipment_count if optimized.feasible else None,
                "optimizer_distance_km": optimized.total_distance_km,
                "explored_states": optimized.explored_states,
                "elapsed_ms": optimized.elapsed_ms,
                "optimality_proven": optimized.optimality_proven,
                "shipment_count_optimality_proven": optimized.shipment_count_optimality_proven,
                "termination_reason": optimized.termination_reason,
                "fallback_to_greedy": optimized.fallback_to_greedy,
            })
    target = Path(__file__).with_name("benchmark_results.json")
    target.write_text(json.dumps({"seed": 20261208, "input_kind": "synthetic deterministic fixtures", "results": rows}, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {len(rows)} benchmark cases to {target}")
    wins = [r for r in rows if r["greedy_feasible"] and r["optimizer_feasible"] and r["optimizer_shipments"] < r["greedy_shipments"]]
    print(f"Cases with fewer shipments than greedy: {len(wins)}")
    for row in wins[:5]:
        print(f"{row['sku_count']} SKUs {row['distribution']}: {row['greedy_shipments']} -> {row['optimizer_shipments']} shipments")


if __name__ == "__main__":
    run()
