"""Repeatable assessment inventory plan and customer locations."""
from dataclasses import dataclass
import random


@dataclass(frozen=True)
class AssessmentDataset:
    seed: int
    warehouses: tuple[dict, ...]
    stores: tuple[dict, ...]
    skus: tuple[dict, ...]
    stock_by_node_sku: dict[tuple[str, str], int]
    customers: tuple[dict, ...]


def generate_dataset(seed=20261208, sku_count=50, units_per_sku=1200, safety_stock=2,
                     warehouse_count=5, store_count=200, customer_count=1000):
    if sku_count < 1 or units_per_sku < 1 or min(safety_stock, warehouse_count, store_count, customer_count) < 0:
        raise ValueError("Dataset counts must be valid positive/nonnegative values")
    if units_per_sku <= safety_stock:
        raise ValueError("Units per SKU must exceed safety stock")
    rng = random.Random(seed)
    nodes = []
    for node_type, prefix, count in (("WAREHOUSE", "WH", warehouse_count), ("STORE", "ST", store_count)):
        for i in range(1, count + 1):
            nodes.append({"code": f"{prefix}-{i:03d}", "name": f"{node_type.title()} {i}",
                          "node_type": node_type,
                          "latitude": round(37.2 + rng.random() * 0.8, 6),
                          "longitude": round(-122.5 + rng.random() * 0.8, 6)})
    skus = tuple({"sku_code": f"SKU-{i:04d}", "name": f"Assessment item {i}",
                  "unit_price_minor": 999, "currency": "USD"} for i in range(1, sku_count + 1))
    stock = {}
    # Each SKU has an exact aggregate. The number of stocked rows is capped so
    # every row can retain the configured safety stock.
    for sku in skus:
        node_order = list(nodes)
        rng.shuffle(node_order)
        stocked_nodes = node_order[:min(len(nodes), units_per_sku // max(1, safety_stock))]
        if not stocked_nodes:
            raise ValueError("There are not enough units to preserve safety stock on any node")
        base, remainder = divmod(units_per_sku, len(stocked_nodes))
        for index, node in enumerate(stocked_nodes):
            stock[(node["code"], sku["sku_code"])] = base + (1 if index < remainder else 0)
    customers = tuple({"customer_id": f"assessment-customer-{i:05d}",
                       "latitude": round(37.2 + rng.random() * 0.8, 6),
                       "longitude": round(-122.5 + rng.random() * 0.8, 6)}
                      for i in range(1, customer_count + 1))
    return AssessmentDataset(seed, tuple(n for n in nodes if n["node_type"] == "WAREHOUSE"),
                             tuple(n for n in nodes if n["node_type"] == "STORE"), skus,
                             stock, customers)
