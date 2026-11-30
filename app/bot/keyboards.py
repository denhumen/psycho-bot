"""Inline-клавіатури. Кожна callback_data самодостатня:
consent:yes|no, intro:{step}, day:{session_id}:{done|skip}, stop:yes|no."""

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.domain.content import Content


def _button(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def consent(content: Content) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [_button(content.t("btn_consent_yes"), "consent:yes")],
            [_button(content.t("btn_consent_no"), "consent:no")],
        ]
    )


def intro(label: str, step: int) -> InlineKeyboardMarkup:
    """Під кроком вступу: кнопка, що відкриває наступний крок (під останнім — «Все зрозуміло»)."""
    return InlineKeyboardMarkup(inline_keyboard=[[_button(label, f"intro:{step}")]])


def day_buttons(content: Content, session_id: int) -> InlineKeyboardMarkup:
    """Під щоденним повідомленням і нагадуваннями: «Сьогодні виконано» / «Сьогодні не планую»."""
    return InlineKeyboardMarkup(
        inline_keyboard=[[_button(label, f"day:{session_id}:{value}")] for value, label in content.checkin.day.choices()]
    )


def stop(content: Content) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [_button(content.t("btn_stop_yes"), "stop:yes")],
            [_button(content.t("btn_stop_no"), "stop:no")],
        ]
    )
