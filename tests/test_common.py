from app.services.common import haversine_km, stable_hash


def test_haversine_distance_is_reasonable_for_kolkata_city_trip():
    distance = haversine_km(22.5726, 88.3639, 22.5826, 88.3739)
    assert 1.4 < distance < 1.7


def test_stable_hash_ignores_dictionary_key_order():
    assert stable_hash({"a": 1, "b": 2}) == stable_hash({"b": 2, "a": 1})
