"""
Contact controller.

Endpoint:
  POST /api/contact
"""

import asyncio
from uuid import uuid4
from typing import Annotated, Optional

import anyio

import sentry_sdk
import structlog
from fastapi import APIRouter, Depends, HTTPException, Request, status

from app.use_cases.send_contact import SendContactUseCase
from app.controllers.dependencies import get_send_contact_use_case, get_job_queue
from app.core.contact_guard import ContactGuard, email_domain
from app.core.exceptions import DuplicateContactError
from app.core.idempotency import (
    Reservation,
    get_idempotency_key,
    store,
    verify_idempotency,
)
from app.core.queue import JobQueue
from app.core.spam_check import SCORE_POSSIBLE_SPAM, SCORE_LIKELY_SPAM
from app.schemas.contact import ContactRequest, ContactResponse

logger = structlog.get_logger(__name__)

_guard = ContactGuard()

router = APIRouter(tags=["Contact"])


_PROTECTED_TIMEOUT = 10.0
_INLINE_DELIVERY_TIMEOUT = 10.0


async def _protected(operation):
    """Bound the inner operation and join it before propagating cancellation."""

    async def run():
        with anyio.move_on_after(_PROTECTED_TIMEOUT):
            return await operation
        raise TimeoutError("Protected idempotency operation timed out")

    task = asyncio.create_task(run())
    cancelled = None
    # AnyIO shielding prevents repeated scope cancellation at every await.
    with anyio.CancelScope(shield=True):
        while not task.done():
            try:
                # asyncio shielding keeps direct request cancellation out of the task.
                await asyncio.shield(task)
            except asyncio.CancelledError as exc:
                cancelled = exc
            except Exception:
                break
        try:
            result = task.result()
        finally:
            if cancelled is not None:
                raise cancelled
    return result


async def _deliver_inline(
    send_contact_uc: SendContactUseCase,
    request_data: ContactRequest,
    is_suspicious: bool,
    spam_score: int,
) -> None:
    """Deliver contact inline with timeout when durable queue is unavailable."""
    try:
        with anyio.fail_after(_INLINE_DELIVERY_TIMEOUT):
            delivered = await send_contact_uc.execute(
                name=request_data.name,
                email=request_data.email,
                subject=request_data.subject or "",
                message=request_data.message,
                is_suspicious=is_suspicious,
                spam_score=spam_score,
            )
        if not delivered:
            raise RuntimeError("Inline contact delivery returned False")
    except Exception as exc:
        logger.error(
            "inline_delivery_fallback_failed",
            error=str(exc),
            error_type=type(exc).__name__,
        )
        sentry_sdk.capture_exception(exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Message delivery temporarily unavailable. Please try again.",
        ) from exc


@router.post(
    "/contact",
    response_model=ContactResponse,
    summary="Send contact message",
    description="Queues a contact message for Resend delivery, with background fallback. Rate limited to 10 messages/day per email.",
    responses={
        200: {"description": "Message queued successfully"},
        429: {"description": "Too many requests - rate limit exceeded"},
        400: {"description": "Duplicate content"},
    },
)
async def send_contact(
    request: Request,
    contact_request: ContactRequest,
    send_contact_uc: Annotated[
        SendContactUseCase,
        Depends(get_send_contact_use_case),
    ],
    job_queue: Annotated[Optional[JobQueue], Depends(get_job_queue)],
    idempotency_key: Annotated[Optional[str], Depends(get_idempotency_key)] = None,
) -> ContactResponse:
    cancelled = False
    cacheable_response: ContactResponse | None = None
    content_hash: str | None = None
    dedup_reserved = False
    reservation = Reservation(idempotency_key, uuid4().hex) if idempotency_key else None
    email_adapter = getattr(send_contact_uc, "email_adapter", None)
    downstream = (
        getattr(email_adapter, "__class__", type("Adapter", (), {}))
        .__name__.replace("EmailAdapter", "")
        .lower()
        or "email_adapter"
    )

    try:
        if reservation is not None:
            await _protected(verify_idempotency(idempotency_key, reservation))

        # ── 1. Honeypot check ───────────────────────────────────────────────
        if _guard.check_honeypot(contact_request):
            logger.info(
                "contact_blocked",
                classification="HONEYPOT",
                action="silent_drop",
                event_type="security_event",
            )
            cacheable_response = ContactResponse(
                success=True,
                message="Message sent successfully! I will get back to you soon.",
                queue_status="queued",
                delivery_mode="stream" if job_queue else "inline_fallback",
                downstream=downstream,
            )
            return cacheable_response

        # ── 2. Spam score ───────────────────────────────────────────────────
        spam_score = _guard.get_spam_score(
            contact_request.message,
            contact_request.email,
        )

        # ── 3. Content deduplication ────────────────────────────────────────
        content_hash = _guard.build_content_hash(
            contact_request.email, contact_request.message
        )
        dedup_reserved = await _guard.reserve_dedup(content_hash)

        if not dedup_reserved:
            logger.info(
                "duplicate_content_detected",
                event_type="security_event",
                content_hash_prefix=content_hash[:12] if content_hash else "unknown",
                email_domain=email_domain(contact_request.email),
                context="shared_dedup_store",
            )
            raise DuplicateContactError()

        # ── 4. Rate limiting ────────────────────────────────────────────────
        # Set identity on request state so the limiter uses email as the key
        request.state.identity = f"email:{contact_request.email.lower().strip()}"
        await _guard.apply_rate_limits(request)

        # ── 5. Classification logging ───────────────────────────────────────
        is_suspicious = spam_score >= SCORE_POSSIBLE_SPAM
        logger.info(
            "contact_classified",
            classification=(
                "LIKELY_SPAM"
                if spam_score >= SCORE_LIKELY_SPAM
                else "POSSIBLE_SPAM"
                if is_suspicious
                else "NORMAL"
            ),
            action="deliver_with_flag" if is_suspicious else "deliver",
            spam_score=spam_score,
            email_domain=email_domain(contact_request.email),
        )

        # ── 6. Delivery (Durable Queue vs Inline Fallback) ──────────────────
        delivery_mode = "inline_fallback"
        if job_queue:
            # Durable delivery via Redis Streams
            try:
                await job_queue.enqueue(
                    job_name="send_contact_email",
                    payload={
                        "name": contact_request.name,
                        "email": contact_request.email,
                        "subject": contact_request.subject,
                        "message": contact_request.message,
                        "is_suspicious": is_suspicious,
                        "spam_score": spam_score,
                    },
                )
                delivery_mode = "stream"
            except Exception as e:
                logger.warning("queue_unavailable_fallback_inline", error=str(e))

        if delivery_mode == "inline_fallback":
            await _deliver_inline(
                send_contact_uc,
                contact_request,
                is_suspicious,
                spam_score,
            )

        logger.info(
            "contact_queued",
            is_suspicious=is_suspicious,
            email_domain=email_domain(contact_request.email),
            delivery_mode=delivery_mode,
        )

        cacheable_response = ContactResponse(
            success=True,
            message="Message sent successfully! I will get back to you soon.",
            queue_status="queued",
            delivery_mode=delivery_mode,
            downstream=downstream,
        )
        return cacheable_response

    except asyncio.CancelledError:
        cancelled = True
        raise
    finally:

        async def cleanup():
            try:
                if dedup_reserved and content_hash and cacheable_response is None:
                    await _guard.release_dedup(content_hash)
            finally:
                if reservation is not None and reservation.attempted:
                    if cacheable_response is not None:
                        await store.set(
                            reservation, 200, cacheable_response.model_dump()
                        )
                    else:
                        await store.release(reservation)

        try:
            await _protected(cleanup())
        except Exception:
            if not cancelled:
                raise
            logger.warning("cancelled_contact_cleanup_failed")
