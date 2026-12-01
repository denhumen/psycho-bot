"""«Перше повідомлення» ланцюжком кроків і правила першого дня: код до 19:00 — сьогодні о 19:00,
19:00–23:00 — одразу після вступу, з 23:00 — завтра."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import EditMessageReplyMarkup, SendMessage
from sqlalchemy import select

from app.clock import clock
from app.context import AppContext
from app.db.models import Event, Participant, Status
from app.domain.allocation import group_of
from app.domain.content import ContentError, load_content
from app.scheduler.jobs import Jobs
from tests.conftest import activate, close_ctx, get_session, make_settings, open_ctx
from tests.fakes import BotHarness, FakeTelegram, fake
from tests.test_content import copy_content, patch_json

CHAT = 7100
STEPS = 4


async def _no_sleep(_: float) -> None:
    return None


def at_kyiv(hour: int, minute: int) -> datetime:
    """02.03.2026, час за Києвом."""
    return datetime(2026, 3, 2, hour, minute, tzinfo=ZoneInfo("Europe/Kyiv")).astimezone(UTC)


async def participant(ctx: AppContext, pid: int) -> Participant:
    async with ctx.read() as s:
        found = await s.get(Participant, pid)
    assert found is not None
    return found


async def group(ctx: AppContext, pid: int) -> str:
    async with ctx.read() as s:
        found = await group_of(s, pid)
    assert found is not None
    return found


async def event_types(ctx: AppContext, pid: int) -> list[str]:
    async with ctx.read() as s:
        rows = await s.execute(select(Event.type).where(Event.participant_id == pid).order_by(Event.id))
    return [t for t in rows.scalars() if t.startswith("intro")]


def step_text(ctx: AppContext, grp: str, step: int, when: str = "intro_when_tomorrow", time: str = "16:00") -> str:
    return ctx.content.instructions.intro_text(grp, step, when=ctx.content.t(when, time=time), time=time)


def real_schedule(tmp_path: Path) -> AppContext:
    return open_ctx(make_settings(tmp_path, daily_time="19:00", late_join_cutoff="23:00"))


async def finish_intro(harness: BotHarness) -> None:
    for step in range(1, STEPS + 1):
        await harness.press(CHAT, f"intro:{step}")


def button_data(tg: FakeTelegram, chat_id: int) -> list[str]:
    markup = tg.last_markup(chat_id)
    return [button.callback_data or "" for row in markup.inline_keyboard for button in row]


# --- правила першого дня ---------------------------------------------------


@pytest.mark.parametrize(
    ("hour", "minute", "first_day", "when"),
    [
        (18, 59, datetime(2026, 3, 2, 17, 0, tzinfo=UTC), "intro_when_today"),  # 02.03 о 19:00
        (0, 10, datetime(2026, 3, 2, 17, 0, tzinfo=UTC), "intro_when_today"),
        (23, 0, datetime(2026, 3, 3, 17, 0, tzinfo=UTC), "intro_when_tomorrow"),  # 03.03 о 19:00
        (23, 50, datetime(2026, 3, 3, 17, 0, tzinfo=UTC), "intro_when_tomorrow"),
    ],
)
async def test_first_day_before_19_and_after_23(
    tmp_path: Path, hour: int, minute: int, first_day: datetime, when: str
) -> None:
    ctx = real_schedule(tmp_path)
    clock.freeze(at_kyiv(hour, minute))
    harness, tg = BotHarness(ctx), fake(ctx)
    pid = await activate(harness, CHAT, "CUT001")
    assert (await get_session(ctx, pid, 1)).scheduled_for == first_day
    # Перший крок вступу каже, коли прийде перше завдання.
    assert tg.texts(CHAT)[-1] == step_text(ctx, await group(ctx, pid), 1, when=when, time="19:00")
    await close_ctx(ctx)


async def test_before_19_first_task_today_at_19(tmp_path: Path) -> None:
    ctx = real_schedule(tmp_path)
    clock.freeze(at_kyiv(17, 0))
    harness, tg = BotHarness(ctx), fake(ctx)
    pid = await activate(harness, CHAT, "CUT002")
    tg.clear()
    await finish_intro(harness)
    when = ctx.content.t("intro_when_today", time="19:00")
    assert tg.texts(CHAT)[-1] == ctx.content.t("intro_read", when=when)
    jobs = Jobs(ctx)
    jobs.pause_seconds = 0
    clock.freeze(at_kyiv(18, 59))
    await jobs.send_due()
    assert (await get_session(ctx, pid, 1)).sent_at is None
    clock.freeze(at_kyiv(19, 0))
    await jobs.send_due()
    assert (await get_session(ctx, pid, 1)).sent_at is not None
    assert tg.texts(CHAT)[-1] == ctx.content.instructions.text(await group(ctx, pid), 1)
    await close_ctx(ctx)


@pytest.mark.parametrize(("hour", "minute"), [(19, 0), (22, 59)])
async def test_evening_first_task_right_after_intro(tmp_path: Path, hour: int, minute: int) -> None:
    ctx = real_schedule(tmp_path)
    clock.freeze(at_kyiv(hour, minute))
    harness, tg = BotHarness(ctx), fake(ctx)
    pid = await activate(harness, CHAT, "EVE001")
    grp = await group(ctx, pid)
    assert tg.texts(CHAT) == [step_text(ctx, grp, 1, when="intro_when_now", time="19:00")]
    clock.advance(timedelta(minutes=5))
    tg.clear()
    await finish_intro(harness)
    texts = tg.texts(CHAT)
    assert texts[-2:] == [ctx.content.t("intro_read_now"), ctx.content.instructions.text(grp, 1)]
    first = await get_session(ctx, pid, 1)
    assert first.sent_at == clock.now()
    assert tg.sent(CHAT)[-1].parse_mode == ParseMode.HTML
    assert button_data(tg, CHAT) == [f"day:{first.id}:done", f"day:{first.id}:skip"]
    # Планувальник не дублює.
    tg.clear()
    jobs = Jobs(ctx)
    jobs.pause_seconds = 0
    await jobs.send_due()
    assert tg.texts(CHAT) == []
    await close_ctx(ctx)


async def test_evening_task_comes_anyway_if_intro_not_finished(tmp_path: Path) -> None:
    ctx = real_schedule(tmp_path)
    clock.freeze(at_kyiv(20, 0))
    harness, tg = BotHarness(ctx), fake(ctx)
    pid = await activate(harness, CHAT, "EVE002")
    jobs = Jobs(ctx)
    jobs.pause_seconds = 0
    clock.freeze(at_kyiv(20, 29))
    await jobs.send_due()
    assert (await get_session(ctx, pid, 1)).sent_at is None
    clock.freeze(at_kyiv(20, 30))
    await jobs.send_due()
    assert (await get_session(ctx, pid, 1)).sent_at is not None
    tg.clear()
    await finish_intro(harness)
    assert tg.texts(CHAT)[-1] == ctx.content.t("intro_read_started")
    await close_ctx(ctx)


async def test_late_join_starts_tomorrow(tmp_path: Path) -> None:
    ctx = real_schedule(tmp_path)
    clock.freeze(at_kyiv(23, 10))
    harness, tg = BotHarness(ctx), fake(ctx)
    await activate(harness, CHAT, "LATE01")
    tg.clear()
    await finish_intro(harness)
    when = ctx.content.t("intro_when_tomorrow", time="19:00")
    assert tg.texts(CHAT)[-1] == ctx.content.t("intro_read_late", when=when)
    await close_ctx(ctx)


async def test_evening_reminders_at_fixed_times_with_gap(tmp_path: Path) -> None:
    """Завдання о 20:05: о 21:00 нагадування ще зарано (менше години), о 23:00 — останнє,
    опівночі — лагідне «день зараховано як пропуск»."""
    ctx = real_schedule(tmp_path)
    clock.freeze(at_kyiv(20, 0))
    harness, tg = BotHarness(ctx), fake(ctx)
    pid = await activate(harness, CHAT, "EVE003")
    clock.freeze(at_kyiv(20, 5))
    await finish_intro(harness)
    jobs = Jobs(ctx)
    jobs.pause_seconds = 0
    tg.clear()
    clock.freeze(at_kyiv(21, 0))
    await jobs.auto_reminders()
    assert tg.texts(CHAT) == []
    clock.freeze(at_kyiv(23, 0))
    await jobs.auto_reminders()
    await jobs.auto_reminders()
    assert tg.texts(CHAT) == [ctx.content.t("auto_reminder_2")]
    tg.clear()
    clock.freeze(datetime(2026, 3, 3, 0, 1, tzinfo=ZoneInfo("Europe/Kyiv")).astimezone(UTC))
    await jobs.close_expired()
    await jobs.send_missed_notices()
    assert tg.texts(CHAT) == [ctx.content.t("day_missed", time="19:00")]
    assert (await get_session(ctx, pid, 1)).missed_at is not None
    await close_ctx(ctx)


async def test_regular_reminders_at_21_and_23(tmp_path: Path) -> None:
    ctx = real_schedule(tmp_path)
    clock.freeze(at_kyiv(12, 0))
    harness, tg = BotHarness(ctx), fake(ctx)
    await activate(harness, CHAT, "REG001")
    jobs = Jobs(ctx)
    jobs.pause_seconds = 0
    clock.freeze(at_kyiv(19, 0))
    await jobs.send_due()
    tg.clear()
    for hour, expected in ((20, []), (21, ["auto_reminder"]), (22, ["auto_reminder"]), (23, ["auto_reminder", "auto_reminder_2"])):
        clock.freeze(at_kyiv(hour, 0))
        await jobs.auto_reminders()
        assert tg.texts(CHAT) == [ctx.content.t(k) for k in expected], hour
    await close_ctx(ctx)


# --- ланцюжок ---------------------------------------------------------------


async def test_full_chain(harness: BotHarness, tg: FakeTelegram, ctx: AppContext) -> None:
    pid = await activate(harness, CHAT, "STEP01")
    grp = await group(ctx, pid)
    first = tg.sent(CHAT)[-1]
    assert first.parse_mode == ParseMode.HTML and "<b>" in first.text
    assert button_data(tg, CHAT) == ["intro:1"]

    for step in range(1, STEPS):
        tg.clear()
        await harness.press(CHAT, f"intro:{step}", message_id=500 + step)
        assert tg.texts(CHAT) == [step_text(ctx, grp, step + 1)]
        assert tg.sent(CHAT)[-1].parse_mode == ParseMode.HTML
        assert button_data(tg, CHAT) == [f"intro:{step + 1}"]
        removed = [c for c in tg.calls if isinstance(c, EditMessageReplyMarkup)]
        assert [(c.message_id, c.reply_markup) for c in removed] == [(500 + step, None)]
        assert (await participant(ctx, pid)).intro_step == step + 1

    tg.clear()
    await harness.press(CHAT, f"intro:{STEPS}")
    assert tg.texts(CHAT) == [ctx.content.t("intro_read", when=ctx.content.t("intro_when_tomorrow", time="16:00"))]
    assert (await participant(ctx, pid)).intro_read_at == clock.now()
    assert await event_types(ctx, pid) == ["intro_sent", "intro_step", "intro_step", "intro_step", "intro_read"]


async def test_both_groups_have_same_skeleton(tmp_path: Path) -> None:
    content = load_content(Path("content"))
    a, b = content.instructions.intro("A"), content.instructions.intro("B")
    assert len(a) == len(b) == STEPS
    assert [s.button for s in a] == [s.button for s in b]
    assert a[-1] == b[-1]  # останній крок (як позначати день) однаковий


async def test_double_press_sends_next_step_once(harness: BotHarness, tg: FakeTelegram, ctx: AppContext) -> None:
    pid = await activate(harness, CHAT, "STEP02")
    grp = await group(ctx, pid)
    tg.clear()
    await harness.press(CHAT, "intro:1")
    await harness.press(CHAT, "intro:1")
    assert tg.texts(CHAT) == [step_text(ctx, grp, 2)]
    assert tg.callback_answers()[-1].text == ctx.content.t("button_outdated")

    await harness.press(CHAT, "intro:4")
    await harness.press(CHAT, "intro:4")  # «Все зрозуміло» ще не досягнуто — неактуально
    assert tg.texts(CHAT) == [step_text(ctx, grp, 2)]
    assert (await participant(ctx, pid)).intro_read_at is None


async def test_old_button_after_finish_is_outdated(harness: BotHarness, tg: FakeTelegram, ctx: AppContext) -> None:
    pid = await activate(harness, CHAT, "STEP03")
    for step in range(1, STEPS + 1):
        await harness.press(CHAT, f"intro:{step}")
    tg.clear()
    for step in range(1, STEPS + 1):
        await harness.press(CHAT, f"intro:{step}")
    assert tg.texts(CHAT) == []
    assert (await event_types(ctx, pid)).count("intro_read") == 1


async def test_read_after_first_instruction_already_sent(
    harness: BotHarness, tg: FakeTelegram, ctx: AppContext
) -> None:
    pid = await activate(harness, CHAT, "STEP04")
    for step in range(1, STEPS):
        await harness.press(CHAT, f"intro:{step}")
    clock.freeze(datetime(2026, 3, 3, 14, 5, tzinfo=UTC))
    jobs = Jobs(ctx)
    jobs.pause_seconds = 0
    await jobs.send_due()
    assert (await get_session(ctx, pid, 1)).sent_at is not None
    tg.clear()
    await harness.press(CHAT, f"intro:{STEPS}")
    assert tg.texts(CHAT) == [ctx.content.t("intro_read_started")]


async def test_failed_step_can_be_requested_again(harness: BotHarness, tg: FakeTelegram, ctx: AppContext) -> None:
    pid = await activate(harness, CHAT, "STEP05")
    grp = await group(ctx, pid)
    ctx.sender.sleep = _no_sleep
    error = TelegramNetworkError(method=SendMessage(chat_id=CHAT, text="x"), message="down")
    tg.clear()
    # answerCallbackQuery проходить, а надсилання кроку 2 падає всі 4 спроби.
    original = tg.make_request

    async def flaky(bot, method, timeout=None):  # type: ignore[no-untyped-def]
        if isinstance(method, SendMessage) and flaky.failures < 4:
            flaky.failures += 1
            tg.calls.append(method)
            raise error
        return await original(bot, method, timeout)

    flaky.failures = 0  # type: ignore[attr-defined]
    tg.make_request = flaky  # type: ignore[method-assign]
    await harness.press(CHAT, "intro:1")
    assert (await participant(ctx, pid)).intro_step == 1
    # Кнопку під кроком 1 не прибрано — учасник натискає ще раз і отримує крок 2.
    assert not any(isinstance(c, EditMessageReplyMarkup) for c in tg.calls)
    tg.clear()
    await harness.press(CHAT, "intro:1")
    assert tg.texts(CHAT) == [step_text(ctx, grp, 2)]
    assert (await participant(ctx, pid)).intro_step == 2


async def test_withdrawn_participant_buttons_are_outdated(
    harness: BotHarness, tg: FakeTelegram, ctx: AppContext
) -> None:
    pid = await activate(harness, CHAT, "STEP06")
    async with ctx.db() as s, s.begin():
        found = await s.get(Participant, pid)
        assert found is not None
        found.status = Status.WITHDRAWN
    tg.clear()
    await harness.press(CHAT, "intro:1")
    assert tg.texts(CHAT) == []
    assert tg.callback_answers()[-1].text == ctx.content.t("button_outdated")


async def test_lost_intro_resent_starts_chain(harness: BotHarness, tg: FakeTelegram, ctx: AppContext) -> None:
    """Якщо перший крок не дійшов, його дошле планувальник — і ланцюжок працює далі."""
    tg.fail_next.append(RuntimeError("killed"))  # процес «помер» одразу після старту, до першого кроку
    try:
        await harness.text(CHAT, "STEP07")
    except RuntimeError:
        pass
    async with ctx.read() as s:
        pid = (await s.execute(select(Participant.id).where(Participant.code == "STEP07"))).scalar_one()
    assert (await participant(ctx, pid)).intro_step is None
    clock.advance(timedelta(minutes=3))
    jobs = Jobs(ctx)
    jobs.pause_seconds = 0
    await jobs.send_missing_intros()
    assert (await participant(ctx, pid)).intro_step == 1
    tg.clear()
    await harness.press(CHAT, "intro:1")
    assert tg.texts(CHAT) == [step_text(ctx, await group(ctx, pid), 2)]


# --- валідація контенту -------------------------------------------------------


def test_groups_must_have_same_number_of_steps(tmp_path: Path) -> None:
    folder = copy_content(tmp_path)
    patch_json(folder / "instructions.json", lambda d: d["B"]["intro"].pop())
    with pytest.raises(ContentError, match="однакову кількість кроків"):
        load_content(folder)


def test_intro_step_rejects_unknown_placeholder_and_bad_html(tmp_path: Path) -> None:
    folder = copy_content(tmp_path)
    patch_json(folder / "instructions.json", lambda d: d["A"]["intro"][0].update({"text": "Привіт {name}"}))
    with pytest.raises(ContentError, match="невідомі підстановки"):
        load_content(folder)
    patch_json(folder / "instructions.json", lambda d: d["A"]["intro"][0].update({"text": "<b>Привіт"}))
    with pytest.raises(ContentError, match="незакритий тег"):
        load_content(folder)
