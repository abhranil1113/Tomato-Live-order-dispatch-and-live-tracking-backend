from app.core.config import Settings


def test_db_pool_defaults():
    s = Settings(_env_file=None)
    assert s.db_pool_size == 5
    assert s.db_max_overflow == 2


def test_db_pool_env_override_parses_int(monkeypatch):
    monkeypatch.setenv("DB_POOL_SIZE", "4")
    monkeypatch.setenv("DB_MAX_OVERFLOW", "1")
    s = Settings(_env_file=None)
    assert s.db_pool_size == 4
    assert isinstance(s.db_pool_size, int)
    assert s.db_max_overflow == 1
    assert isinstance(s.db_max_overflow, int)
