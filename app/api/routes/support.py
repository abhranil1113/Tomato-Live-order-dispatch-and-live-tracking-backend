from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, require_roles
from app.core.database import get_db
from app.models import Order, User
from app.schemas import SupportAskIn
from app.services.rate_limit import enforce_rate_limit
from app.services.support_tools import answer_support_question, tool_classify_delay

router = APIRouter(tags=["AI Support"])


@router.post("/support/ask")
def ask_support(payload: SupportAskIn, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    enforce_rate_limit("support", user.id, limit=20, window_seconds=60)
    order = db.get(Order, payload.order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if user.role != "admin" and order.customer_id != user.id:
        raise HTTPException(status_code=403, detail="You can only ask about your own order")
    return answer_support_question(db, order, payload.question)


@router.post("/admin/ops/delays/classify")
def classify_open_order_delays(
    limit: int = 100,
    user: User = Depends(require_roles("admin")),
    db: Session = Depends(get_db),
):
    if limit < 1 or limit > 500:
        raise HTTPException(status_code=422, detail="limit must be between 1 and 500")
    orders = db.scalars(
        select(Order).where(Order.status.notin_(["DELIVERED", "CANCELLED"])).order_by(Order.created_at).limit(limit)
    ).all()
    results = []
    counts: dict[str, int] = {}
    for order in orders:
        classification = tool_classify_delay(db, order)
        counts[classification["reason"]] = counts.get(classification["reason"], 0) + 1
        results.append({"order_id": order.id, "status": order.status, **classification})
    return {"classified": len(results), "reason_counts": counts, "results": results}
