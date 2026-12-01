"""Кнопки під кроками «Першого повідомлення»: intro:{N} — натиснуто під кроком N.
Крок N+1 надсилається один раз: учасник «бере» його атомарним UPDATE ... WHERE intro_step = N,
тож подвійне натискання чи повторна доставка апдейту не дублюють повідомлення."""

import logging

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.methods import EditMessageReplyMarkup
from aiogram.types import CallbackQuery
from sqlalchemy import update

from app.bot.handlers.common import answer
from app.bot.intro import is_evening_start, send_intro_step, when_phrase
from app.clock import clock
from app.config import parse_hhmm
from app.context import AppContext
from app.db.models import Participant, Status, StudySession
from app.domain.allocation import group_of
from app.domain.events import BOT, log_event
from app.domain.participants import by_chat
from app.domain.sessions import JoinCase, first_session, join_case
from app.scheduler.jobs import Jobs

log = logging.getLogger(__name__)


async def _claim(
    ctx: AppContext, chat_id: int, step: int
) -> tuple[Participant, str, int, StudySession] | None:
    """(учасник, group, кількість кроків, сесія дня 1), якщо натискання під кроком step дійсне."""
    async with ctx.db() as session, session.begin():
        participant = await by_chat(session, chat_id)
        if participant is None or participant.status != Status.ACTIVE:
            return None
        group = await group_of(session, participant.id)
        first = await first_session(session, participant.id)
        if group is None or first is None:
            return None
        total = len(ctx.content.instructions.intro(group))
        query = update(Participant).where(Participant.id == participant.id, Participant.intro_step == step)
        if step < total:
            query = query.values(intro_step=step + 1)
        elif step == total:
            query = query.where(Participant.intro_read_at.is_(None)).values(intro_read_at=clock.now())
        else:
            return None
        if (await session.execute(query)).rowcount != 1:
            return None
        if step < total:
            log_event(session, "intro_step", actor=BOT, participant_id=participant.id, step=step + 1)
        else:
            log_event(session, "intro_read", actor=BOT, participant_id=participant.id)
        return participant, group, total, first


async def on_intro_button(callback: CallbackQuery, ctx: AppContext) -> None:
    chat_id = callback.from_user.id
    step = int((callback.data or "").split(":", 1)[1])
    claimed = await _claim(ctx, chat_id, step)
    if claimed is None:
        await answer(ctx, callback, "button_outdated")
        return
    participant, group, total, first = claimed
    participant_id = participant.id
    await answer(ctx, callback)

    if step < total:
        result = await send_intro_step(ctx, participant_id, chat_id, group, step + 1)
        if not result.ok:
            # Наступний крок не дійшов — повертаємо крок, щоб кнопку можна було натиснути ще раз.
            async with ctx.db() as session, session.begin():
                await session.execute(
                    update(Participant)
                    .where(Participant.id == participant_id, Participant.intro_step == step + 1)
                    .values(intro_step=step)
                )
            return
    else:
        await _finish_intro(ctx, participant, first, chat_id)

    if callback.message is not None:
        try:
            await ctx.sender.call(
                EditMessageReplyMarkup(chat_id=chat_id, message_id=callback.message.message_id, reply_markup=None)
            )
        except TelegramAPIError:
            log.info("Не вдалося прибрати кнопку з кроку вступу")


def _joined_late(ctx: AppContext, participant: Participant) -> bool:
    """Код прийнято пізно ввечері (з LATE_JOIN_CUTOFF): перший день — завтра. Лише ввечері,
    щоб LATE_JOIN_CUTOFF=00:00 («завжди з завтра») не казав «ви приєдналися пізно» вдень."""
    joined = participant.randomized_at
    if joined is None or join_case(ctx.settings, joined) != JoinCase.TOMORROW:
        return False
    return joined.astimezone(ctx.settings.tz).time() >= parse_hhmm(ctx.settings.daily_time)


async def _finish_intro(ctx: AppContext, participant: Participant, first: StudySession, chat_id: int) -> None:
    """Відповідь на «Все зрозуміло»: коли буде перше завдання, а ввечері — одразу саме завдання."""
    if is_evening_start(ctx, participant, first):
        async with ctx.db() as session, session.begin():
            await session.execute(
                update(StudySession)
                .where(StudySession.id == first.id, StudySession.sent_at.is_(None))
                .values(scheduled_for=clock.now())
            )
        key, values = "intro_read_now", {}
    elif first.sent_at is not None:
        # Перше завдання вже прийшло, поки учасник читав вступ.
        key, values = "intro_read_started", {}
    elif _joined_late(ctx, participant):
        key, values = "intro_read_late", {"when": when_phrase(ctx, first.scheduled_for)}
    else:
        key, values = "intro_read", {"when": when_phrase(ctx, first.scheduled_for)}
    await ctx.sender.send(chat_id, ctx.content.t(key, **values), participant_id=participant.id, text_key=key)
    if key == "intro_read_now":
        await Jobs(ctx).send_due(participant_id=participant.id)


def make_router() -> Router:
    router = Router(name="intro")
    router.callback_query.register(on_intro_button, F.data.regexp(r"^intro:\d+$"))
    return router
