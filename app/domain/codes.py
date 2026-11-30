"""Коди учасників: завантаження для CODE_VALIDATION=whitelist і видача сторінкою /join."""

import csv
import io
import secrets
from dataclasses import dataclass, field

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.db.models import AllowedCode, Participant
from app.domain.participants import normalize_code


@dataclass
class UploadReport:
    added: list[str] = field(default_factory=list)
    duplicates: list[str] = field(default_factory=list)
    invalid: list[str] = field(default_factory=list)


HEADER_NAMES = {"code", "codes", "код", "коди"}


def parse_codes(text: str) -> list[str]:
    """Один код у рядку; для CSV береться перша колонка. Порожні рядки і рядок
    заголовка (code/код) ігноруються."""
    values = []
    for index, row in enumerate(csv.reader(io.StringIO(text))):
        if not row or not row[0].strip():
            continue
        if index == 0 and row[0].strip().lower() in HEADER_NAMES:
            continue
        values.append(row[0].strip())
    return values


async def upload_codes(session: AsyncSession, settings: Settings, raw: list[str], uploaded_by: str) -> UploadReport:
    report = UploadReport()
    existing = set((await session.execute(select(AllowedCode.code))).scalars())
    for value in raw:
        code = normalize_code(value)
        if not settings.code_pattern.match(code):
            report.invalid.append(value)
        elif code in existing:
            report.duplicates.append(code)
        else:
            existing.add(code)
            session.add(AllowedCode(code=code, uploaded_by=uploaded_by))
            report.added.append(code)
    return report


async def code_stats(session: AsyncSession) -> tuple[int, int]:
    """(усього, використано)."""
    total = (await session.execute(select(func.count()).select_from(AllowedCode))).scalar_one()
    used = (
        await session.execute(
            select(func.count()).select_from(AllowedCode).join(Participant, Participant.code == AllowedCode.code)
        )
    ).scalar_one()
    return total, used


# --- видача кодів сторінкою /join -------------------------------------------

JOIN_ISSUER = "/join"
# Без символів, які легко сплутати: 0/O, 1/I/L, 2/Z, 5/S, 8/B.
JOIN_ALPHABET = "ACDEFGHJKMNPQRTUVWXY34679"
JOIN_CODE_LENGTH = 6


def generate_code() -> str:
    return "".join(secrets.choice(JOIN_ALPHABET) for _ in range(JOIN_CODE_LENGTH))


async def issue_code(session: AsyncSession, settings: Settings) -> str:
    """Новий унікальний код: не збігається ні з виданими/завантаженими, ні з кодами учасників.
    Пишеться в allowed_codes, тож працює і за CODE_VALIDATION=whitelist."""
    while True:
        code = generate_code()
        if not settings.code_pattern.match(code):
            raise RuntimeError(f"згенерований код {code} не проходить CODE_REGEX — змініть CODE_REGEX")
        taken = await session.get(AllowedCode, code) or (
            await session.execute(select(Participant.id).where(Participant.code == code))
        ).first()
        if not taken:
            session.add(AllowedCode(code=code, uploaded_by=JOIN_ISSUER))
            return code


async def is_issued(session: AsyncSession, code: str) -> bool:
    found = await session.get(AllowedCode, code)
    return found is not None and found.uploaded_by == JOIN_ISSUER
