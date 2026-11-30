"""Публічна сторінка /join: видає унікальний код і веде учасника в анкету, а з анкети — у бота.

/join      — код (новий або збережений у cookie) і кнопка на анкету з уже вписаним кодом;
/join/bot  — посилання з тексту підтвердження Google Form: перекидає в бота з кодом (deep link).
"""

from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse, Response

from app.admin.auth import get_ctx
from app.admin.web import templates
from app.context import AppContext
from app.domain.codes import is_issued, issue_code

router = APIRouter()

JOIN_COOKIE = "study_join"
JOIN_COOKIE_MAX_AGE = 90 * 24 * 3600
# Сторінки з особистим кодом не кешуються і не індексуються.
NO_STORE = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"}


def _enabled(ctx: AppContext) -> None:
    if not ctx.settings.join_form_url_template:
        raise HTTPException(status_code=404)


async def _saved_code(request: Request, ctx: AppContext) -> str | None:
    code = request.cookies.get(JOIN_COOKIE, "")
    if not ctx.settings.code_pattern.match(code):
        return None
    async with ctx.read() as session:
        return code if await is_issued(session, code) else None


async def _bot_url(ctx: AppContext, code: str | None = None) -> str:
    me = await ctx.sender.bot.me()  # aiogram кешує відповідь getMe
    return f"https://t.me/{me.username}" + (f"?start={quote(code, safe='')}" if code else "")


@router.get("/join")
async def join(request: Request) -> Response:
    ctx = get_ctx(request)
    _enabled(ctx)
    code = await _saved_code(request, ctx)
    if code is None:
        async with ctx.db() as session, session.begin():
            code = await issue_code(session, ctx.settings)
    form_url = ctx.settings.join_form_url_template.replace("{code}", quote(code, safe=""))
    response = templates.TemplateResponse(
        request, "join.html", {"content": ctx.content, "code": code, "form_url": form_url}, headers=NO_STORE
    )
    response.set_cookie(
        JOIN_COOKIE,
        code,
        max_age=JOIN_COOKIE_MAX_AGE,
        httponly=True,
        secure=ctx.settings.cookie_secure,
        samesite="lax",
    )
    return response


@router.get("/join/bot")
async def join_bot(request: Request) -> Response:
    ctx = get_ctx(request)
    _enabled(ctx)
    code = await _saved_code(request, ctx)
    if code is not None:
        return RedirectResponse(await _bot_url(ctx, code), status_code=303, headers=NO_STORE)
    # Інший браузер чи пристрій: коду немає — учасник надішле його боту сам.
    return templates.TemplateResponse(
        request, "join_bot.html", {"content": ctx.content, "bot_url": await _bot_url(ctx)}, headers=NO_STORE
    )
