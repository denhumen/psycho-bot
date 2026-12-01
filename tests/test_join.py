import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.context import AppContext
from app.db.models import AllowedCode, Participant, Status
from app.domain import codes
from app.domain.codes import JOIN_ALPHABET, JOIN_ISSUER, issue_code
from app.join import JOIN_COOKIE
from tests.admin_helpers import admin_client
from tests.conftest import close_ctx, make_settings, open_ctx
from tests.fakes import BotHarness, fake

FORM = "https://docs.google.com/forms/d/e/FORM/viewform?usp=pp_url&entry.111={code}"
CODE_IN_PAGE = re.compile(r'id="code">([^<]+)</b>')


def page_code(html: str) -> str:
    match = CODE_IN_PAGE.search(html)
    assert match, "на сторінці немає коду"
    return match.group(1)


def issued_rows(client: TestClient) -> list[AllowedCode]:
    ctx: AppContext = client.app.state.ctx  # type: ignore[attr-defined]
    return client.portal.call(_issued_rows, ctx)  # type: ignore[union-attr]


async def _issued_rows(ctx: AppContext) -> list[AllowedCode]:
    async with ctx.read() as s:
        return list((await s.execute(select(AllowedCode).where(AllowedCode.uploaded_by == JOIN_ISSUER))).scalars())


def test_join_disabled_without_form_url(tmp_path: Path) -> None:
    with admin_client(make_settings(tmp_path)) as (client, _):
        assert client.get("/join").status_code == 404
        assert client.get("/join/bot").status_code == 404


def test_join_issues_code_and_prefills_form(tmp_path: Path) -> None:
    with admin_client(make_settings(tmp_path, join_form_url_template=FORM)) as (client, _):
        response = client.get("/join")
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        code = page_code(response.text)
        assert len(code) == 6 and set(code) <= set(JOIN_ALPHABET)
        assert f"entry.111={code}" in response.text
        assert "&lt;" not in response.text  # розмітка текстів не екранується в сирий HTML
        assert "<b>уже вписано</b>" in response.text
        assert client.cookies.get(JOIN_COOKIE) == code
        assert [row.code for row in issued_rows(client)] == [code]


def test_join_again_keeps_the_same_code(tmp_path: Path) -> None:
    with admin_client(make_settings(tmp_path, join_form_url_template=FORM)) as (client, _):
        first = page_code(client.get("/join").text)
        second = page_code(client.get("/join").text)
        assert first == second
        assert len(issued_rows(client)) == 1


def test_every_visitor_gets_own_code(tmp_path: Path) -> None:
    with admin_client(make_settings(tmp_path, join_form_url_template=FORM)) as (client, _):
        seen = []
        for _ in range(30):
            client.cookies.clear()  # новий відвідувач
            seen.append(page_code(client.get("/join").text))
        assert len(set(seen)) == 30
        assert len(issued_rows(client)) == 30


def test_join_bot_redirects_with_saved_code(tmp_path: Path) -> None:
    with admin_client(make_settings(tmp_path, join_form_url_template=FORM)) as (client, _):
        code = page_code(client.get("/join").text)
        response = client.get("/join/bot")
        assert response.status_code == 303
        assert response.headers["location"] == f"https://t.me/study_test_bot?start={code}"


def test_join_bot_without_cookie_explains_what_to_do(tmp_path: Path) -> None:
    with admin_client(make_settings(tmp_path, join_form_url_template=FORM)) as (client, _):
        response = client.get("/join/bot")
        assert response.status_code == 200
        assert 'href="https://t.me/study_test_bot"' in response.text
        content = client.app.state.ctx.content  # type: ignore[attr-defined]
        assert content.t("btn_join_bot") in response.text


def test_forged_cookie_is_not_trusted(tmp_path: Path) -> None:
    with admin_client(make_settings(tmp_path, join_form_url_template=FORM)) as (client, _):
        client.cookies.set(JOIN_COOKIE, "FAKE99")
        assert client.get("/join/bot").status_code == 200  # не редирект з чужим кодом
        assert page_code(client.get("/join").text) != "FAKE99"


async def test_issue_code_skips_taken_codes(ctx: AppContext, monkeypatch: pytest.MonkeyPatch) -> None:
    async with ctx.db() as s, s.begin():
        s.add(AllowedCode(code="AAAAAA", uploaded_by="owner"))
        s.add(Participant(code="CCCCCC", status=Status.REGISTERED))
    candidates = iter(["AAAAAA", "CCCCCC", "DDDDDD"])
    monkeypatch.setattr(codes, "generate_code", lambda: next(candidates))
    async with ctx.db() as s, s.begin():
        assert await issue_code(s, ctx.settings) == "DDDDDD"


async def test_issued_code_is_accepted_in_whitelist_mode(tmp_path: Path) -> None:
    ctx = open_ctx(make_settings(tmp_path, code_validation="whitelist", join_form_url_template=FORM))
    async with ctx.db() as s, s.begin():
        code = await issue_code(s, ctx.settings)
    # Так бот отримує код з /join/bot: deep link t.me/<bot>?start=<код>.
    await BotHarness(ctx).text(7001, f"/start {code}")
    async with ctx.read() as s:
        participant = (await s.execute(select(Participant).where(Participant.code == code))).scalar_one()
    assert participant.status == Status.ACTIVE
    assert fake(ctx).last_markup(7001).inline_keyboard[0][0].callback_data == "intro:1"
    await close_ctx(ctx)
