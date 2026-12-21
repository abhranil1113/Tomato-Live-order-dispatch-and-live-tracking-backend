import json
import time
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, require_roles
from app.core.config import settings
from app.core.database import get_db
from app.core.redis_client import get_redis, key as redis_key
from app.models import Notification, ScheduledJob, ScheduledJobStatus, User
from app.services.notifications import serialize_notification

router = APIRouter(tags=["Notifications"])
admin_ops_router = APIRouter(prefix="/admin", tags=["Scheduled Jobs"])


@router.get("/notifications", summary="List authenticated user's notifications")
def list_notifications(
    unread_only: bool = Query(default=False, description="Return only unread notifications"),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    stmt = select(Notification).where(Notification.user_id == user.id)
    if unread_only:
        stmt = stmt.where(Notification.is_read.is_(False))
    rows = db.scalars(stmt.order_by(Notification.created_at.desc()).offset(offset).limit(limit)).all()
    return {"notifications": [serialize_notification(n) for n in rows], "limit": limit, "offset": offset}


@router.get("/notifications/unread-count", summary="Get authenticated user's unread notification count")
def unread_count(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    count = db.scalar(
        select(func.count(Notification.id)).where(Notification.user_id == user.id, Notification.is_read.is_(False))
    ) or 0
    return {"unread_count": count}


@router.get("/notifications/stream", summary="Real-time SSE stream for user notifications")
def stream_notifications(
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    user: User = Depends(get_current_user),
):
    """Stream user-scoped notification events with durable PostgreSQL Last-Event-ID replay."""
    from app.core.database import SessionLocal

    user_id = user.id
    channel = redis_key(f"notifications:user:{user_id}")

    def _replay_since(cursor_id: str | None) -> list[Notification]:
        if not cursor_id:
            return []
        collected: list[Notification] = []
        current_id = cursor_id
        with SessionLocal() as db:
            cursor = db.get(Notification, current_id)
            if not cursor or cursor.user_id != user_id:
                return []
            cursor_ts = cursor.created_at
            while True:
                batch = db.scalars(
                    select(Notification)
                    .where(
                        Notification.user_id == user_id,
                        (Notification.created_at > cursor_ts)
                        | ((Notification.created_at == cursor_ts) & (Notification.id > current_id)),
                    )
                    .order_by(Notification.created_at.asc(), Notification.id.asc())
                    .limit(50)
                ).all()
                if not batch:
                    break
                collected.extend(batch)
                last = batch[-1]
                cursor_ts, current_id = last.created_at, last.id
                if len(batch) < 50:
                    break
        return collected

    def event_stream():
        seen_ids: set[str] = set()
        pubsub = None
        try:
            pubsub = get_redis().pubsub(ignore_subscribe_messages=True)
            pubsub.subscribe(channel)
        except Exception:
            pubsub = None
        try:
            yield ": connected\n\n"
            for missed in _replay_since(last_event_id):
                if missed.id in seen_ids:
                    continue
                seen_ids.add(missed.id)
                payload = json.dumps({"type": "notification.created", "data": serialize_notification(missed)}, default=str)
                yield f"id: {missed.id}\nevent: notification.created\ndata: {payload}\n\n"
            for _ in range(25):
                if pubsub is not None:
                    try:
                        msg = pubsub.get_message(timeout=float(min(settings.sse_heartbeat_seconds, 5)))
                        if msg and msg.get("data"):
                            raw = msg["data"] if isinstance(msg["data"], str) else json.dumps(msg["data"])
                            try:
                                event_id = json.loads(raw).get("data", {}).get("id", "")
                            except Exception:
                                event_id = ""
                            if event_id and event_id in seen_ids:
                                continue
                            if event_id:
                                seen_ids.add(event_id)
                            yield f"id: {event_id}\nevent: notification.created\ndata: {raw}\n\n"
                            continue
                    except Exception:
                        time.sleep(2)
                else:
                    time.sleep(2)
                yield ": keep-alive\n\n"
        finally:
            if pubsub is not None:
                try:
                    pubsub.unsubscribe(channel)
                    pubsub.close()
                except Exception:
                    pass

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )


@router.patch("/notifications/read-all", summary="Mark all notifications as read")
def mark_all_read(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    now = datetime.now(timezone.utc)
    rows = db.scalars(
        select(Notification).where(Notification.user_id == user.id, Notification.is_read.is_(False))
    ).all()
    for n in rows:
        n.is_read = True
        n.read_at = now
    db.commit()
    return {"marked_read": len(rows)}


@router.get("/notifications/{notification_id}", summary="Get a single notification")
def get_notification(notification_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    n = db.get(Notification, notification_id)
    if not n or (n.user_id != user.id and user.role != "admin"):
        raise HTTPException(status_code=404, detail="Notification not found")
    return serialize_notification(n)


@router.patch("/notifications/{notification_id}/read", summary="Mark a notification as read")
def mark_read(notification_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    n = db.get(Notification, notification_id)
    if not n or n.user_id != user.id:
        raise HTTPException(status_code=404, detail="Notification not found")
    if not n.is_read:
        n.is_read = True
        n.read_at = datetime.now(timezone.utc)
        db.commit()
        db.refresh(n)
    return serialize_notification(n)


@router.delete("/notifications/{notification_id}", summary="Delete a notification")
def delete_notification(notification_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    n = db.get(Notification, notification_id)
    if not n or n.user_id != user.id:
        raise HTTPException(status_code=404, detail="Notification not found")
    db.delete(n)
    db.commit()
    return {"deleted": True, "id": notification_id}


# --------------------------------------------------------------------------- #
# Admin operational endpoints
# --------------------------------------------------------------------------- #
@admin_ops_router.get("/notifications/stats", summary="Notification delivery statistics (Admin)")
def notification_stats(_admin: User = Depends(require_roles("admin")), db: Session = Depends(get_db)):
    total = db.scalar(select(func.count(Notification.id))) or 0
    unread = db.scalar(select(func.count(Notification.id)).where(Notification.is_read.is_(False))) or 0
    return {"total": total, "unread": unread, "read": total - unread}


@admin_ops_router.get("/jobs/stats", summary="Scheduled job counts by status (Admin)")
def job_stats(_admin: User = Depends(require_roles("admin")), db: Session = Depends(get_db)):
    rows = db.execute(select(ScheduledJob.status, func.count(ScheduledJob.id)).group_by(ScheduledJob.status)).all()
    counts = {status: count for status, count in rows}
    return {
        "PENDING": counts.get("PENDING", 0),
        "PROCESSING": counts.get("PROCESSING", 0),
        "COMPLETED": counts.get("COMPLETED", 0),
        "FAILED": counts.get("FAILED", 0),
        "CANCELLED": counts.get("CANCELLED", 0),
    }


@admin_ops_router.get("/jobs", summary="List scheduled jobs (Admin)")
def list_jobs(
    status: str | None = Query(default=None),
    job_type: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    _admin: User = Depends(require_roles("admin")),
    db: Session = Depends(get_db),
):
    stmt = select(ScheduledJob)
    if status:
        stmt = stmt.where(ScheduledJob.status == status)
    if job_type:
        stmt = stmt.where(ScheduledJob.job_type == job_type)
    jobs = db.scalars(stmt.order_by(ScheduledJob.scheduled_at.desc()).offset(offset).limit(limit)).all()
    return {
        "jobs": [
            {
                "id": j.id,
                "job_type": j.job_type,
                "status": j.status,
                "attempts": j.attempts,
                "max_attempts": j.max_attempts,
                "scheduled_at": j.scheduled_at.isoformat() if j.scheduled_at else None,
                "completed_at": j.completed_at.isoformat() if j.completed_at else None,
                "last_error": j.last_error,
            }
            for j in jobs
        ],
        "limit": limit,
        "offset": offset,
    }


@admin_ops_router.get("/jobs/{job_id}", summary="Inspect a scheduled job (Admin)")
def get_job(job_id: str, _admin: User = Depends(require_roles("admin")), db: Session = Depends(get_db)):
    j = db.get(ScheduledJob, job_id)
    if not j:
        raise HTTPException(status_code=404, detail="Scheduled job not found")
    return {
        "id": j.id,
        "job_type": j.job_type,
        "status": j.status,
        "attempts": j.attempts,
        "max_attempts": j.max_attempts,
        "scheduled_at": j.scheduled_at.isoformat() if j.scheduled_at else None,
        "locked_at": j.locked_at.isoformat() if j.locked_at else None,
        "locked_by": j.locked_by,
        "completed_at": j.completed_at.isoformat() if j.completed_at else None,
        "last_error": j.last_error,
    }


@admin_ops_router.post("/jobs/{job_id}/retry", summary="Retry a failed scheduled job (Admin)")
def retry_job(job_id: str, _admin: User = Depends(require_roles("admin")), db: Session = Depends(get_db)):
    j = db.get(ScheduledJob, job_id)
    if not j:
        raise HTTPException(status_code=404, detail="Scheduled job not found")
    if j.status != ScheduledJobStatus.FAILED.value:
        raise HTTPException(status_code=409, detail="Only FAILED jobs can be retried")
    j.status = ScheduledJobStatus.PENDING.value
    j.scheduled_at = datetime.now(timezone.utc)
    j.last_error = None
    j.updated_at = datetime.now(timezone.utc)
    db.commit()
    return {"id": j.id, "status": j.status}
