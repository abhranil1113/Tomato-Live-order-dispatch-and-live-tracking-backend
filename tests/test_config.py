import pytest
from pydantic import ValidationError

from app.core.config import Settings


def test_db_pool_defaults():
    s = Settings(_env_file=None)
    assert s.db_pool_size == 5
    assert s.db_max_overflow == 2
    assert s.db_pool_timeout == 30
    assert s.db_pool_recycle == 1800


def test_db_pool_env_override_parses_int(monkeypatch):
    monkeypatch.setenv("DB_POOL_SIZE", "4")
    monkeypatch.setenv("DB_MAX_OVERFLOW", "1")
    monkeypatch.setenv("DB_POOL_TIMEOUT", "15")
    monkeypatch.setenv("DB_POOL_RECYCLE", "900")
    s = Settings(_env_file=None)
    assert s.db_pool_size == 4
    assert isinstance(s.db_pool_size, int)
    assert s.db_max_overflow == 1
    assert isinstance(s.db_max_overflow, int)
    assert s.db_pool_timeout == 15
    assert s.db_pool_recycle == 900


def test_invalid_db_pool_settings_rejected(monkeypatch):
    for key, bad_val in (
        ("DB_POOL_SIZE", "0"),
        ("DB_MAX_OVERFLOW", "-1"),
        ("DB_POOL_TIMEOUT", "0"),
        ("DB_POOL_RECYCLE", "0"),
    ):
        with monkeypatch.context() as m:
            m.setenv(key, bad_val)
            with pytest.raises(ValidationError):
                Settings(_env_file=None)
