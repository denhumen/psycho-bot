import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import create_engine as create_sync_engine
from sqlalchemy import select, text

from app.config import Settings
from app.db.migrate import run_migrations
from app.db.models import Base, Participant
from app.main import create_app
from tests.conftest import make_settings
from tests.fakes import make_bot


def test_settings_parse_lists_and_empty_ids(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REMINDER_OFFSETS_HOURS", " 1.5, 3 ")
    monkeypatch.setenv("BACKUP_CHAT_ID", "")
    monkeypatch.setenv("ADMIN_CHAT_ID", "-100123")
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    assert s.reminder_offsets == [1.5, 3.0] and s.daily_time == "19:00" and s.late_join_cutoff == "23:00"
    assert s.backup_chat_id is None
    assert s.admin_chat_id == -100123


@pytest.mark.parametrize(
    "overrides",
    [
        {"daily_time": "9:00"},
        {"reminder_offsets_hours": "4,2"},
        {"reminder_offsets_hours": "1,2,3"},
        {"daily_time": "21:00"},  # друге нагадування (+4 год) — уже після півночі
        {"backup_time": "25:00"},
        {"allocation_block_size": 3},
        {"post_survey_url_template": "https://example.com/no-code"},
        {"timezone": "Mars/Base"},
        {"late_join_cutoff": "15:00"},  # раніше за DAILY_TIME (16:00 у тестах), і не 00:00
    ],
)
def test_settings_reject_invalid(tmp_path: Path, overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        make_settings(tmp_path, **overrides)


def test_runtime_check_requires_secrets(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="BOT_TOKEN"):
        make_settings(tmp_path, bot_token="").check_runtime()


def test_migrations_match_models(tmp_path: Path) -> None:
    db_path = tmp_path / "m.db"
    run_migrations(db_path)
    run_migrations(db_path)  # повторний upgrade head — no-op
    engine = create_sync_engine(f"sqlite:///{db_path.as_posix()}")
    with engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    engine.dispose()
    assert diff == []


async def test_engine_pragmas_and_utc_roundtrip(db) -> None:  # type: ignore[no-untyped-def]
    async with db() as s:
        assert (await s.execute(text("PRAGMA journal_mode"))).scalar() == "wal"
        assert (await s.execute(text("PRAGMA foreign_keys"))).scalar() == 1
        assert (await s.execute(text("PRAGMA busy_timeout"))).scalar() == 5000
        moment = datetime(2026, 3, 29, 1, 30, tzinfo=UTC)
        s.add(Participant(code="ABCD", consented_at=moment))
        await s.commit()
    async with db() as s:
        p = (await s.execute(select(Participant))).scalar_one()
        assert p.consented_at == moment
        assert p.consented_at.tzinfo is not None
        assert p.created_at.tzinfo is not None


def test_healthz(settings: Settings) -> None:
    app = create_app(settings, run_background=False, bot=make_bot())
    with TestClient(app) as client:
        response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_full_app_starts_polls_ticks_and_stops(settings: Settings) -> None:
    """Повний lifespan: міграції, polling, планувальник; коректна зупинка (як на SIGTERM)."""
    bot = make_bot()
    app = create_app(settings, run_background=True, bot=bot)
    with TestClient(app) as client:
        for _ in range(100):
            if client.get("/healthz").status_code == 200:
                break
            time.sleep(0.02)
        assert client.get("/healthz").json() == {"status": "ok"}
        assert app.state.ctx.scheduler_enabled
    calls = {type(c).__name__ for c in bot.session.calls}  # type: ignore[attr-defined]
    assert {"GetMe", "GetUpdates"} <= calls
