"""Environment-driven verification harness configuration."""
from dataclasses import dataclass
import os


@dataclass(frozen=True)
class HarnessConfig:
    api_urls: tuple[str, ...]
    total_checkout_attempts: int
    concurrency: int
    sku_count: int
    units_per_sku: int
    customer_count: int
    reservation_poll_seconds: float
    seed: int
    failure_injection_seconds: float
    request_timeout_seconds: float
    report_dir: str

    @classmethod
    def from_env(cls):
        urls = tuple(u.strip().rstrip("/") for u in os.getenv(
            "HARNESS_API_URLS", "http://localhost:8001,http://localhost:8002"
        ).split(",") if u.strip())
        if not urls:
            raise ValueError("HARNESS_API_URLS must contain at least one URL")
        return cls(
            api_urls=urls,
            total_checkout_attempts=int(os.getenv("HARNESS_TOTAL_CHECKOUT_ATTEMPTS", "5000")),
            concurrency=int(os.getenv("HARNESS_CONCURRENCY", "100")),
            sku_count=int(os.getenv("HARNESS_SKU_COUNT", "50")),
            units_per_sku=int(os.getenv("HARNESS_UNITS_PER_SKU", "1200")),
            customer_count=int(os.getenv("HARNESS_CUSTOMER_COUNT", "1000")),
            reservation_poll_seconds=float(os.getenv("HARNESS_RESERVATION_POLL_SECONDS", "0.5")),
            seed=int(os.getenv("HARNESS_SEED", "20261208")),
            failure_injection_seconds=float(os.getenv("HARNESS_FAILURE_INJECTION_SECONDS", "15")),
            request_timeout_seconds=float(os.getenv("HARNESS_REQUEST_TIMEOUT_SECONDS", "10")),
            report_dir=os.getenv("HARNESS_REPORT_DIR", "harness/reports"),
        )


def validate_config(config):
    if min(config.total_checkout_attempts, config.concurrency, config.sku_count,
           config.units_per_sku, config.customer_count) < 1:
        raise ValueError("Request, concurrency, SKU, inventory, and customer counts must be positive")
    if config.reservation_poll_seconds <= 0 or config.request_timeout_seconds <= 0:
        raise ValueError("Polling and timeout values must be positive")
