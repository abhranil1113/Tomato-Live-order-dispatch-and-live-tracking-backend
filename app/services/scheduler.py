import logging
import os
import socket
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import SessionLocal
from app.models import Notification, Order, ScheduledJob, ScheduledJobStatus
from app.services.notifications import create_notification

logger = logging.getLogger("tomato-live-scheduler")


def schedule_rider_reminders(
    db: Session,
    *,
    order_id: str,
    customer_id: str,
    rider_id: str,
    assigned_at: datetime,
    commit: bool = True,
) -> list[ScheduledJob]:
    """Schedule configurable elapsed-time reminder notifications after rider assignment.

    When commit=False, callers keep all reminder jobs in the same DB transaction
    as the rider assignment and notification outbox events.
    """
    created: list[ScheduledJob] = []
    for offset_minutes in settings.reminder_minute_offsets:
        idem_key = f"reminder:{order_id}:{assigned_at.isoformat()}:{offset_minutes}m"
        existing = db.scalar(select(ScheduledJob).where(ScheduledJob.idempotency_key == idem_key))
        if existing:
            continue
        job = ScheduledJob(
            job_type="order_reminder",
            payload={
                "order_id": order_id,
                "customer_id": customer_id,
                "rider_id": rider_id,
                "offset_minutes": offset_minutes,
            },
            scheduled_at=assigned_at + timedelta(minutes=offset_minutes),
            status=ScheduledJobStatus.PENDING.value,
            max_attempts=settings.notification_max_retries,
            idempotency_key=idem_key,
        )
        try:
            with db.begin_nested():
                db.add(job)
                db.flush()
            created.append(job)
        except IntegrityError:
            continue
    if commit:
        db.commit()
    return created


def cancel_order_reminders(db: Session, order_id: str) -> int:
    """Cancel all PENDING reminder jobs for an order (e.g., on delivery, cancel, or reassignment)."""
    now = datetime.now(timezone.utc)
    jobs = db.scalars(
        select(ScheduledJob).where(
            ScheduledJob.job_type == "order_reminder",
            ScheduledJob.status == ScheduledJobStatus.PENDING.value,
        )
    ).all()
    cancelled = 0
    for job in jobs:
        if job.payload.get("order_id") == order_id:
            job.status = ScheduledJobStatus.CANCELLED.value
            job.updated_at = now
            cancelled += 1
    if cancelled:
        db.commit()
    return cancelled


def _execute_job(db: Session, job: ScheduledJob) -> str:
    if job.job_type == "order_reminder":
        order_id = job.payload.get("order_id")
        expected_rider_id = job.payload.get("rider_id")
        customer_id = job.payload.get("customer_id")
        offset = job.payload.get("offset_minutes", 0)
        order = db.get(Order, order_id) if order_id else None
        if not order or order.status in {"DELIVERED", "CANCELLED"}:
            return "SKIPPED_TERMINAL"
        if order.assigned_rider_id != expected_rider_id:
            return "SKIPPED_REASSIGNED"
        create_notification(
            db,
            user_id=customer_id or order.customer_id,
            order_id=order.id,
            event_type="DELIVERY_IN_PROGRESS",
            title="Delivery Update",
            message=f"Your delivery has been in progress for approximately {offset} minutes. You can track your rider's location.",
            payload={"offset_minutes": offset, "status": order.status},
            idempotency_key=f"notif:{job.idempotency_key}",
        )
        return "COMPLETED"
    if job.job_type == "notification_cleanup":
        cutoff = datetime.now(timezone.utc) - timedelta(days=settings.notification_retention_days)
        old_rows = db.scalars(select(Notification).where(Notification.created_at < cutoff).limit(500)).all()
        for row in old_rows:
            db.delete(row)
        db.commit()
        return f"CLEANED_{len(old_rows)}"
    return "SKIPPED_UNKNOWN"


def _default_worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


def cleanup_old_notifications(retention_days: int | None = None, batch_size: int = 500) -> int:
    """Delete notifications older than the configured retention period in bounded batches."""
    days = retention_days if retention_days is not None else settings.notification_retention_days
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    with SessionLocal() as db:
        old_rows = db.scalars(
            select(Notification).where(Notification.created_at < cutoff).order_by(Notification.created_at).limit(batch_size)
        ).all()
        for row in old_rows:
            db.delete(row)
        if old_rows:
            db.commit()
            logger.info("Retention cleanup deleted %s notification(s) older than %s days", len(old_rows), days)
        return len(old_rows)


def recover_stale_processing_jobs(stale_after_seconds: int | None = None) -> int:
    """Requeue PROCESSING jobs whose lock is older than the configured lease timeout."""
    timeout = stale_after_seconds if stale_after_seconds is not None else settings.scheduled_job_stale_lock_seconds
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(seconds=timeout)
    recovered = 0
    with SessionLocal() as db:
        stale_jobs = db.scalars(
            select(ScheduledJob)
            .where(
                ScheduledJob.status == ScheduledJobStatus.PROCESSING.value,
                ScheduledJob.locked_at.is_not(None),
                ScheduledJob.locked_at < cutoff,
            )
            .with_for_update(skip_locked=True)
        ).all()
        for job in stale_jobs:
            job.updated_at = now
            if job.attempts >= job.max_attempts:
                job.status = ScheduledJobStatus.FAILED.value
                job.last_error = "Abandoned PROCESSING lock exceeded max_attempts"
                logger.warning("Scheduled job %s marked FAILED after abandoned lock", job.id)
            else:
                job.status = ScheduledJobStatus.PENDING.value
                job.locked_at = None
                job.locked_by = None
                logger.info("Recovered abandoned scheduled job %s back to PENDING", job.id)
            recovered += 1
        if recovered:
            db.commit()
    return recovered


def process_due_scheduled_jobs(batch_size: int | None = None, worker_id: str | None = None) -> int:
    """Atomically claim and execute due PENDING scheduled jobs with bounded retry backoff."""
    worker_id = worker_id or _default_worker_id()
    recover_stale_processing_jobs()
    now = datetime.now(timezone.utc)
    limit = batch_size or settings.scheduled_job_batch_size
    processed = 0
    with SessionLocal() as db:
        due_jobs = db.scalars(
            select(ScheduledJob)
            .where(
                ScheduledJob.status == ScheduledJobStatus.PENDING.value,
                ScheduledJob.scheduled_at <= now,
            )
            .order_by(ScheduledJob.scheduled_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        ).all()
        for job in due_jobs:
            job.status = ScheduledJobStatus.PROCESSING.value
            job.locked_at = now
            job.locked_by = worker_id
            job.attempts += 1
            job.updated_at = now
        db.commit()
        job_ids = [j.id for j in due_jobs]

    for job_id in job_ids:
        with SessionLocal() as db:
            job = db.get(ScheduledJob, job_id)
            if not job:
                continue
            try:
                outcome = _execute_job(db, job)
                done_at = datetime.now(timezone.utc)
                job.status = (
                    ScheduledJobStatus.CANCELLED.value
                    if outcome.startswith("SKIPPED")
                    else ScheduledJobStatus.COMPLETED.value
                )
                job.completed_at = done_at
                job.updated_at = done_at
                job.last_error = None
                db.commit()
                processed += 1
            except Exception as exc:
                db.rollback()
                fail_at = datetime.now(timezone.utc)
                job = db.get(ScheduledJob, job_id)
                if job:
                    job.last_error = str(exc)[:1000]
                    job.updated_at = fail_at
                    if job.attempts >= job.max_attempts:
                        job.status = ScheduledJobStatus.FAILED.value
                    else:
                        backoff = settings.notification_retry_backoff_seconds * (2 ** (job.attempts - 1))
                        job.status = ScheduledJobStatus.PENDING.value
                        job.scheduled_at = fail_at + timedelta(seconds=backoff)
                    db.commit()
                logger.exception("Scheduled job %s failed", job_id)
    return processed
