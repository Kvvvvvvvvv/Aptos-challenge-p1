"""Seed the deterministic 5 warehouse / 200 store assessment fixture."""
import os
import sys
from pathlib import Path

from django.conf import settings
from django.core.management import BaseCommand, CommandError, call_command
from django.db import transaction

HARNESS_DIR = Path(settings.BASE_DIR).parent / "harness"
if not HARNESS_DIR.exists():
    HARNESS_DIR = Path("/harness")
sys.path.insert(0, str(HARNESS_DIR))
from generators.assessment_dataset import generate_dataset

from apps.inventory.models import FulfilmentNode, Inventory, SKU


class Command(BaseCommand):
    help = "Seed a repeatable assessment inventory (1,200 aggregate units per SKU by default)."

    def add_arguments(self, parser):
        parser.add_argument("--seed", type=int, default=20261208)
        parser.add_argument("--skus", type=int, default=50)
        parser.add_argument("--units-per-sku", type=int, default=1200)
        parser.add_argument("--safety-stock", type=int, default=2)
        parser.add_argument("--customers", type=int, default=1000)
        parser.add_argument("--reset", action="store_true", help="Flush the selected local assessment database first.")

    def handle(self, *args, **options):
        # Validate and generate all deterministic input before an optional
        # database flush, so invalid dataset arguments can never erase data.
        dataset = generate_dataset(
            seed=options["seed"], sku_count=options["skus"],
            units_per_sku=options["units_per_sku"], safety_stock=options["safety_stock"],
            customer_count=options["customers"],
        )
        if options["reset"]:
            database = settings.DATABASES["default"]
            host = database.get("HOST") or "localhost"
            safe_host = host in {"postgres", "localhost", "127.0.0.1", "::1"}
            if (os.getenv("HARNESS_ALLOW_RESET") != "1" or not settings.DEBUG or not safe_host):
                raise CommandError(
                    "Reset refused. It requires DEBUG settings, a local database host, and HARNESS_ALLOW_RESET=1."
                )
            if input(f"Type RESET {database.get('NAME')} to flush this database: ").strip() != f"RESET {database.get('NAME')}":
                raise CommandError("Reset confirmation did not match the configured database name.")
            call_command("flush", interactive=False, verbosity=0)

        with transaction.atomic():
            node_map = {}
            for record in (*dataset.warehouses, *dataset.stores):
                node, _ = FulfilmentNode.objects.update_or_create(
                    code=record["code"], defaults={
                        "name": record["name"], "node_type": record["node_type"],
                        "latitude": record["latitude"], "longitude": record["longitude"],
                        "is_active": True,
                    },
                )
                node_map[record["code"]] = node
            sku_map = {}
            for record in dataset.skus:
                sku, _ = SKU.objects.update_or_create(
                    sku_code=record["sku_code"], defaults={**record, "is_active": True},
                )
                sku_map[record["sku_code"]] = sku
            inventory_rows = [
                Inventory(fulfilment_node=node_map[node_code], sku=sku_map[sku_code],
                          initial_qty=qty, available_qty=qty, safety_stock_qty=options["safety_stock"])
                for (node_code, sku_code), qty in dataset.stock_by_node_sku.items()
            ]
            Inventory.objects.bulk_create(inventory_rows, ignore_conflicts=True, batch_size=1000)
            # Refuse to silently report a deterministic reset when old stock exists.
            for (node_code, sku_code), qty in dataset.stock_by_node_sku.items():
                row = Inventory.objects.get(fulfilment_node=node_map[node_code], sku=sku_map[sku_code])
                if not options["reset"] and row.initial_qty != qty:
                    raise CommandError(
                        "Existing inventory differs from the requested dataset. Run only on an empty test DB or use guarded --reset."
                    )
        self.stdout.write(self.style.SUCCESS(
            f"Seeded seed={options['seed']}: 5 warehouses, 200 stores, {len(dataset.skus)} SKUs, "
            f"{options['units_per_sku']} aggregate units/SKU, {len(dataset.customers)} deterministic customer locations."
        ))
