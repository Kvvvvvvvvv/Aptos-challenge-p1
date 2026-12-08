"""Persistent idempotency claims shared by reservation write endpoints."""
import hashlib
import json
from datetime import timedelta

from django.core.serializers.json import DjangoJSONEncoder
from django.db import IntegrityError, transaction
from django.db.models.functions import Now
from django.utils import timezone

from apps.idempotency.models import IdempotencyRecord


class IdempotencyKeyConflict(Exception):
    """A scoped idempotency key was already used for a different request."""


def canonical_request_hash(payload) -> str:
    body = json.dumps(
        payload,
        cls=DjangoJSONEncoder,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def client_scope(request) -> str:
    if getattr(request.user, "is_authenticated", False):
        return str(request.user.pk)
    return request.headers.get("X-Client-ID", "anonymous")[:160]


@transaction.atomic
def claim_idempotency(
    *,
    request,
    key: str,
    canonical_payload,
) -> tuple[IdempotencyRecord, bool]:
    """Return `(record, is_new)` while serializing concurrent scoped inserts.

    Callers should include their domain writes and response persistence in the
    same outer transaction. The unique index is the cross-replica arbiter.
    """
    scope = {
        "client_id": client_scope(request),
        "method": request.method.upper(),
        "request_path": request.path[:240],
        "idempotency_key": key,
    }
    request_hash = canonical_request_hash(canonical_payload)
    try:
        # The inner savepoint leaves the outer transaction usable after a race
        # loses the unique-index insert.
        with transaction.atomic():
            record = IdempotencyRecord.objects.create(
                **scope,
                request_hash=request_hash,
                expires_at=timezone.now() + timedelta(days=1),
                lease_until=Now() + timedelta(seconds=30),
            )
        return record, True
    except IntegrityError:
        record = IdempotencyRecord.objects.select_for_update().get(**scope)
        if record.request_hash != request_hash:
            raise IdempotencyKeyConflict
        return record, False


def store_response(
    record: IdempotencyRecord,
    *,
    response_status: int,
    response_body: dict,
    state: str = IdempotencyRecord.State.COMPLETED,
) -> None:
    record.response_status = response_status
    record.response_body = response_body
    record.state = state
    update_fields = ["operation_ref", "response_status", "response_body", "state", "updated_at"]
    if state != IdempotencyRecord.State.PROCESSING:
        record.lease_until = None
        update_fields.append("lease_until")
    record.save(update_fields=update_fields)
