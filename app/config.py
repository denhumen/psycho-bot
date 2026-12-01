import re
from datetime import time
from functools import cached_property
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent

MAX_REMINDERS = 2

_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def parse_hhmm(value: str) -> time:
    value = value.strip()
    if not _HHMM.match(value):
        raise ValueError(f"очікується час у форматі HH:MM, отримано {value!r}")
    hours, minutes = value.split(":")
    return time(int(hours), int(minutes))


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    bot_token: SecretStr = SecretStr("")
    database_path: Path = Path("/data/study.db")
    session_secret: SecretStr = SecretStr("")
    port: int = 8000
    timezone: str = "Europe/Kyiv"

    code_validation: Literal["whitelist", "open"] = "whitelist"
    code_regex: str = r"^[A-Za-zА-Яа-яІіЇїЄєҐґ0-9_-]{4,32}$"
    # Щоденне повідомлення — для всіх о цій годині (за TIMEZONE).
    daily_time: str = "19:00"
    # Перший день: код до DAILY_TIME — сьогодні о DAILY_TIME; між DAILY_TIME і цим часом —
    # сьогодні, одразу після вступу; з цього часу — завтра. 00:00 — завжди з завтра.
    late_join_cutoff: str = "23:00"
    # Нагадування, якщо учасник ще не натиснув кнопку дня: о DAILY_TIME + N годин
    # (не більше двох). Порожньо — нагадувань немає.
    reminder_offsets_hours: str = "2,4"
    post_survey_url_template: str = ""
    # Попередньо заповнене посилання на анкету для сторінки /join; {code} — виданий код.
    # Порожньо — сторінка /join вимкнена.
    join_form_url_template: str = ""

    admin_chat_id: int | None = None
    backup_chat_id: int | None = None
    backup_time: str = "03:00"
    digest_time: str = "09:00"

    allocation_block_size: int = 4
    allocation_initial_blocks: int = 100

    cookie_secure: bool = True
    dev_day_minutes: int | None = None
    content_dir: Path = PROJECT_ROOT / "content"
    log_level: str = "INFO"

    @field_validator("admin_chat_id", "backup_chat_id", "dev_day_minutes", mode="before")
    @classmethod
    def _empty_is_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("backup_time", "digest_time", "daily_time", "late_join_cutoff")
    @classmethod
    def _check_hhmm(cls, value: str) -> str:
        parse_hhmm(value)
        return value.strip()

    @field_validator("reminder_offsets_hours")
    @classmethod
    def _check_offsets(cls, value: str) -> str:
        items = [item.strip() for item in value.split(",") if item.strip()]
        try:
            offsets = [float(item) for item in items]
        except ValueError as exc:
            raise ValueError("REMINDER_OFFSETS_HOURS — числа через кому, напр. 2,4") from exc
        if len(offsets) > MAX_REMINDERS or any(o <= 0 for o in offsets) or offsets != sorted(set(offsets)):
            raise ValueError(f"REMINDER_OFFSETS_HOURS — до {MAX_REMINDERS} додатних чисел за зростанням")
        return ",".join(items)

    @field_validator("code_regex")
    @classmethod
    def _check_regex(cls, value: str) -> str:
        re.compile(value)
        return value

    @field_validator("timezone")
    @classmethod
    def _check_tz(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (KeyError, ValueError) as exc:
            raise ValueError(f"невідома часова зона {value!r}") from exc
        return value

    @model_validator(mode="after")
    def _check_numbers(self) -> "Settings":
        if self.allocation_block_size < 2 or self.allocation_block_size % 2:
            raise ValueError("ALLOCATION_BLOCK_SIZE має бути парним і ≥ 2")
        if self.allocation_initial_blocks < 1:
            raise ValueError("ALLOCATION_INITIAL_BLOCKS має бути ≥ 1")
        daily = parse_hhmm(self.daily_time)
        late = parse_hhmm(self.late_join_cutoff)
        if late <= daily and late != time(0, 0):
            raise ValueError("LATE_JOIN_CUTOFF має бути пізніше за DAILY_TIME (або 00:00 — завжди з завтра)")
        last = max(self.reminder_offsets, default=0.0)
        if daily.hour * 60 + daily.minute + last * 60 >= 24 * 60:
            raise ValueError("останнє нагадування (DAILY_TIME + REMINDER_OFFSETS_HOURS) має бути до півночі")
        if self.dev_day_minutes is not None and self.dev_day_minutes < 1:
            raise ValueError("DEV_DAY_MINUTES має бути ≥ 1 або порожнім")
        if self.post_survey_url_template and "{code}" not in self.post_survey_url_template:
            raise ValueError("POST_SURVEY_URL_TEMPLATE має містити {code}")
        if self.join_form_url_template and (
            "{code}" not in self.join_form_url_template or not self.join_form_url_template.startswith("https://")
        ):
            raise ValueError("JOIN_FORM_URL_TEMPLATE має починатися з https:// і містити {code}")
        return self

    @cached_property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @cached_property
    def reminder_offsets(self) -> list[float]:
        return [float(item) for item in self.reminder_offsets_hours.split(",") if item]

    @cached_property
    def code_pattern(self) -> re.Pattern[str]:
        return re.compile(self.code_regex)

    def check_runtime(self) -> None:
        """Вимоги для повноцінного запуску (бот + адмінка), не потрібні тестам і CLI."""
        missing = [
            name
            for name, value in (
                ("BOT_TOKEN", self.bot_token.get_secret_value()),
                ("SESSION_SECRET", self.session_secret.get_secret_value()),
                ("POST_SURVEY_URL_TEMPLATE", self.post_survey_url_template),
            )
            if not value
        ]
        if missing:
            raise RuntimeError("Не задано обов'язкові змінні оточення: " + ", ".join(missing))
        if len(self.session_secret.get_secret_value()) < 32:
            raise RuntimeError("SESSION_SECRET має бути щонайменше 32 символи")
