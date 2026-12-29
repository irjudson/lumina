"""The database URL always names the psycopg2 driver (SQLAlchemy 2.1 drift)."""

from lumina.db.config import Settings, normalize_postgres_url


def test_default_url_names_psycopg2(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    s = Settings(
        postgres_user="u",
        postgres_password="p",
        postgres_host="h",
        postgres_port=5433,
        postgres_db="d",
    )
    assert s.database_url == "postgresql+psycopg2://u:p@h:5433/d"


def test_env_url_without_driver_is_normalized(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@h:5432/d")
    assert Settings().database_url == "postgresql+psycopg2://u:p@h:5432/d"


def test_env_url_with_driver_is_kept(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg2://u:p@h/d")
    assert Settings().database_url == "postgresql+psycopg2://u:p@h/d"


def test_normalize_short_scheme_and_others():
    assert normalize_postgres_url("postgres://h/d") == "postgresql+psycopg2://h/d"
    assert normalize_postgres_url("sqlite:///x.db") == "sqlite:///x.db"
