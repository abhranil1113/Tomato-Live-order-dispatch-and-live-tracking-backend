from app.services.order_state import can_transition


def test_only_legal_forward_transitions_are_allowed():
    assert can_transition("PLACED", "ACCEPTED")
    assert can_transition("ACCEPTED", "READY")
    assert can_transition("READY", "PICKED_UP")
    assert can_transition("PICKED_UP", "DELIVERED")
    assert can_transition("PLACED", "CANCELLED")
    assert can_transition("ACCEPTED", "CANCELLED")


def test_illegal_or_terminal_transitions_are_rejected():
    assert not can_transition("PLACED", "READY")
    assert not can_transition("READY", "DELIVERED")
    assert not can_transition("DELIVERED", "CANCELLED")
    assert not can_transition("CANCELLED", "ACCEPTED")
