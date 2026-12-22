from typing import Any

import pytest

from rapidq.core.config import Settings


def make_settings(**overrides: Any) -> Settings:
    values = {"jwt_secret_key": "k" * 32, **overrides}
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


@pytest.mark.parametrize("scheme", ["postgresql://", "postgres://"])
def test_plain_postgres_url_uses_psycopg_driver(scheme: str) -> None:
    settings = make_settings(database_url=f"{scheme}u:p@host/db")
    assert settings.database_url == "postgresql+psycopg://u:p@host/db"


def test_explicit_driver_is_left_unchanged() -> None:
    settings = make_settings(database_url="postgresql+psycopg://u:p@host/db")
    assert settings.database_url == "postgresql+psycopg://u:p@host/db"


def test_empty_migration_url_becomes_none() -> None:
    settings = make_settings(
        database_url="postgresql://u:p@host/db", migration_database_url=""
    )
    assert settings.migration_database_url is None


def test_database_urls_are_hidden_from_repr() -> None:
    settings = make_settings(
        database_url="postgresql://u:hunter2-db-pass@host/db", jwt_secret_key="j" * 32
    )
    assert "hunter2-db-pass" not in repr(settings)
    assert "j" * 32 not in repr(settings)


def test_short_jwt_secret_is_rejected() -> None:
    with pytest.raises(ValueError):
        make_settings(
            database_url="postgresql://u:p@host/db", jwt_secret_key="too-short"
        )


def test_missing_database_url_fails_fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(ValueError):
        make_settings()
