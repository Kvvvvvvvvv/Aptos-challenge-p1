import pytest

from apps.allocation.engine import AllocationCandidate, AllocationProblem, greedy_allocate, optimize_allocation


def candidate(node_id, code, capacities, distance):
    return AllocationCandidate(node_id, code, capacities, distance)


def test_optimizer_minimizes_shipments_before_distance():
    problem = AllocationProblem(
        {"A": 1, "B": 1},
        (candidate(1, "NEAR-A", {"A": 1}, 1), candidate(2, "NEAR-B", {"B": 1}, 1),
         candidate(3, "FAR-BOTH", {"A": 1, "B": 1}, 8)), True,
    )
    baseline = greedy_allocate(problem)
    result = optimize_allocation(problem)
    assert len(baseline[1]) == 2
    assert result.shipment_count == 1
    assert result.total_distance_km == 8
    assert result.optimality_proven


def test_optimizer_uses_distance_as_tiebreaker_for_equal_shipment_count():
    problem = AllocationProblem(
        {"A": 1, "B": 1},
        (
            candidate(1, "FAR", {"A": 1, "B": 1}, 8),
            candidate(2, "NEAR", {"A": 1, "B": 1}, 3),
        ),
        True,
    )

    result = optimize_allocation(problem)

    assert result.shipment_count == 1
    assert result.total_distance_km == 3
    assert [node.node_code for node in result.selected_nodes] == ["NEAR"]
    assert result.optimality_proven


def test_optimizer_allows_split_sku_across_selected_nodes():
    problem = AllocationProblem({"A": 5}, (candidate(1, "A", {"A": 2}, 1), candidate(2, "B", {"A": 3}, 2)), True)
    result = optimize_allocation(problem)
    assert result.feasible
    assert sorted(line.quantity for line in result.allocations) == [2, 3]


def test_optimizer_does_not_claim_distance_optimal_without_distances():
    result = optimize_allocation(AllocationProblem({"A": 1}, (candidate(1, "A", {"A": 1}, None),), False))
    assert result.shipment_count_optimality_proven
    assert not result.optimality_proven
    assert result.total_distance_km is None
    assert result.termination_reason == "DISTANCE_UNAVAILABLE"


def test_optimizer_reports_unproven_on_tiny_state_limit():
    candidates = tuple(candidate(i, f"N{i}", {"A": 1}, float(i)) for i in range(1, 7))
    result = optimize_allocation(AllocationProblem({"A": 1}, candidates, True), max_states=1)
    assert result.feasible
    assert not result.optimality_proven
    assert result.termination_reason == "STATE_LIMIT"


def test_optimizer_reports_infeasible_when_any_sku_is_short():
    result = optimize_allocation(AllocationProblem({"A": 2}, (candidate(1, "N", {"A": 1}, 1),), True))
    assert not result.feasible
    assert result.termination_reason == "INFEASIBLE"


def test_invalid_demand_is_rejected():
    with pytest.raises(ValueError):
        optimize_allocation(AllocationProblem({"A": 0}, (), False))
