"""Pure, deterministic greedy and branch-and-bound allocation algorithms."""
from dataclasses import dataclass
from math import ceil, fsum, isfinite
from time import monotonic
from typing import Mapping


@dataclass(frozen=True)
class AllocationCandidate:
    node_id: int
    node_code: str
    capacities: Mapping[str, int]
    distance_km: float | None


@dataclass(frozen=True)
class AllocationProblem:
    demands: Mapping[str, int]
    candidates: tuple[AllocationCandidate, ...]
    distance_available: bool


@dataclass(frozen=True)
class AllocationLine:
    sku_code: str
    node_id: int
    node_code: str
    quantity: int


@dataclass(frozen=True)
class NodeSelection:
    node_id: int
    node_code: str
    distance_km: float | None


@dataclass(frozen=True)
class AllocationResult:
    feasible: bool
    allocations: tuple[AllocationLine, ...]
    selected_nodes: tuple[NodeSelection, ...]
    shipment_count: int
    total_distance_km: float | None
    algorithm_used: str
    optimality_proven: bool
    shipment_count_optimality_proven: bool
    explored_states: int
    termination_reason: str
    fallback_to_greedy: bool
    elapsed_ms: float
    greedy_shipment_count: int | None
    greedy_total_distance_km: float | None
    distance_metric: str

    def as_dict(self) -> dict:
        selected = [
            {"node_id": n.node_id, "node_code": n.node_code, "distance_km": n.distance_km}
            for n in self.selected_nodes
        ]
        allocations = [
            {
                "sku_code": line.sku_code,
                "node_id": line.node_id,
                "node_code": line.node_code,
                "quantity": line.quantity,
            }
            for line in self.allocations
        ]
        reasons = []
        for node in self.selected_nodes:
            sku_codes = sorted({line.sku_code for line in self.allocations if line.node_id == node.node_id})
            if len(sku_codes) > 1:
                reason = f"Supplies eligible stock for multiple requested SKUs: {', '.join(sku_codes)}."
            elif sku_codes:
                reason = f"Supplies eligible stock for requested SKU {sku_codes[0]}."
            else:
                reason = "Selected by the feasible node-set search."
            if self.distance_metric == "haversine_km":
                reason += " Included in the minimum-distance feasible node set."
            reasons.append({"node_id": node.node_id, "node_code": node.node_code, "reason": reason})
        if self.optimality_proven:
            overall = "The search proved this node set optimal for shipment count, then distance."
        elif self.shipment_count_optimality_proven:
            overall = "The search proved the minimum shipment count; distance data was unavailable."
        else:
            overall = f"Best feasible result found before search stopped ({self.termination_reason}); optimality is unproven."
        distance_delta = None
        shipment_delta = None
        if self.greedy_shipment_count is not None:
            shipment_delta = self.greedy_shipment_count - self.shipment_count
        if self.total_distance_km is not None and self.greedy_total_distance_km is not None:
            distance_delta = round(self.greedy_total_distance_km - self.total_distance_km, 6)
        return {
            "selected_nodes": selected,
            "allocations": allocations,
            "shipment_count": self.shipment_count,
            "total_distance_km": self.total_distance_km,
            "algorithm_used": self.algorithm_used,
            "optimality_proven": self.optimality_proven,
            "shipment_count_optimality_proven": self.shipment_count_optimality_proven,
            "explored_states": self.explored_states,
            "search_termination_reason": self.termination_reason,
            "fallback_to_greedy": self.fallback_to_greedy,
            "elapsed_ms": self.elapsed_ms,
            "distance_metric": self.distance_metric,
            "greedy_baseline": {
                "shipment_count": self.greedy_shipment_count,
                "total_distance_km": self.greedy_total_distance_km,
            },
            "comparison": {
                "shipments_saved": shipment_delta,
                "distance_km_saved": distance_delta,
            },
            "explanations": reasons,
            "summary": overall,
        }


def validate_problem(problem: AllocationProblem) -> None:
    if not problem.demands:
        raise ValueError("At least one SKU demand is required.")
    for sku_code, quantity in problem.demands.items():
        if not isinstance(quantity, int) or isinstance(quantity, bool) or quantity <= 0:
            raise ValueError(f"Demand for {sku_code} must be a positive integer.")
    node_ids = set()
    for candidate in problem.candidates:
        if candidate.node_id in node_ids:
            raise ValueError(f"Duplicate fulfilment node {candidate.node_id}.")
        node_ids.add(candidate.node_id)
        for sku_code, capacity in candidate.capacities.items():
            if sku_code not in problem.demands:
                raise ValueError(f"Unexpected SKU {sku_code} in node capacity.")
            if not isinstance(capacity, int) or isinstance(capacity, bool) or capacity < 0:
                raise ValueError(f"Capacity for {sku_code} must be a nonnegative integer.")
        if problem.distance_available and (
            candidate.distance_km is None
            or not isfinite(candidate.distance_km)
            or candidate.distance_km < 0
        ):
            raise ValueError("Every candidate needs a finite nonnegative distance when distance is enabled.")


def _node_order(candidate: AllocationCandidate, distance_available: bool):
    if distance_available:
        return (candidate.distance_km, candidate.node_code, candidate.node_id)
    return (candidate.node_code, candidate.node_id)


def _allocate_with_nodes(problem, nodes):
    lines = []
    for sku_code in sorted(problem.demands):
        remaining = problem.demands[sku_code]
        for node in sorted(nodes, key=lambda n: _node_order(n, problem.distance_available)):
            capacity = node.capacities.get(sku_code, 0)
            quantity = min(capacity, remaining)
            if quantity:
                lines.append(AllocationLine(sku_code, node.node_id, node.node_code, quantity))
                remaining -= quantity
            if remaining == 0:
                break
        if remaining:
            return None
    used_ids = {line.node_id for line in lines}
    used_nodes = tuple(
        sorted((n for n in nodes if n.node_id in used_ids), key=lambda n: _node_order(n, problem.distance_available))
    )
    distance = (
        round(fsum(n.distance_km for n in used_nodes), 6)
        if problem.distance_available
        else None
    )
    return tuple(lines), used_nodes, distance


def greedy_allocate(problem: AllocationProblem):
    """Nearest-node-per-SKU baseline; each SKU is handled independently."""
    validate_problem(problem)
    ordered = sorted(problem.candidates, key=lambda n: _node_order(n, problem.distance_available))
    per_sku = {}
    for sku_code in sorted(problem.demands):
        remaining = problem.demands[sku_code]
        for node in ordered:
            quantity = min(node.capacities.get(sku_code, 0), remaining)
            if quantity:
                per_sku.setdefault(sku_code, []).append(
                    AllocationLine(sku_code, node.node_id, node.node_code, quantity)
                )
                remaining -= quantity
            if remaining == 0:
                break
        if remaining:
            return None
    lines = tuple(line for sku in sorted(per_sku) for line in per_sku[sku])
    used_ids = {line.node_id for line in lines}
    used_nodes = tuple(n for n in ordered if n.node_id in used_ids)
    distance = round(fsum(n.distance_km for n in used_nodes), 6) if problem.distance_available else None
    return lines, used_nodes, distance


def optimize_allocation(
    problem: AllocationProblem,
    *,
    max_states: int = 50_000,
    max_seconds: float = 0.1,
) -> AllocationResult:
    """Minimize node count, then distance, with a bounded exact subset search.

    The nearest-per-SKU baseline is a valid incumbent and remains the explicit
    fallback if search limits are reached before finding a better feasible set.
    """
    validate_problem(problem)
    if max_states <= 0 or max_seconds <= 0:
        raise ValueError("Search limits must be positive.")
    started = monotonic()
    baseline = greedy_allocate(problem)
    if baseline is None:
        return AllocationResult(
            feasible=False,
            allocations=(),
            selected_nodes=(),
            shipment_count=0,
            total_distance_km=None,
            algorithm_used="branch_and_bound",
            optimality_proven=True,
            shipment_count_optimality_proven=True,
            explored_states=0,
            termination_reason="INFEASIBLE",
            fallback_to_greedy=False,
            elapsed_ms=round((monotonic() - started) * 1000, 3),
            greedy_shipment_count=None,
            greedy_total_distance_km=None,
            distance_metric="haversine_km" if problem.distance_available else "unavailable",
        )

    baseline_lines, baseline_nodes, baseline_distance = baseline
    best = (baseline_lines, baseline_nodes, baseline_distance)
    ordered = sorted(problem.candidates, key=lambda n: _node_order(n, problem.distance_available))
    demands = dict(problem.demands)
    sku_codes = tuple(sorted(demands))

    # A safe lower bound: for each SKU, at least ceil(demand / largest single
    # candidate capacity) nodes are needed. The largest of those bounds applies
    # simultaneously to the node subset count.
    lower_bound = 0
    for sku_code, demand in demands.items():
        max_cap = max((node.capacities.get(sku_code, 0) for node in ordered), default=0)
        if max_cap == 0:
            max_cap = 1
        lower_bound = max(lower_bound, ceil(demand / max_cap))
    lower_bound = max(1, lower_bound)

    suffix = [{sku: 0 for sku in sku_codes} for _ in range(len(ordered) + 1)]
    for index in range(len(ordered) - 1, -1, -1):
        suffix[index] = {
            sku: suffix[index + 1][sku] + ordered[index].capacities.get(sku, 0)
            for sku in sku_codes
        }

    explored = 0
    stopped_reason = None
    proved_search = True
    baseline_count = len(baseline_nodes)
    best_key = (baseline_count, baseline_distance if baseline_distance is not None else 0.0,
                tuple(node.node_code for node in baseline_nodes))

    for target_count in range(lower_bound, baseline_count + 1):
        target_best = None
        target_best_key = None
        selected = []
        selected_caps = {sku: 0 for sku in sku_codes}

        def visit(start_index, selected_distance):
            nonlocal explored, stopped_reason, proved_search, best, best_key, target_best, target_best_key
            if stopped_reason:
                return
            if explored >= max_states:
                stopped_reason = "STATE_LIMIT"
                proved_search = False
                return
            explored += 1
            if monotonic() - started >= max_seconds:
                stopped_reason = "TIME_LIMIT"
                proved_search = False
                return

            if all(selected_caps[sku] >= demands[sku] for sku in sku_codes):
                allocation = _allocate_with_nodes(problem, selected)
                if allocation is not None:
                    lines, used_nodes, distance = allocation
                    key = (
                        len(used_nodes),
                        distance if distance is not None else 0.0,
                        tuple(node.node_code for node in used_nodes),
                    )
                    if key < best_key:
                        best = allocation
                        best_key = key
                    if len(used_nodes) == target_count and (
                        target_best_key is None or key < target_best_key
                    ):
                        target_best = allocation
                        target_best_key = key
                return

            slots = target_count - len(selected)
            if slots <= 0 or len(ordered) - start_index < slots:
                return
            # Capacity upper bound and per-SKU node-count lower bound.
            needed_nodes = 0
            for sku in sku_codes:
                deficit = demands[sku] - selected_caps[sku]
                remaining_total = suffix[start_index][sku]
                if remaining_total < deficit:
                    return
                if deficit > 0:
                    max_remaining = max(
                        (node.capacities.get(sku, 0) for node in ordered[start_index:]),
                        default=0,
                    )
                    if max_remaining == 0:
                        return
                    needed_nodes = max(needed_nodes, ceil(deficit / max_remaining))
            if needed_nodes > slots:
                return

            # Because candidates are ordered by nondecreasing distance, the
            # next `slots` candidates give a valid lower bound on this branch's
            # distance cost. No distance pruning is attempted without real data.
            if problem.distance_available and target_best_key is not None:
                cheapest = fsum(
                    ordered[i].distance_km
                    for i in range(start_index, min(len(ordered), start_index + slots))
                )
                if selected_distance + cheapest > target_best_key[1] + 1e-12:
                    return

            index = start_index
            node = ordered[index]
            selected.append(node)
            for sku in sku_codes:
                selected_caps[sku] += node.capacities.get(sku, 0)
            visit(index + 1, selected_distance + (node.distance_km or 0.0))
            for sku in sku_codes:
                selected_caps[sku] -= node.capacities.get(sku, 0)
            selected.pop()
            visit(index + 1, selected_distance)

        visit(0, 0.0)
        if stopped_reason:
            break
        if target_best is not None:
            best = target_best
            best_key = target_best_key
            break

    elapsed_ms = round((monotonic() - started) * 1000, 3)
    fallback = (
        stopped_reason is not None
        and best[0] == baseline_lines
        and best[1] == baseline_nodes
    )
    shipment_proven = stopped_reason is None
    overall_proven = shipment_proven and problem.distance_available
    termination = stopped_reason or (
        "OPTIMAL" if problem.distance_available else "DISTANCE_UNAVAILABLE"
    )
    return AllocationResult(
        feasible=True,
        allocations=best[0],
        selected_nodes=tuple(
            NodeSelection(n.node_id, n.node_code, n.distance_km) for n in best[1]
        ),
        shipment_count=len(best[1]),
        total_distance_km=best[2],
        algorithm_used="greedy_fallback" if fallback else "branch_and_bound",
        optimality_proven=overall_proven,
        shipment_count_optimality_proven=shipment_proven,
        explored_states=explored,
        termination_reason=termination,
        fallback_to_greedy=fallback,
        elapsed_ms=elapsed_ms,
        greedy_shipment_count=baseline_count,
        greedy_total_distance_km=baseline_distance,
        distance_metric="haversine_km" if problem.distance_available else "unavailable",
    )
