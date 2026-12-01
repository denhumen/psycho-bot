from datetime import UTC, datetime
from pathlib import Path

import pytest
from aiogram.types import Chat, Message, Update, User
from sqlalchemy import func, select

from app.clock import clock
from app.context import AppContext
from app.db.models import AllocationSlot, AllowedCode, Contact, Event, Participant, Status, StudySession
from app.domain.allocation import group_of
from tests.conftest import close_ctx, get_session, intro_step1, make_settings, open_ctx
from tests.fakes import BotHarness, FakeTelegram, fake

CHAT = 5001
OTHER_CHAT = 5002


async def participant_by_code(ctx: AppContext, code: str) -> Participant | None:
    async with ctx.read() as s:
        return (await s.execute(select(Participant).where(Participant.code == code))).scalar_one_or_none()


async def intro_any_group(ctx: AppContext) -> set[str]:
    return {intro_step1(ctx, g) for g in ("A", "B")}


async def count(ctx: AppContext, model: type) -> int:
    async with ctx.read() as s:
        return (await s.execute(select(func.count()).select_from(model))).scalar_one()


async def test_start_without_code_asks_for_code(harness: BotHarness, tg: FakeTelegram, ctx: AppContext) -> None:
    await harness.text(CHAT, "/start")
    assert tg.texts(CHAT) == [ctx.content.t("welcome_ask_code")]


async def test_code_is_normalized_and_participation_starts(
    harness: BotHarness, tg: FakeTelegram, ctx: AppContext
) -> None:
    """Згоду дають до бота, тож окремого повідомлення зі згодою немає: код одразу стартує участь."""
    await harness.text(CHAT, "  abc-123 ")
    participant = await participant_by_code(ctx, "ABC-123")
    assert participant is not None and participant.status == Status.ACTIVE
    [text] = tg.texts(CHAT)
    assert text in await intro_any_group(ctx)
    buttons = [b.callback_data for row in tg.last_markup(CHAT).inline_keyboard for b in row]
    assert buttons == ["intro:1"]
    async with ctx.read() as s:
        contact = await s.get(Contact, participant.id)
    assert contact is not None and contact.chat_id == CHAT


async def test_cyrillic_code(harness: BotHarness, ctx: AppContext) -> None:
    await harness.text(CHAT, "код_їжак1")
    assert await participant_by_code(ctx, "КОД_ЇЖАК1") is not None


async def test_invalid_format(harness: BotHarness, tg: FakeTelegram, ctx: AppContext) -> None:
    await harness.text(CHAT, "ab")
    await harness.text(CHAT, "з пробілом")
    assert tg.texts(CHAT) == [ctx.content.t("code_invalid_format")] * 2
    assert await count(ctx, Participant) == 0


async def test_deep_link(harness: BotHarness, tg: FakeTelegram, ctx: AppContext) -> None:
    await harness.text(CHAT, "/start DEEP42")
    participant = await participant_by_code(ctx, "DEEP42")
    assert participant is not None and participant.status == Status.ACTIVE
    assert len(tg.texts(CHAT)) == 1 and tg.texts(CHAT)[0] in await intro_any_group(ctx)


async def test_whitelist(tmp_path: Path) -> None:
    ctx = open_ctx(make_settings(tmp_path, code_validation="whitelist"))
    harness, tg = BotHarness(ctx), fake(ctx)
    async with ctx.db() as s, s.begin():
        s.add(AllowedCode(code="ALLOWED1"))
    await harness.text(CHAT, "UNKNOWN1")
    assert tg.texts(CHAT) == [ctx.content.t("code_not_found")]
    assert "@support_test" in tg.texts(CHAT)[0]
    await harness.text(CHAT, "allowed1")
    assert await participant_by_code(ctx, "ALLOWED1") is not None
    await close_ctx(ctx)


async def test_code_conflict(harness: BotHarness, tg: FakeTelegram, ctx: AppContext) -> None:
    await harness.text(CHAT, "TAKEN1")
    await harness.text(OTHER_CHAT, "taken1")
    assert tg.texts(OTHER_CHAT) == [ctx.content.t("code_conflict")]
    assert await count(ctx, Participant) == 1
    async with ctx.read() as s:
        events = (await s.execute(select(Event).where(Event.type == "code_conflict"))).scalars().all()
        owner = await participant_by_code(ctx, "TAKEN1")
    assert len(events) == 1
    assert owner is not None and events[0].participant_id == owner.id
    assert events[0].payload == {"code": "TAKEN1"}


async def test_repeated_start_shows_current_step(harness: BotHarness, tg: FakeTelegram, ctx: AppContext) -> None:
    await harness.text(CHAT, "REPEAT1")
    tg.clear()
    await harness.text(CHAT, "/start")
    await harness.text(CHAT, "/start OTHERCODE")
    # Двічі показано, що далі; нового учасника не створено.
    assert tg.texts(CHAT) == [ctx.content.t("status_waiting", date="03.03.2026", time="16:00")] * 2
    assert await count(ctx, Participant) == 1


async def test_full_registration_flow(harness: BotHarness, tg: FakeTelegram, ctx: AppContext) -> None:
    await harness.text(CHAT, "FLOW01")
    participant = await participant_by_code(ctx, "FLOW01")
    assert participant is not None and participant.status == Status.ACTIVE
    # consented_at — момент старту: згоду учасник дав до бота.
    assert participant.consented_at == clock.now() and participant.randomized_at == clock.now()
    async with ctx.read() as s:
        group = await group_of(s, participant.id)
    assert group is not None
    # Після коду — лише перший крок вступу своєї групи, нічого більше.
    assert tg.texts(CHAT) == [intro_step1(ctx, group)]
    assert participant.intro_sent_at == clock.now() and participant.intro_step == 1
    # 02.03 10:00 за Києвом, SAME_DAY_CUTOFF=00:00 у тестах → перше щоденне повідомлення 03.03 о 16:00.
    first = await get_session(ctx, participant.id, 1)
    assert first.scheduled_for == datetime(2026, 3, 3, 14, 0, tzinfo=UTC)


async def add_participant(ctx: AppContext, code: str, status: str) -> None:
    async with ctx.db() as s, s.begin():
        participant = Participant(code=code, status=status)
        s.add(participant)
        await s.flush()
        s.add(Contact(participant_id=participant.id, chat_id=CHAT))


@pytest.mark.parametrize("status", [Status.REGISTERED, Status.CONSENTED])
async def test_not_started_participant_starts_on_next_message(
    harness: BotHarness, tg: FakeTelegram, ctx: AppContext, status: str
) -> None:
    """Код прийнято, але участь не стартувала (процес упав між кроками або стара версія зі згодою):
    будь-яке наступне повідомлення стартує участь."""
    await add_participant(ctx, "OLD001", status)
    await harness.text(CHAT, "привіт")
    found = await participant_by_code(ctx, "OLD001")
    assert found is not None and found.status == Status.ACTIVE
    assert len(tg.texts(CHAT)) == 1 and tg.texts(CHAT)[0] in await intro_any_group(ctx)


async def test_old_consent_buttons_are_outdated(harness: BotHarness, tg: FakeTelegram, ctx: AppContext) -> None:
    """Кнопки «Погоджуюсь» / «Не погоджуюсь» зі старих повідомлень нічого не змінюють."""
    await harness.text(CHAT, "NOPE01")
    tg.clear()
    for data in ("consent:yes", "consent:no", "ready"):
        await harness.press(CHAT, data)
    assert tg.texts(CHAT) == []
    assert [a.text for a in tg.callback_answers()] == [ctx.content.t("button_outdated")] * 3
    participant = await participant_by_code(ctx, "NOPE01")
    assert participant is not None and participant.status == Status.ACTIVE


async def test_legacy_declined_participant_sees_status(harness: BotHarness, tg: FakeTelegram, ctx: AppContext) -> None:
    await add_participant(ctx, "DECL01", Status.DECLINED)
    await harness.text(CHAT, "/start")
    assert tg.texts(CHAT) == [ctx.content.t("status_declined")]


async def test_code_twice_starts_once(harness: BotHarness, tg: FakeTelegram, ctx: AppContext) -> None:
    await harness.text(CHAT, "/start TWICE1")
    await harness.text(CHAT, "/start TWICE1")
    texts = tg.texts(CHAT)
    assert texts[0] in await intro_any_group(ctx)
    assert texts[1:] == [ctx.content.t("status_waiting", date="03.03.2026", time="16:00")]
    async with ctx.read() as s:
        assigned = (
            await s.execute(select(func.count()).select_from(AllocationSlot).where(AllocationSlot.participant_id.is_not(None)))
        ).scalar_one()
        statuses = (await s.execute(select(Event.payload).where(Event.type == "status_changed"))).scalars().all()
    assert assigned == 1
    assert statuses == [{"old": "registered", "new": "consented"}, {"old": "consented", "new": "active"}]


async def test_redelivered_update_is_ignored(harness: BotHarness, tg: FakeTelegram, ctx: AppContext) -> None:
    update = Update(
        update_id=999_001,
        message=Message(
            message_id=1,
            date=clock.now(),
            chat=Chat(id=CHAT, type="private"),
            from_user=User(id=CHAT, is_bot=False, first_name="T"),
            text="REDELIVER",
        ),
    )
    await harness.feed(update)
    # «Рестарт»: новий процес на тій самій БД, Telegram повертає той самий апдейт.
    restarted = open_ctx(ctx.settings)
    await BotHarness(restarted).feed(update)
    assert fake(restarted).texts() == []
    assert len(tg.texts(CHAT)) == 1 and tg.texts(CHAT)[0] in await intro_any_group(ctx)
    assert await count(ctx, Participant) == 1
    await close_ctx(restarted)


async def test_update_interrupted_mid_handler_is_processed_again(
    harness: BotHarness, tg: FakeTelegram, ctx: AppContext
) -> None:
    update = Update(
        update_id=999_002,
        message=Message(
            message_id=1,
            date=clock.now(),
            chat=Chat(id=CHAT, type="private"),
            from_user=User(id=CHAT, is_bot=False, first_name="T"),
            text="CRASH1",
        ),
    )
    # Процес «помер» під час надсилання першого кроку: виняток посеред хендлера.
    tg.fail_next.append(RuntimeError("process killed"))
    try:
        await harness.feed(update)
    except RuntimeError:
        pass
    restarted = open_ctx(ctx.settings)
    tg2 = fake(restarted)
    await BotHarness(restarted).feed(update)
    # Реєстрація і старт уже зафіксовані до падіння — повтор не дублює їх: текст від учасника лише підтверджується.
    participant = await participant_by_code(restarted, "CRASH1")
    assert participant is not None and participant.status == Status.ACTIVE
    assert participant.intro_sent_at is None
    assert tg2.texts(CHAT) == [restarted.content.t("free_text_ack_active")]
    async with restarted.read() as s:
        assert (await s.execute(select(func.count()).select_from(StudySession))).scalar_one() == 7
    # Перший крок, що не дійшов, дошле планувальник (див. test_scheduler).
    await close_ctx(restarted)


async def test_group_chats_are_ignored(harness: BotHarness, tg: FakeTelegram, ctx: AppContext) -> None:
    await harness.text(-100500, "GROUPCODE", chat_type="supergroup")
    assert tg.calls == []
    assert await count(ctx, Participant) == 0


async def test_media_from_unregistered(harness: BotHarness, tg: FakeTelegram, ctx: AppContext) -> None:
    await harness.photo(CHAT)
    assert tg.texts(CHAT) == [ctx.content.t("not_registered")]


async def test_started_message_is_same_for_both_groups(tmp_path: Path) -> None:
    """Інваріант 6: тексти реєстрації не залежать від групи."""
    ctx = open_ctx(make_settings(tmp_path))
    harness, tg = BotHarness(ctx), fake(ctx)
    for i in range(8):
        await harness.text(6000 + i, f"SAME{i:02d}")
    async with ctx.read() as s:
        groups = set((await s.execute(select(AllocationSlot.group).where(AllocationSlot.participant_id.is_not(None)))).scalars())
    assert groups == {"A", "B"}
    # Однакове все, крім останнього повідомлення — розгорнутої інструкції своєї групи.
    sequences = {tuple(tg.texts(6000 + i)[:-1]) for i in range(8)}
    assert len(sequences) == 1
    intros = {tg.texts(6000 + i)[-1] for i in range(8)}
    assert intros == {intro_step1(ctx, "A"), intro_step1(ctx, "B")}
    await close_ctx(ctx)


def test_clock_is_frozen() -> None:
    assert clock.now() == datetime(2026, 3, 2, 8, 0, tzinfo=UTC)
