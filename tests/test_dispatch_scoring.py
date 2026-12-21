from app.services.dispatch import _score_candidate


def test_nearer_free_rider_beats_farther_free_rider():
    assert _score_candidate(1.0, 0, False) < _score_candidate(3.0, 0, False)


def test_free_rider_beats_occupied_non_batch_rider_at_similar_distance():
    assert _score_candidate(1.5, 0, False) < _score_candidate(1.2, 1, False)


def test_batch_compatible_rider_gets_preference_bonus():
    assert _score_candidate(1.0, 1, True) < _score_candidate(1.0, 1, False)
