"""Create repeatable assessment nodes, SKUs, and initial stock."""
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.inventory.models import FulfilmentNode, Inventory, SKU


class Command(BaseCommand):
    help = "Seed a repeatable set of fulfilment nodes, SKUs, and inventory rows."

    def add_arguments(self, parser):
        parser.add_argument("--warehouses", type=int, default=5)
        parser.add_argument("--stores", type=int, default=200)
        parser.add_argument("--skus", type=int, default=50)
        parser.add_argument("--stock", type=int, default=100, help="Initial stock for newly created rows.")
        parser.add_argument("--safety-stock", type=int, default=5)

    def handle(self, *args, **options):
        warehouses = options["warehouses"]
        stores = options["stores"]
        sku_count = options["skus"]
        stock = options["stock"]
        safety = options["safety_stock"]
        if min(warehouses, stores, sku_count, stock) < 0 or sku_count == 0:
            raise CommandError("Counts and stock must be nonnegative, and at least one SKU is required.")
        if safety < 0 or safety > stock:
            raise CommandError("Safety stock must be nonnegative and no greater than --stock.")

        with transaction.atomic():
            nodes = []
            for index in range(1, warehouses + 1):
                node, _ = FulfilmentNode.objects.get_or_create(
                    code=f"WH-{index:03d}",
                    defaults={"name": f"Warehouse {index}", "node_type": FulfilmentNode.NodeType.WAREHOUSE},
                )
                nodes.append(node)
            for index in range(1, stores + 1):
                node, _ = FulfilmentNode.objects.get_or_create(
                    code=f"ST-{index:03d}",
                    defaults={"name": f"Store backroom {index}", "node_type": FulfilmentNode.NodeType.STORE},
                )
                nodes.append(node)

            skus = []
            for index in range(1, sku_count + 1):
                sku, _ = SKU.objects.get_or_create(
                    sku_code=f"SKU-{index:04d}",
                    defaults={
                        "name": f"Assessment item {index}",
                        "description": "Synthetic item created by seed_inventory.",
                        "unit_price_minor": 999,
                        "currency": "USD",
                    },
                )
                skus.append(sku)

            Inventory.objects.bulk_create(
                [
                    Inventory(
                        fulfilment_node=node,
                        sku=sku,
                        initial_qty=stock,
                        available_qty=stock,
                        safety_stock_qty=safety,
                    )
                    for node in nodes
                    for sku in skus
                ],
                ignore_conflicts=True,
                batch_size=1000,
            )
            rows = Inventory.objects.filter(fulfilment_node__in=nodes, sku__in=skus)
            if rows.filter(available_qty__lt=safety).exists():
                raise CommandError(
                    "Existing inventory has less available stock than the requested safety stock; "
                    "no safety-stock values were changed."
                )
            rows.update(safety_stock_qty=safety)

        self.stdout.write(
            self.style.SUCCESS(
                f"Seeded {len(nodes)} nodes, {len(skus)} SKUs, and "
                f"{len(nodes) * len(skus)} inventory combinations. Existing quantities were preserved."
            )
        )
