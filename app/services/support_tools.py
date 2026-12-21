import json
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import DispatchOffer, Order, Rider
from app.services.common import as_utc
from app.services.locations import get_rider_location
from app.services.tracking import build_order_snapshot


def tool_get_order_snapshot(db: Session, order: Order) -> dict:
    """Read the canonical order and latest location; never infer a new status."""
    snapshot = build_order_snapshot(db, order)
    return {
        "order_id": order.id,
        "status": order.status,
        "payment_status": order.payment_status,
        "rider_id": order.assigned_rider_id,
        "rider_location": snapshot["rider_location"],
        "eta": snapshot["eta"],
        "eta_minutes": snapshot["eta_minutes"],
        "expected_delivery_at": order.expected_delivery_at.isoformat(),
        "restaurant_id": order.restaurant_id,
    }


def tool_classify_delay(db: Session, order: Order) -> dict:
    now = datetime.now(timezone.utc)
    expected = as_utc(order.expected_delivery_at)
    late_minutes = max(0, int((now - expected).total_seconds() // 60)) if expected and now > expected else 0
    reason = "NO_VERIFIED_DELAY"
    evidence: list[str] = []

    if order.payment_status != "SUCCEEDED":
        reason = "PAYMENT_PENDING"
        evidence.append("The payment has not been marked successful in the database.")
    elif order.status == "PLACED":
        reason = "AWAITING_RESTAURANT_ACCEPTANCE"
        evidence.append("The order is still PLACED; no restaurant acceptance timestamp exists.")
    elif order.status == "ACCEPTED" and order.accepted_at:
        accepted_at = as_utc(order.accepted_at)
        if accepted_at and now - accepted_at > timedelta(minutes=20):
            reason = "RESTAURANT_PREPARATION_DELAY"
            evidence.append("The order has been ACCEPTED for more than 20 minutes and is not READY.")
    elif order.status == "READY" and not order.assigned_rider_id:
        ready_at = as_utc(order.ready_at)
        if ready_at and now - ready_at > timedelta(minutes=5):
            reason = "RIDER_ASSIGNMENT_DELAY"
            evidence.append("The order has been READY for more than 5 minutes without an assigned rider.")
    elif order.assigned_rider_id:
        location = get_rider_location(order.assigned_rider_id)
        if not location:
            reason = "RIDER_LOCATION_STALE_OR_OFFLINE"
            evidence.append(f"No rider location ping is available within the {settings.rider_offline_seconds}-second online window.")
        elif late_minutes > 0:
            reason = "RIDER_EN_ROUTE_DELAY"
            evidence.append("The order is beyond its expected delivery timestamp and the rider is still assigned.")

    return {"reason": reason, "late_minutes": late_minutes, "evidence": evidence}



def _answer_with_openai(db: Session, order: Order, question: str, initial_snapshot: dict, initial_delay: dict | None, tool_calls: list[dict]) -> str | None:
    """Optional Responses API agent. All callable tools are scoped to this order."""
    if not settings.openai_api_key:
        return None
    try:
        from openai import OpenAI

        client = OpenAI(api_key=settings.openai_api_key, timeout=12.0, max_retries=0)
        tools = [
            {
                "type": "function",
                "name": "get_order_snapshot",
                "description": "Read the current canonical status, payment state, rider location, and ETA for this authenticated order.",
                "parameters": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
                "strict": True,
            },
            {
                "type": "function",
                "name": "classify_delay",
                "description": "Classify a possible delay using timestamps and rider presence from the canonical order database.",
                "parameters": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
                "strict": True,
            },
        ]
        system = (
            "You are Tomato Live customer support. Answer only using the results of the provided tools. "
            "Never guess or invent an order status, rider location, ETA, payment state, or delay reason. "
            "When the tools cannot verify a reason, say that the reason is not currently verifiable. "
            "Do not expose internal IDs other than the customer's order reference. Keep the answer concise."
        )
        response = client.responses.create(
            model=settings.openai_model,
            input=[
                {"role": "system", "content": system},
                {"role": "user", "content": f"Order reference: {order.id}. Customer question: {question}"},
            ],
            tools=tools,
            tool_choice="required",
            max_output_tokens=250,
        )
        # Bounded tool loop: at most two model/tool rounds for this support request.
        for _ in range(2):
            function_calls = [item for item in response.output if getattr(item, "type", None) == "function_call"]
            if not function_calls:
                break
            outputs = []
            for call in function_calls[:2]:
                if call.name == "get_order_snapshot":
                    result = tool_get_order_snapshot(db, order)
                elif call.name == "classify_delay":
                    result = tool_classify_delay(db, order)
                else:
                    result = {"error": "Unsupported tool"}
                tool_calls.append({"tool": call.name, "arguments": {}, "output": result, "source": "OpenAI function call"})
                outputs.append({"type": "function_call_output", "call_id": call.call_id, "output": json.dumps(result, default=str)})
            response = client.responses.create(
                model=settings.openai_model,
                previous_response_id=response.id,
                input=outputs,
                tools=tools,
                tool_choice="auto",
                max_output_tokens=250,
            )
        answer = getattr(response, "output_text", None)
        return answer.strip() if answer and answer.strip() else None
    except Exception:
        # A model/network failure must not block a support response. The
        # deterministic tool-based answer below remains available.
        return None


def answer_support_question(db: Session, order: Order, question: str) -> dict:
    question_lower = question.lower()
    snapshot = tool_get_order_snapshot(db, order)
    tool_calls = [{
        "tool": "get_order_snapshot",
        "arguments": {"order_id": order.id},
        "output": snapshot,
        "source": "internal database tool",
    }]

    wants_why = any(word in question_lower for word in ("why", "late", "delay", "delayed"))
    delay = None
    if wants_why:
        delay = tool_classify_delay(db, order)
        tool_calls.append({
            "tool": "classify_delay",
            "arguments": {"order_id": order.id},
            "output": delay,
            "source": "internal database tool",
        })
        if delay["reason"] == "NO_VERIFIED_DELAY":
            answer = "I cannot verify a specific delay reason from the current order data. The latest recorded status is " + order.status + "."
        else:
            answer = f"The current recorded delay category is {delay['reason'].replace('_', ' ').lower()}. "
            answer += " ".join(delay["evidence"])
            if delay["late_minutes"]:
                answer += f" The order is approximately {delay['late_minutes']} minutes past its expected delivery time."
    else:
        answer = f"Your order is currently {order.status}. Payment status: {order.payment_status}."
        if snapshot["rider_location"]:
            loc = snapshot["rider_location"]
            answer += f" The rider's latest location is latitude {loc['lat']:.5f}, longitude {loc['lng']:.5f}."
        elif order.assigned_rider_id:
            answer += " A rider is assigned, but a recent location ping is not available."
        else:
            answer += " A rider has not been assigned yet."
        if snapshot["eta_minutes"] is not None:
            answer += f" The current estimated arrival is about {snapshot['eta_minutes']} minutes."
        else:
            answer += f" The current expected delivery time is {order.expected_delivery_at.isoformat()}."

    llm_answer = _answer_with_openai(db, order, question, snapshot, delay, tool_calls)
    if llm_answer:
        answer = llm_answer
    return {"answer": answer, "order": snapshot, "delay": delay, "tool_calls": tool_calls}
