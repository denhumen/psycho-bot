"""Кнопки дня: «Сьогодні виконано» / «Сьогодні не планую» під щоденним повідомленням і нагадуваннями."""

from datetime import UTC, datetime, timedelta

from aiogram.methods import EditMessageReplyMarkup, EditMessageText
from sqlalchemy import select

from app.clock import clock
from app.context import AppContext
from app.db.models import AllocationSlot, CheckinAnswer, Event, StudySession
from app.scheduler.loop import Scheduler
from tests.conftest import activate, close_ctx, get_session, open_ctx
from tests.fakes import BotHarness, FakeTelegram, fake

CHAT = 8001
DAY1 = datetime(2026, 3, 3, 14, 0, tzinfo=UTC)  # 03.03 16:00 за Києвом


def scheduler(ctx: AppContext) -> Scheduler:
    s = Scheduler(ctx)
    s.jobs.pause_seconds = 0
    return s


async def answers(ctx: AppContext, session_id: int) -> dict[str, str]:
    async with ctx.read() as s:
        rows = (await s.execute(select(CheckinAnswer).where(CheckinAnswer.session_id == session_id))).scalars()
        return {row.question_id: row.value for row in rows}


async def day_one_sent(harness: BotHarness, code: str = "DAY001") -> tuple[int, StudySession]:
    pid = await activate(harness, CHAT, code)
    clock.freeze(DAY1)
    await scheduler(harness.ctx).tick()
    harness.tg.clear()
    return pid, await get_session(harness.ctx, pid, 1)


async def test_daily_message_has_two_buttons(harness: BotHarness, tg: FakeTelegram, ctx: AppContext) -> None:
    pid = await activate(harness, CHAT, "DAY002")
    clock.freeze(DAY1)
    await scheduler(ctx).tick()
    s1 = await get_session(ctx, pid, 1)
    buttons = [(b.text, b.callback_data) for row in tg.last_markup(CHAT).inline_keyboard for b in row]
    assert buttons == [(label, f"day:{s1.id}:{value}") for value, label in ctx.content.checkin.day.choices()]


async def test_done_closes_the_day(harness: BotHarness, tg: FakeTelegram, ctx: AppContext) -> None:
    pid, s1 = await day_one_sent(harness)
    await harness.press(CHAT, f"day:{s1.id}:done", message_text="Нагадуємо")
    assert tg.texts(CHAT) == [ctx.content.t("day_done")]
    assert await answers(ctx, s1.id) == {"result": "done"}
    s1 = await get_session(ctx, pid, 1)
    assert s1.completed_at == clock.now() and s1.skipped_at is None
    edit = next(c for c in tg.calls if isinstance(c, EditMessageText))
    assert edit.text.endswith("✅ " + dict(ctx.content.checkin.day.choices())["done"])


async def test_skip_closes_the_day_without_completing(harness: BotHarness, tg: FakeTelegram, ctx: AppContext) -> None:
    pid, s1 = await day_one_sent(harness)
    await harness.press(CHAT, f"day:{s1.id}:skip")
    assert tg.texts(CHAT) == [ctx.content.t("day_skipped")]
    s1 = await get_session(ctx, pid, 1)
    assert s1.skipped_at == clock.now() and s1.completed_at is None
    # Після «не планую» нагадувань за цей день більше немає.
    clock.advance(timedelta(hours=5))
    tg.clear()
    await scheduler(ctx).tick()
    assert tg.texts(CHAT) == []
    async with ctx.read() as s:
        types = (await s.execute(select(Event.type).where(Event.type.like("day_%")))).scalars().all()
    assert types == ["day_skipped"]


async def test_first_answer_wins(harness: BotHarness, tg: FakeTelegram, ctx: AppContext) -> None:
    _, s1 = await day_one_sent(harness)
    await harness.press(CHAT, f"day:{s1.id}:done")
    await harness.press(CHAT, f"day:{s1.id}:skip")
    await harness.press(CHAT, f"day:{s1.id}:done")
    assert await answers(ctx, s1.id) == {"result": "done"}
    assert tg.texts(CHAT) == [ctx.content.t("day_done")]
    assert [a.text for a in tg.callback_answers()[1:]] == [ctx.content.t("checkin_already_done")] * 2


async def test_press_after_midnight_is_ignored(harness: BotHarness, tg: FakeTelegram, ctx: AppContext) -> None:
    pid, s1 = await day_one_sent(harness)
    # 04.03 00:00 за Києвом — день закрито.
    clock.freeze(datetime(2026, 3, 3, 22, 0, tzinfo=UTC))
    await harness.press(CHAT, f"day:{s1.id}:done")
    assert await answers(ctx, s1.id) == {}
    assert tg.callback_answers()[-1].text == ctx.content.t("checkin_expired")


async def test_buttons_removed_from_other_messages_of_the_day(
    harness: BotHarness, tg: FakeTelegram, ctx: AppContext
) -> None:
    _, s1 = await day_one_sent(harness)
    clock.advance(timedelta(hours=2))
    await scheduler(ctx).tick()  # нагадування 1
    assert tg.texts(CHAT) == [ctx.content.t("auto_reminder")]
    # Натиснуто в іншому повідомленні (message_id не збігається ні з щоденним, ні з нагадуванням).
    await harness.press(CHAT, f"day:{s1.id}:done", message_id=424242)
    cleared = [c for c in tg.calls if isinstance(c, EditMessageReplyMarkup)]
    assert len(cleared) == 2 and all(c.reply_markup is None for c in cleared)  # щоденне і нагадування


async def test_restart_does_not_duplicate_answer(harness: BotHarness, ctx: AppContext) -> None:
    pid, s1 = await day_one_sent(harness)
    harness.tg.fail_next.append(RuntimeError("killed"))  # падіння під час відповіді на кнопку
    try:
        await harness.press(CHAT, f"day:{s1.id}:done")
    except RuntimeError:
        pass
    restarted = open_ctx(ctx.settings)
    tg2 = fake(restarted)
    await BotHarness(restarted).press(CHAT, f"day:{s1.id}:done")
    assert await answers(restarted, s1.id) == {"result": "done"}
    assert tg2.texts(CHAT) == [] and tg2.callback_answers()[-1].text == restarted.content.t("checkin_already_done")
    assert (await get_session(restarted, pid, 1)).completed_at is not None
    await close_ctx(restarted)


async def test_foreign_unsent_or_withdrawn_are_outdated(harness: BotHarness, tg: FakeTelegram, ctx: AppContext) -> None:
    pid, s1 = await day_one_sent(harness)
    s2 = await get_session(ctx, pid, 2)
    await harness.press(CHAT, f"day:{s2.id}:done")  # ще не надіслана
    await harness.press(9999, f"day:{s1.id}:done")  # чужа сесія
    await harness.press(CHAT, f"day:{s1.id}:maybe")  # невідоме значення
    await harness.press(CHAT, "stop:yes")
    await harness.press(CHAT, f"day:{s1.id}:done")  # вибув
    outdated = ctx.content.t("button_outdated")
    texts = [a.text for a in tg.callback_answers()]
    assert [texts[0], texts[1], texts[2], texts[-1]] == [outdated] * 4
    assert await answers(ctx, s1.id) == {}


async def test_day_texts_same_for_both_groups(harness: BotHarness, tg: FakeTelegram, ctx: AppContext) -> None:
    """Інваріант 6: нагадування і відповіді на кнопки однакові для обох груп."""
    chats = list(range(8100, 8108))
    pids = [await activate(harness, chat, f"GRP{i:03d}") for i, chat in enumerate(chats)]
    clock.freeze(DAY1)
    await scheduler(ctx).tick()
    tg.clear()
    clock.advance(timedelta(hours=2))
    await scheduler(ctx).tick()
    for chat, pid in zip(chats, pids, strict=True):
        await harness.press(chat, f"day:{(await get_session(ctx, pid, 1)).id}:done")
    async with ctx.read() as s:
        groups = set((await s.execute(select(AllocationSlot.group).where(AllocationSlot.participant_id.is_not(None)))).scalars())
    assert groups == {"A", "B"}
    assert len({tuple(tg.texts(chat)) for chat in chats}) == 1
