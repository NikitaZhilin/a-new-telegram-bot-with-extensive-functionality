"""Тип времени прямо на шаге «Выберите время».

Найдено в бою 30.11.2026: на шаге «Выберите время» человек печатал «19.05»
вместо нажатия «✍️ Ввести время/фразу». Мастер это сообщение не ловил, его
забирал обработчик свободного текста и отвечал «Что сделать с этим текстом?».
Дальше «⏰ Напоминание» начинал всё заново — время спрашивалось по кругу,
а исходный текст напоминания терялся.
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from telegram import Chat, Message, Update, User
from telegram.ext import MessageHandler

from src.bot.handlers import reminders as reminder_handlers
from src.bot.handlers.reminders import reminder_create_conv
from src.bot.states import ReminderStates
from src.db.base import Base
from src.db.models import Reminder, User as DbUser

TZ = "Europe/Moscow"


@pytest.fixture
async def shared_db(monkeypatch):
    """Одна in-memory база и для теста, и для async_session_maker хендлеров."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(reminder_handlers, "async_session_maker", maker)
    yield maker
    await engine.dispose()


class _Message:
    def __init__(self, text):
        self.text = text
        self.chat_id = 1
        self.message_id = 10
        self.replies = []

    async def delete(self):
        pass

    async def reply_text(self, text, reply_markup=None, **kwargs):
        self.replies.append((text, reply_markup))
        return SimpleNamespace(chat_id=1, message_id=11)


class _Bot:
    def __init__(self):
        self.sent = []
        self.edits = []

    async def edit_message_text(self, chat_id=None, message_id=None, text=None, reply_markup=None, **kwargs):
        self.edits.append((text, reply_markup))

    async def send_message(self, chat_id=None, text=None, reply_markup=None, **kwargs):
        self.sent.append((text, reply_markup))
        return SimpleNamespace(chat_id=chat_id, message_id=12)


def _update(message):
    return SimpleNamespace(
        message=message,
        callback_query=None,
        effective_user=SimpleNamespace(id=69001, username="u", first_name="U", last_name=None),
        effective_chat=SimpleNamespace(id=1),
    )


def _context(**user_data):
    return SimpleNamespace(user_data=dict(user_data), bot=_Bot())


def _real_message_update(text: str) -> Update:
    """Настоящий Update: так проверяются фильтры MessageHandler."""
    return Update(
        update_id=1,
        message=Message(
            message_id=1,
            date=datetime.now(timezone.utc),
            chat=Chat(id=1, type="personal"),
            from_user=User(id=69001, first_name="U", is_bot=False),
            text=text,
        ),
    )


def test_time_step_handles_a_typed_time():
    """Напечатанное время должен забирать мастер, а не свободный текст."""
    handlers = reminder_create_conv.states[ReminderStates.WAIT_TIME]
    accepting = [
        handler
        for handler in handlers
        if isinstance(handler, MessageHandler) and handler.check_update(_real_message_update("19.05"))
    ]

    assert accepting, "время на шаге «Выберите время» уходит в обработчик свободного текста"


def test_time_prompt_says_typing_is_possible():
    """Подсказка на шаге времени говорит, что можно просто напечатать время."""
    prompt = reminder_handlers._time_prompt("📅 Сегодня")

    assert "19:05" in prompt and "напишите время" in prompt.lower()


@pytest.mark.asyncio
async def test_typed_time_is_saved_and_keeps_the_reminder_text(shared_db):
    """«19.05» на шаге времени создаёт напоминание на 19:05 и не ест текст."""
    async with shared_db() as session:
        session.add(DbUser(telegram_id=69001, timezone=TZ))
        await session.commit()

    tomorrow = (datetime.now(ZoneInfo(TZ)) + timedelta(days=1)).date()
    message = _Message("19.05")
    context = _context(
        user_timezone=TZ,
        reminder_text="позвонить маме",
        selected_date=tomorrow.isoformat(),
    )

    state = await reminder_handlers.reminder_save_time_from_text(_update(message), context)

    assert state == ReminderStates.WAIT_NOTIFY
    async with shared_db() as session:
        reminder = (await session.execute(select(Reminder))).scalar_one()

    assert reminder.text == "позвонить маме"
    remind_at = reminder.remind_at_utc
    if remind_at.tzinfo is None:
        remind_at = remind_at.replace(tzinfo=timezone.utc)
    local = remind_at.astimezone(ZoneInfo(TZ))
    assert (local.date(), local.hour, local.minute) == (tomorrow, 19, 5)


@pytest.mark.asyncio
async def test_unclear_input_keeps_the_time_step(shared_db):
    """Непонятный текст не выкидывает из мастера и не создаёт напоминание."""
    message = _Message("купить хлеб")
    tomorrow = (datetime.now(ZoneInfo(TZ)) + timedelta(days=1)).date()
    context = _context(
        user_timezone=TZ,
        reminder_text="позвонить маме",
        selected_date=tomorrow.isoformat(),
    )

    state = await reminder_handlers.reminder_save_time_from_text(_update(message), context)

    assert state == ReminderStates.WAIT_TIME
    assert any("Не понял время" in text for text, _ in message.replies)
    async with shared_db() as session:
        assert (await session.execute(select(Reminder))).scalars().all() == []
