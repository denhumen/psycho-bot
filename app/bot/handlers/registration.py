from app.bot import keyboards
from app.bot.views import send_status
from app.context import AppContext
from app.domain.participants import Registration, register_code


_REPLY_KEYS = {
    Registration.INVALID_FORMAT: "code_invalid_format",
    Registration.NOT_FOUND: "code_not_found",
    Registration.CONFLICT: "code_conflict",
}


async def handle_code(ctx: AppContext, chat_id: int, raw: str) -> None:
    result = await register_code(ctx, chat_id, raw)
    if result.outcome in _REPLY_KEYS:
        # Учасника для цього chat_id ще немає — у messages не логуємо.
        key = _REPLY_KEYS[result.outcome]
        await ctx.sender.send(chat_id, ctx.content.t(key), text_key=key)
        return
    assert result.participant_id is not None
    if result.outcome == Registration.ALREADY_REGISTERED:
        await send_status(ctx, result.participant_id, chat_id)
        return
    await ctx.sender.send(
        chat_id,
        ctx.content.t("consent"),
        participant_id=result.participant_id,
        text_key="consent",
        reply_markup=keyboards.consent(ctx.content),
    )
