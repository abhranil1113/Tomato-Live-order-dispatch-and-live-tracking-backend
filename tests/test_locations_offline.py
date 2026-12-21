import time
from unittest.mock import MagicMock

from app.core.config import settings
from app.services.locations import get_rider_location
from app.worker import cleanup_offline_riders


def test_cleanup_offline_riders_removes_only_stale_ids(monkeypatch):
    mock_redis = MagicMock()
    mock_pipe = MagicMock()
    mock_redis.zrangebyscore.return_value = ["rider-stale-1", "rider-stale-2"]
    mock_redis.pipeline.return_value = mock_pipe
    monkeypatch.setattr("app.worker.get_redis", lambda: mock_redis)

    removed = cleanup_offline_riders()

    assert removed == 2
    mock_pipe.zrem.assert_any_call(f"{settings.redis_key_prefix}:riders:last_seen", "rider-stale-1", "rider-stale-2")
    mock_pipe.zrem.assert_any_call(f"{settings.redis_key_prefix}:riders:geo", "rider-stale-1", "rider-stale-2")
    mock_pipe.delete.assert_any_call(f"{settings.redis_key_prefix}:rider:location:rider-stale-1")
    mock_pipe.delete.assert_any_call(f"{settings.redis_key_prefix}:rider:location:rider-stale-2")
    mock_pipe.execute.assert_called_once()


def test_cleanup_offline_riders_noop_when_all_fresh(monkeypatch):
    mock_redis = MagicMock()
    mock_redis.zrangebyscore.return_value = []
    monkeypatch.setattr("app.worker.get_redis", lambda: mock_redis)

    assert cleanup_offline_riders() == 0
    mock_redis.pipeline.assert_not_called()


def test_get_rider_location_returns_none_after_60_seconds(monkeypatch):
    stale_ts = time.time() - (settings.rider_offline_seconds + 5)
    mock_redis = MagicMock()
    mock_redis.hgetall.return_value = {
        "lat": "22.5726",
        "lng": "88.3639",
        "heading": "90",
        "speed_kmh": "20",
        "updated_at": str(stale_ts),
    }
    monkeypatch.setattr("app.services.locations.get_redis", lambda: mock_redis)

    assert get_rider_location("rider-stale") is None


def test_get_rider_location_returns_data_when_fresh(monkeypatch):
    fresh_ts = time.time() - 5
    mock_redis = MagicMock()
    mock_redis.hgetall.return_value = {
        "lat": "22.5726",
        "lng": "88.3639",
        "heading": "90",
        "speed_kmh": "20",
        "updated_at": str(fresh_ts),
    }
    monkeypatch.setattr("app.services.locations.get_redis", lambda: mock_redis)

    loc = get_rider_location("rider-fresh")
    assert loc is not None
    assert loc["lat"] == 22.5726
    assert loc["lng"] == 88.3639
    assert loc["heading"] == 90.0
    assert loc["speed_kmh"] == 20.0
