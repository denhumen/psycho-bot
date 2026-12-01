"""Повідомлення «де я і що далі» — для /start від зареєстрованого і /status.
Усе обчислюється з БД, тож після рестарту учасник завжди може продовжити."""

from datetime import datetime

from aiogram.types import InlineKeyboardMarkup
from sqlalchemy import select

from app.bot import keyboards
from app.bot.intro import send_intro
from app.clock import clock
from app.context import AppContext
from app.db.models import Participant, Status, StudySession
from app.domain.participants import post_survey_url
from app.domain.sessions import start_participant

# registered — код прийнято, участь ще не стартувала; consented — проміжний стан старих версій.
NOT_STARTED = (Status.REGISTERED, Status.CONSENTED)


def local_date_time(ctx: AppContext, moment: datetime) -> tuple[str, str]:
    local = moment.astimezone(ctx.settings.tz)
    return local.strftime("%d.%m.%Y"), local.strftime("%H:%M")


async def build_status(ctx: AppContext, participant_id: int) -> tuple[str, str, InlineKeyboardMarkup | None]:
    """(текст, text_key, клавіатура) для поточного стану учасника."""
    content = ctx.content
    async with ctx.read() as session:
        participant = await session.get(Participant, participant_id)
        assert participant is not None
        sessions = (
            await session.execute(
                select(StudySession).where(StudySession.participant_id == participant_id).order_by(StudySession.day)
            )
        ).scalars().all()

    status = participant.status
    assert status not in NOT_STARTED, "до старту send_status стартує участь, а не показує статус"
    if status == Status.ACTIVE:
        sent = [s for s in sessions if s.sent_at is not None]
        if not sent:
            date, time = local_date_time(ctx, sessions[0].scheduled_for)
            return content.t("status_waiting", date=date, time=time), "status_waiting", None
        latest = sent[-1]
        markup = None
        if latest.completed_at is not None:
            today = content.t("status_today_done")
        elif latest.skipped_at is not None:
            today = content.t("status_today_skipped")
        elif latest.missed_at is not None or latest.deadline <= clock.now():
            today = content.t("status_today_missed")
        else:
            today = content.t("status_today_pending")
            markup = keyboards.day_buttons(content, latest.id)
        text = content.t("status_active", day=latest.day, today=today, time=ctx.settings.daily_time)
        return text, "status_active", markup
    if status == Status.COMPLETED:
        url = post_survey_url(ctx.settings, participant.code)
        return content.t("status_completed", url=url), "status_completed", None
    if status == Status.DECLINED:
        return content.t("status_declined"), "status_declined", None
    return content.t("status_withdrawn"), "status_withdrawn", None


async def send_status(ctx: AppContext, participant_id: int, chat_id: int) -> None:
    """Учасник із прийнятим кодом, що ще не стартував (процес упав між реєстрацією і стартом
    або стара версія з окремою згодою), стартує тут: згоду дають до бота."""
    async with ctx.read() as session:
        participant = await session.get(Participant, participant_id)
    assert participant is not None
    if participant.status in NOT_STARTED:
        result = await start_participant(ctx, participant_id)
        if result is not None and result.started_now:
            # Якщо процес упаде до надсилання, перше повідомлення дошле планувальник.
            await send_intro(ctx, participant_id, chat_id)
            return
    text, key, markup = await build_status(ctx, participant_id)
    await ctx.sender.send(chat_id, text, participant_id=participant_id, text_key=key, reply_markup=markup)
