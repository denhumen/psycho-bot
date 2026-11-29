"""Кнопки дня під щоденним повідомленням і нагадуваннями:
«Сьогодні виконано» (done) або «Сьогодні не планую» (skip). Перша відповідь фіксується,
день закривається; повторні натискання нічого не змінюють."""

import logging
from enum import StrEnum

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.methods import EditMessageReplyMarkup
from aiogram.types import CallbackQuery
from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert

from app.bot.handlers.common import answer
from app.clock import clock
from app.context import AppContext
from app.db.models import CheckinAnswer, Kind, Message, Participant, Status, StudySession
from app.domain.content import DAY_DONE, DAY_QUESTION
from app.domain.events import BOT, log_event
from app.domain.participants import by_chat

log = logging.getLogger(__name__)


class Check(StrEnum):
    OK = "ok"
    OUTDATED = "button_outdated"
    EXPIRED = "checkin_expired"
    DONE = "checkin_already_done"


def _check(participant: Participant | None, study_session: StudySession | None) -> Check:
    if participant is None or study_session is None or study_session.participant_id != participant.id:
        return Check.OUTDATED
    if study_session.completed_at is not None or study_session.skipped_at is not None:
        return Check.DONE
    if study_session.missed_at is not None or clock.now() >= study_session.deadline:
        return Check.EXPIRED
    if participant.status != Status.ACTIVE or study_session.sent_at is None:
        return Check.OUTDATED
    return Check.OK


async def on_day_answer(callback: CallbackQuery, ctx: AppContext) -> None:
    """day:{session_id}:{done|skip}"""
    chat_id = callback.from_user.id
    _, raw_session_id, value = (callback.data or "").split(":", 2)
    labels = dict(ctx.content.checkin.day.choices())
    if value not in labels:
        await answer(ctx, callback, Check.OUTDATED.value)
        return

    recorded = False
    async with ctx.db() as session, session.begin():
        participant = await by_chat(session, chat_id)
        study_session = await session.get(StudySession, int(raw_session_id))
        check = _check(participant, study_session)
        if check == Check.OK:
            assert participant is not None and study_session is not None
            result = await session.execute(
                insert(CheckinAnswer)
                .values(
                    session_id=study_session.id,
                    question_id=DAY_QUESTION,
                    value=value,
                    answered_at=clock.now(),
                    created_at=clock.now(),
                )
                .on_conflict_do_nothing()
            )
            recorded = result.rowcount == 1
            if recorded:
                if value == DAY_DONE:
                    study_session.completed_at = clock.now()
                else:
                    study_session.skipped_at = clock.now()
                log_event(
                    session,
                    "day_done" if value == DAY_DONE else "day_skipped",
                    actor=BOT,
                    participant_id=participant.id,
                    day=study_session.day,
                )
            other_messages = (
                await session.execute(
                    select(Message.telegram_message_id).where(
                        Message.participant_id == participant.id,
                        Message.direction == "out",
                        Message.session_day == study_session.day,
                        Message.kind.in_([Kind.INSTRUCTION, Kind.AUTO_REMINDER]),
                        Message.telegram_message_id.is_not(None),
                    )
                )
            ).scalars().all()
    if check != Check.OK:
        await answer(ctx, callback, check.value)
        return
    assert participant is not None
    await answer(ctx, callback)
    if not recorded:
        return
    await ctx.sender.mark_choice(chat_id, callback.message, labels[value])
    # Кнопки під іншими повідомленнями цього дня (щоденне і нагадування) більше не потрібні.
    pressed = callback.message.message_id if callback.message else None
    for message_id in other_messages:
        if message_id == pressed:
            continue
        try:
            await ctx.sender.call(EditMessageReplyMarkup(chat_id=chat_id, message_id=message_id, reply_markup=None))
        except TelegramAPIError:
            log.info("Не вдалося прибрати кнопки з повідомлення дня")
    key = "day_done" if value == DAY_DONE else "day_skipped"
    await ctx.sender.send(chat_id, ctx.content.t(key), participant_id=participant.id, text_key=key)


def make_router() -> Router:
    router = Router(name="checkin")
    router.callback_query.register(on_day_answer, F.data.regexp(r"^day:\d+:[a-z]+$"))
    return router
