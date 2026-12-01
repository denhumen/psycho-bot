from datetime import timedelta

from aiogram.types import ChatMemberBanned, ChatMemberMember, ChatMemberUpdated, Update, User
from sqlalchemy import select

from app.clock import clock
from app.context import AppContext
from app.db.models import Event, Message, Participant, Status, StudySession
from tests.conftest import activate, get_session, mark_sent
from tests.fakes import BotHarness, FakeTelegram

CHAT = 9001


async def participant(ctx: AppContext, pid: int) -> Participant:
    async with ctx.read() as s:
        p = await s.get(Participant, pid)
    assert p is not None
    return p


async def test_status_before_first_instruction(harness: BotHarness, tg: FakeTelegram, ctx: AppContext) -> None:
    await activate(harness, CHAT, "STAT01")
    tg.clear()
    await harness.text(CHAT, "/status")
    assert tg.texts(CHAT) == [ctx.content.t("status_waiting", date="03.03.2026", time="16:00")]


async def test_status_with_open_day_offers_buttons(harness: BotHarness, tg: FakeTelegram, ctx: AppContext) -> None:
    pid = await activate(harness, CHAT, "STAT02")
    await mark_sent(ctx, pid, 1)
    await harness.press(CHAT, f"day:{(await get_session(ctx, pid, 1)).id}:skip")
    tg.clear()
    await harness.text(CHAT, "/status")
    content = ctx.content
    skipped = content.t("status_active", day=1, today=content.t("status_today_skipped"), time="16:00")
    assert tg.texts(CHAT) == [skipped]
    s2 = await mark_sent(ctx, pid, 2)
    tg.clear()
    await harness.text(CHAT, "/status")
    expected = content.t("status_active", day=2, today=content.t("status_today_pending"), time="16:00")
    assert tg.texts(CHAT) == [expected]
    assert tg.last_markup(CHAT).inline_keyboard[0][0].callback_data == f"day:{s2.id}:done"


async def test_time_command_is_gone(harness: BotHarness, tg: FakeTelegram, ctx: AppContext) -> None:
    """Час для всіх фіксований (DAILY_TIME), тож /time — звичайне повідомлення команді."""
    await activate(harness, CHAT, "TIME02")
    tg.clear()
    await harness.text(CHAT, "/time")
    assert tg.texts(CHAT) == [ctx.content.t("free_text_ack_active")]


async def test_stop_flow(harness: BotHarness, tg: FakeTelegram, ctx: AppContext) -> None:
    pid = await activate(harness, CHAT, "STOP01")
    tg.clear()
    await harness.text(CHAT, "/stop")
    assert tg.texts(CHAT) == [ctx.content.t("stop_confirm")]
    await harness.press(CHAT, "stop:no")
    assert (await participant(ctx, pid)).status == Status.ACTIVE
    await harness.press(CHAT, "stop:yes")
    p = await participant(ctx, pid)
    assert p.status == Status.WITHDRAWN and p.withdrawn_at == clock.now()
    assert tg.texts(CHAT)[-2:] == [ctx.content.t("stop_cancelled"), ctx.content.t("stopped")]
    tg.clear()
    await harness.text(CHAT, "/stop")
    assert tg.texts(CHAT) == [ctx.content.t("stop_unavailable")]
    async with ctx.read() as s:
        # Дані учасника не видалено.
        assert len((await s.execute(select(StudySession).where(StudySession.participant_id == pid))).all()) == 7


async def test_help_and_commands_for_unregistered(harness: BotHarness, tg: FakeTelegram, ctx: AppContext) -> None:
    await harness.text(CHAT, "/help")
    await harness.text(CHAT, "/status")
    await harness.text(CHAT, "/stop")
    assert tg.texts(CHAT) == [ctx.content.t("help"), ctx.content.t("not_registered"), ctx.content.t("not_registered")]
    assert "@support_test" in tg.texts(CHAT)[0]


async def test_free_text_saved_and_acked_once_per_6h(harness: BotHarness, tg: FakeTelegram, ctx: AppContext) -> None:
    pid = await activate(harness, CHAT, "TEXT01")
    tg.clear()
    await harness.text(CHAT, "Добрий день, у мене питання")
    await harness.text(CHAT, "І ще одне")
    assert tg.texts(CHAT) == [ctx.content.t("free_text_ack_active")]
    clock.advance(timedelta(hours=6))
    await harness.text(CHAT, "Минуло 6 годин")
    assert len(tg.texts(CHAT)) == 2
    async with ctx.read() as s:
        incoming = (
            await s.execute(select(Message).where(Message.participant_id == pid, Message.direction == "in"))
        ).scalars().all()
    assert [m.text for m in incoming] == ["Добрий день, у мене питання", "І ще одне", "Минуло 6 годин"]
    assert all(m.kind == "participant_text" and m.read_by_admin_at is None for m in incoming)


async def test_free_text_from_not_active(harness: BotHarness, tg: FakeTelegram, ctx: AppContext) -> None:
    await activate(harness, CHAT, "TEXT02")
    await harness.text(CHAT, "/stop")
    await harness.press(CHAT, "stop:yes")
    tg.clear()
    await harness.text(CHAT, "а що далі?")
    assert tg.texts(CHAT) == [ctx.content.t("free_text_ack")]


async def test_media_is_not_stored(harness: BotHarness, tg: FakeTelegram, ctx: AppContext) -> None:
    pid = await activate(harness, CHAT, "MEDIA1")
    tg.clear()
    await harness.photo(CHAT)
    await harness.photo(CHAT)
    assert tg.texts(CHAT) == [ctx.content.t("media_not_supported")]
    async with ctx.read() as s:
        texts = (
            await s.execute(select(Message.text).where(Message.participant_id == pid, Message.direction == "in"))
        ).scalars().all()
    assert texts == ["[медіа: photo]", "[медіа: photo]"]


async def test_block_and_unblock(harness: BotHarness, ctx: AppContext) -> None:
    pid = await activate(harness, CHAT, "BLOCK2")
    user = User(id=CHAT, is_bot=False, first_name="T")
    bot_user = User(id=123456, is_bot=True, first_name="Bot")
    update = Update(
        update_id=777_001,
        my_chat_member=ChatMemberUpdated(
            chat={"id": CHAT, "type": "private"},
            from_user=user,
            date=clock.now(),
            old_chat_member=ChatMemberMember(user=bot_user),
            new_chat_member=ChatMemberBanned(user=bot_user, until_date=0),
        ),
    )
    await harness.feed(update)
    assert (await participant(ctx, pid)).bot_blocked
    await harness.text(CHAT, "/status")  # учасник повернувся і пише
    assert not (await participant(ctx, pid)).bot_blocked
    async with ctx.read() as s:
        types = (await s.execute(select(Event.type).where(Event.type.like("bot_%")))).scalars().all()
    assert types == ["bot_blocked", "bot_unblocked"]
