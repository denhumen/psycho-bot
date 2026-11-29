from aiogram import F, Router
from aiogram.types import CallbackQuery

from app.bot.handlers.common import answer
from app.bot.intro import send_intro
from app.context import AppContext
from app.db.models import Status
from app.domain.events import BOT, set_status
from app.domain.participants import by_chat
from app.domain.sessions import start_participant

# consented — проміжний стан старої версії (згода дана, «Готовий почати» ще ні).
ANSWERABLE = (Status.REGISTERED, Status.CONSENTED)


async def on_consent(callback: CallbackQuery, ctx: AppContext) -> None:
    """«Погоджуюсь» одразу стартує участь і надсилає перше повідомлення групи; інших повідомлень немає."""
    chat_id = callback.from_user.id
    agreed = callback.data != "consent:no"
    async with ctx.read() as session:
        participant = await by_chat(session, chat_id)
    participant_id = participant.id if participant is not None else None

    accepted = False
    if participant_id is not None and agreed:
        result = await start_participant(ctx, participant_id)
        accepted = result is not None and result.started_now
    elif participant_id is not None:
        async with ctx.db() as session, session.begin():
            participant = await by_chat(session, chat_id)
            # Повторна доставка апдейту нічого не змінює.
            if participant is not None and participant.status in ANSWERABLE:
                set_status(session, participant, Status.DECLINED, actor=BOT)
                accepted = True
    if not accepted or participant_id is None:
        await answer(ctx, callback, "button_outdated")
        return

    content = ctx.content
    await answer(ctx, callback)
    await ctx.sender.mark_choice(chat_id, callback.message, content.t("btn_consent_yes" if agreed else "btn_consent_no"))
    if agreed:
        # Якщо процес упаде до надсилання, перше повідомлення дошле планувальник.
        await send_intro(ctx, participant_id, chat_id)
    else:
        await ctx.sender.send(
            chat_id, content.t("consent_declined"), participant_id=participant_id, text_key="consent_declined"
        )


def make_router() -> Router:
    router = Router(name="consent")
    # "ready" — кнопка «Готовий почати» зі старої версії: для того, хто вже дав згоду, вона стартує участь.
    router.callback_query.register(on_consent, F.data.in_({"consent:yes", "consent:no", "ready"}))
    return router
