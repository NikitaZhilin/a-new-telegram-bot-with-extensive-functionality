"""
Reminders handlers.

Creation with date/time selection (presets + inline calendar + custom time).
View, edit, toggle status, repeat settings.
"""

import logging
import re
from datetime import date, datetime, timezone, timedelta
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ConversationHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from src.bot.keyboards import (
    get_reminders_list_keyboard,
    get_reminder_view_keyboard,
    get_reminder_date_keyboard,
    get_reminder_time_keyboard,
    get_reminder_confirm_keyboard,
    get_reminder_notify_offsets_keyboard,
    get_reminder_repeat_keyboard,
    get_reminder_edit_keyboard,
    get_reminder_edit_repeat_keyboard,
    get_driver_reminder_repeat_keyboard,
    get_back_home_inline_keyboard,
    get_cancel_keyboard,
    get_cancel_inline_keyboard,
)
from src.bot.states import ReminderStates
from src.config import settings
from src.db.session import async_session_maker
from src.services.driver_service import DriverService
from src.services.list_service import ListService
from src.services.note_service import NoteService
from src.services.reminder_service import ReminderService
from src.repositories.user_repo import UserRepository
from src.db.models import ReminderNotificationStatus, ReminderStatus, RepeatRule
from src.utils.date_parser import extract_reminder_datetime, parse_datetime, parse_time_fragment
from src.utils.labels import reminder_status_label, repeat_rule_label
from src.bot.handlers.conversation_exit import (
    TEXT_INPUT,
    WIZARD_TIMEOUT_SECONDS,
    exit_fallbacks,
    leave_wizard_fallbacks,
)

logger = logging.getLogger(__name__)

ITEMS_PER_PAGE = 20


def _clear_linked_reminder_context(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Remove domain links from reminder creation context."""
    for key in (
        "linked_list_id",
        "linked_list_title",
        "linked_note_id",
        "linked_note_title",
        "reminder_source_module",
        "driver_reminder_template",
    ):
        context.user_data.pop(key, None)


async def _delete_user_message(update: Update) -> None:
    """Best-effort cleanup for text inputs in reminder edit flows."""
    if not update.message:
        return
    try:
        await update.message.delete()
    except Exception:
        logger.debug("Could not delete reminder user input", exc_info=True)


def _remember_reminder_message(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    message_id: int,
) -> None:
    """Remember a reminder message that can be edited after text input."""
    context.user_data["reminder_wizard_chat_id"] = chat_id
    context.user_data["reminder_wizard_message_id"] = message_id


async def _show_reminder_message(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    text: str,
    reply_markup,
) -> None:
    """Edit the current reminder message when possible, otherwise send a new one."""
    query = update.callback_query
    if query and query.message:
        await query.edit_message_text(text, reply_markup=reply_markup)
        _remember_reminder_message(context, query.message.chat_id, query.message.message_id)
        return

    chat_id = context.user_data.get("reminder_wizard_chat_id")
    message_id = context.user_data.get("reminder_wizard_message_id")
    if chat_id and message_id:
        try:
            await context.bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=text,
                reply_markup=reply_markup,
            )
            return
        except Exception:
            logger.debug("Could not edit reminder message", exc_info=True)

    if update.effective_chat:
        message = await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=text,
            reply_markup=reply_markup,
        )
        _remember_reminder_message(context, message.chat_id, message.message_id)


async def _get_app_user_id(update: Update, session) -> int:
    """Return internal user ID, creating the user for direct deep-link flows."""
    user_repo = UserRepository(session)
    telegram_user = update.effective_user
    user = await user_repo.get_or_create(
        telegram_id=telegram_user.id,
        username=telegram_user.username,
        first_name=telegram_user.first_name,
        last_name=telegram_user.last_name,
    )
    await session.commit()
    return user.id


async def _get_user_timezone(update: Update, session) -> str:
    """Return user's timezone or the configured default."""
    user_repo = UserRepository(session)
    telegram_user = update.effective_user
    user = await user_repo.get_or_create(
        telegram_id=telegram_user.id,
        username=telegram_user.username,
        first_name=telegram_user.first_name,
        last_name=telegram_user.last_name,
    )
    if not user or not user.timezone:
        await session.commit()
        return settings.TIMEZONE_DEFAULT
    if user.timezone == "UTC" and settings.TIMEZONE_DEFAULT != "UTC":
        user.timezone = settings.TIMEZONE_DEFAULT
        await session.commit()
        return settings.TIMEZONE_DEFAULT
    await session.commit()
    return user.timezone


def _context_timezone(context: ContextTypes.DEFAULT_TYPE) -> str:
    """Get timezone remembered for the current reminder flow."""
    return context.user_data.get("user_timezone", settings.TIMEZONE_DEFAULT)


def _build_driver_reminder_template_text(template_key: str, reminder_text: str) -> str:
    """Build a ready-made driver reminder setup screen."""
    lines = [
        "⏰ Авто-напоминание готово",
        "",
        f"📝 {reminder_text}",
    ]
    if template_key == "tire_pressure":
        lines.extend([
            "",
            "Ориентиры по давлению:",
            "• легковые авто обычно: 2.2-2.4 бар",
            "• при полной загрузке часто добавляют около 0.2 бар",
            "• точные значения смотрите на табличке в проеме двери, лючке бака или в инструкции к авто",
        ])
    lines.extend(["", "Выберите периодичность:"])
    return "\n".join(lines)


def _driver_reminder_journal_title(template_key: str) -> str:
    """Return journal title for driver reminder templates."""
    return {
        "oil": "Напоминание о замене масла настроено",
        "fluids": "Напоминание о проверке жидкостей настроено",
        "wash": "Напоминание о мойке настроено",
        "tire_pressure": "Напоминание о давлении шин настроено",
        "service": "Напоминание о ТО настроено",
    }.get(template_key, "Авто-напоминание настроено")


def _selected_date(context: ContextTypes.DEFAULT_TYPE, tz_name: str) -> date:
    """Get selected local date for time-only input."""
    selected = context.user_data.get("selected_date")
    if selected:
        return datetime.fromisoformat(selected).date()
    return datetime.now(ZoneInfo(tz_name)).date()


def _parse_time_on_date(value: str, selected_date: date, tz_name: str) -> datetime:
    """Parse a compact time input and return UTC datetime."""
    hour, minute = parse_time_fragment(value)

    local_dt = datetime(
        selected_date.year,
        selected_date.month,
        selected_date.day,
        hour,
        minute,
        tzinfo=ZoneInfo(tz_name),
    )
    return local_dt.astimezone(timezone.utc)


def _parse_flexible_datetime(value: str, context: ContextTypes.DEFAULT_TYPE) -> datetime:
    """Parse reminder time from natural text or compact time input."""
    tz_name = _context_timezone(context)
    selected_date = _selected_date(context, tz_name)

    try:
        return _parse_time_on_date(value, selected_date, tz_name)
    except ValueError:
        parsed = parse_datetime(value, tz_name)
        return parsed.astimezone(timezone.utc)


def _roll_forward_if_needed(remind_at_utc: datetime, context: ContextTypes.DEFAULT_TYPE) -> datetime:
    """Move time-only driver reminders to the next future occurrence."""
    if not context.user_data.get("reminder_time_rollover_if_past"):
        return remind_at_utc

    now = datetime.now(timezone.utc)
    while remind_at_utc <= now:
        remind_at_utc += timedelta(days=1)
    return remind_at_utc


MEDICATION_WORDS = re.compile(
    r"таблет|капсул|витамин|лекарств|препарат|\bмг\b|капл|укол|инъекц|сироп|антибиот", re.IGNORECASE
)

PAST_TIME_TEXT = "⏳ Это время уже прошло. Выберите другое время или другую дату."

# Shown at the "Выберите время" step: typing the time works as well as the buttons.
TIME_INPUT_HINT = "⌨️ Например: 19:05, 10, вечером."


def _time_prompt(title: str) -> str:
    """«Выберите время» step that also accepts a typed time."""
    return f"{title}\n\nНапишите время или выберите кнопку ниже.\n{TIME_INPUT_HINT}"


def _is_in_past(remind_at_utc: datetime) -> bool:
    """A reminder in the past would be sent the same minute without warning."""
    if remind_at_utc.tzinfo is None:
        remind_at_utc = remind_at_utc.replace(tzinfo=timezone.utc)
    return remind_at_utc <= datetime.now(timezone.utc) - timedelta(minutes=1)


def _parse_date_only(value: str, context: ContextTypes.DEFAULT_TYPE) -> date:
    """Parse a date without requiring a year."""
    tz_name = _context_timezone(context)
    raw = value.strip()
    today = datetime.now(ZoneInfo(tz_name)).date()

    match = re.fullmatch(r"(\d{1,2})[.\-/](\d{1,2})(?:[.\-/](\d{2,4}))?", raw)
    if match:
        day = int(match.group(1))
        month = int(match.group(2))
        year = int(match.group(3)) if match.group(3) else today.year
        if year < 100:
            year += 2000
        parsed_date = date(year, month, day)
        if parsed_date < today and not match.group(3):
            parsed_date = date(year + 1, month, day)
        return parsed_date

    return parse_datetime(raw, tz_name).date()


def _looks_like_full_datetime(value: str) -> bool:
    """Detect inputs that include both date intent and time intent."""
    raw = value.strip().lower().replace("ё", "е")
    if "через" in raw or "спустя" in raw:
        return True
    time_words = (
        "утро",
        "утром",
        "день",
        "днем",
        "днём",
        "обед",
        "обедом",
        "вечер",
        "вечером",
        "ночь",
        "ночью",
        "полдень",
        "полночь",
    )
    has_named_day = any(word in raw for word in ("сегодня", "завтра", "послезавтра"))
    has_time_word = any(word in raw for word in time_words)
    if has_named_day and (re.search(r"\d", raw) or has_time_word):
        return True
    if re.search(r"\d{1,2}[.\-/]\d{1,2}(?:[.\-/]\d{2,4})?\s+\d{1,2}", raw):
        return True
    if re.search(r"\d{1,2}[.\-/]\d{1,2}(?:[.\-/]\d{2,4})?\s+(?:утром|днем|вечером|ночью|полдень|полночь)", raw):
        return True
    month_names = (
        "январ", "феврал", "март", "апрел", "мая", "май", "июн",
        "июл", "август", "сентябр", "октябр", "ноябр", "декабр",
    )
    if any(month in raw for month in month_names):
        if has_time_word:
            return True
        if re.search(r"\b\d{1,2}\s+[а-я]+\s+(?:\d{4}\s+)?(?:в\s+)?\d{1,2}(?::|\.|,|\s|$)\d{0,2}\b", raw):
            return True
    if re.search(r"\d{1,2}[:.,]\d{1,2}", raw):
        return True
    return False


def _format_remind_at(context: ContextTypes.DEFAULT_TYPE, remind_at_utc: datetime) -> str:
    """Format reminder time in the user's timezone."""
    tz_name = _context_timezone(context)
    local_dt = remind_at_utc.astimezone(ZoneInfo(tz_name))
    return f"{local_dt.strftime('%d.%m.%Y %H:%M')} ({tz_name})"


def _normalize_notify_offsets(values) -> list[int]:
    """Normalize notification offsets and always include the final delivery."""
    offsets: set[int] = {0}
    for value in values or []:
        offset = int(value)
        if offset < 0:
            raise ValueError("Notification offset must be non-negative")
        offsets.add(offset)
    return sorted(offsets, reverse=True)


def _parse_notify_offsets_callback(data: str) -> list[int]:
    """Parse rem_notify callback payload into minute offsets."""
    payload = data.split(":", 1)[1] if ":" in data else "0"
    if not payload:
        return [0]
    return _normalize_notify_offsets(
        int(part)
        for part in payload.split(",")
        if part.strip()
    )


def _notify_offset_label(offset: int) -> str:
    """Human label for one notification offset."""
    labels = {
        0: "в выбранное время",
        30: "за 30 минут",
        60: "за 1 час",
        120: "за 2 часа",
        1440: "за сутки",
    }
    if offset in labels:
        return labels[offset]
    if offset % 1440 == 0:
        days = offset // 1440
        return f"за {days} дн."
    if offset % 60 == 0:
        hours = offset // 60
        return f"за {hours} ч."
    return f"за {offset} мин."


def _format_notify_offsets(offsets: list[int]) -> str:
    """Format selected notification offsets for user-facing text."""
    normalized = _normalize_notify_offsets(offsets)
    return ", ".join(_notify_offset_label(offset) for offset in normalized)


def _context_notify_offsets(context: ContextTypes.DEFAULT_TYPE) -> list[int]:
    """Return selected notification offsets from FSM context."""
    return _normalize_notify_offsets(context.user_data.get("notify_offsets_minutes") or [0])


def _build_notification_plan_text(
    context: ContextTypes.DEFAULT_TYPE,
    remind_at: datetime,
) -> str:
    """Card shown right after the reminder was saved."""
    repeat_rule = context.user_data.get("repeat_rule", RepeatRule.NONE)
    linked_list_title = context.user_data.get("linked_list_title")
    linked_note_title = context.user_data.get("linked_note_title")
    text = context.user_data.get("reminder_text", "")
    list_line = f"📋 Список: {linked_list_title}\n" if linked_list_title else ""
    note_line = f"📝 Заметка: {linked_note_title}\n" if linked_note_title else ""
    return (
        "✅ Напоминание сохранено\n\n"
        f"📝 {text[:100]}{'...' if len(text) > 100 else ''}\n"
        f"{list_line}"
        f"{note_line}"
        f"⏰ {_format_remind_at(context, remind_at)}\n"
        f"🔁 Повтор: {repeat_rule_label(repeat_rule)}\n"
        f"🔔 {_format_notify_offsets(_context_notify_offsets(context))}\n\n"
        "Можно уведомить заранее или настроить повтор. Если всё устраивает — нажмите «Готово»."
        + (
            "\n\n💡 Такое напоминание вы создаёте уже не первый раз — поставьте повтор, "
            "и бот будет напоминать сам."
            if context.user_data.get("suggest_repeat") and repeat_rule == RepeatRule.NONE
            else ""
        )
        + (
            "\n\n💡 Похоже на приём лекарства. В разделе «💊 Лекарства» напоминание приходит "
            "с кнопками «Принял / Пропустил» и ведётся учёт приёма."
            if not context.user_data.get("reminder_source_module") and MEDICATION_WORDS.search(text)
            else ""
        )
    )


async def _show_notification_plan_step(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> int:
    """Save the reminder as soon as its time is known, then offer fine-tuning.

    People often left at the "notify in advance?" step (they believed the
    reminder was already set) and the reminder was lost. Now it is saved here
    with the default plan; the notification and repeat buttons only adjust it.
    """
    remind_at_str = context.user_data.get("remind_at_utc")
    if not remind_at_str:
        await _show_reminder_message(
            update,
            context,
            "❌ Не указано время напоминания.",
            get_back_home_inline_keyboard("reminders_list"),
        )
        context.user_data.clear()
        return ConversationHandler.END

    reminder = await _save_reminder_from_context(update, context)
    if reminder is None:
        return ConversationHandler.END

    remind_at = datetime.fromisoformat(remind_at_str)
    repeat_rule = context.user_data.get("repeat_rule", RepeatRule.NONE)
    repeat_value = repeat_rule.value if hasattr(repeat_rule, "value") else str(repeat_rule)
    await _show_reminder_message(
        update,
        context,
        _build_notification_plan_text(context, remind_at),
        get_reminder_notify_offsets_keyboard(repeat_value, saved=True),
    )
    return ReminderStates.WAIT_NOTIFY


async def reminders_list_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Show reminders list."""
    query = update.callback_query if update.callback_query else None
    if query:
        await query.answer()
    
    user_id = update.effective_user.id
    context.user_data.setdefault("reminders_filter_active", True)
    show_active = context.user_data["reminders_filter_active"]
    
    async with async_session_maker() as session:
        user_repo = UserRepository(session)
        user = await user_repo.get_by_telegram_id(user_id)
        
        reminder_service = ReminderService(session)
        user_timezone = await _get_user_timezone(update, session)
        reminders, total = await reminder_service.get_reminders_list(
            user_id=user.id if user else user_id,
            active=show_active,
            page=0,
            page_size=ITEMS_PER_PAGE,
            # List, note and driver reminders were created in their sections
            # but never shown anywhere, so a repeating one could not be stopped.
            source_module=None,
            exclude_source_modules=("medication",),
        )
    
    if not reminders:
        filter_text = "активных" if show_active else "завершенных"
        text = f"⏰ Напоминания\n\nНет {filter_text} напоминаний."
    else:
        filter_text = "активных" if show_active else "завершенных"
        text = f"⏰ Напоминания ({total} {filter_text})\n\n"
    
    keyboard = get_reminders_list_keyboard(
        reminders,
        page=0,
        has_next=total > ITEMS_PER_PAGE,
        show_active=show_active,
        user_timezone=user_timezone,
    )
    
    if query:
        await query.edit_message_text(text, reply_markup=keyboard)
    else:
        await update.message.reply_text(text, reply_markup=keyboard)
    
    return ConversationHandler.END


async def reminders_page_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Show selected reminders page."""
    query = update.callback_query
    await query.answer()

    page = int(query.data.split(":", 1)[1])
    page = max(page, 0)
    show_active = context.user_data.get("reminders_filter_active", True)

    async with async_session_maker() as session:
        user_id = await _get_app_user_id(update, session)
        user_timezone = await _get_user_timezone(update, session)
        reminder_service = ReminderService(session)
        reminders, total = await reminder_service.get_reminders_list(
            user_id=user_id,
            active=show_active,
            page=page,
            page_size=ITEMS_PER_PAGE,
            # List, note and driver reminders were created in their sections
            # but never shown anywhere, so a repeating one could not be stopped.
            source_module=None,
            exclude_source_modules=("medication",),
        )

    if not reminders and page > 0:
        page -= 1
        async with async_session_maker() as session:
            user_id = await _get_app_user_id(update, session)
            reminder_service = ReminderService(session)
            reminders, total = await reminder_service.get_reminders_list(
                user_id=user_id,
                active=show_active,
                page=page,
                page_size=ITEMS_PER_PAGE,
                source_module=None,
                exclude_source_modules=("medication",),
            )

    filter_text = "активные" if show_active else "завершенные"
    if not reminders:
        text = f"⏰ Напоминания\n\nНет напоминаний: {filter_text}."
    else:
        total_pages = max(1, (total + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE)
        text = f"⏰ Напоминания ({total}, {filter_text})\nСтраница {page + 1}/{total_pages}"

    keyboard = get_reminders_list_keyboard(
        reminders,
        page=page,
        has_next=(page + 1) * ITEMS_PER_PAGE < total,
        show_active=show_active,
        user_timezone=user_timezone,
    )
    await query.edit_message_text(text, reply_markup=keyboard)
    return ConversationHandler.END


async def reminder_create_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Start reminder creation."""
    query = update.callback_query

    if query and query.data.startswith("driver_reminder_template:"):
        await query.answer()
        from src.bot.handlers.driver import DRIVER_REMINDER_TEMPLATES

        template_key = query.data.split(":", 1)[1]
        _clear_linked_reminder_context(context)
        context.user_data["reminder_source_module"] = "driver"
        context.user_data["driver_reminder_template"] = template_key
        context.user_data["reminder_time_rollover_if_past"] = True
        context.user_data["reminder_text"] = DRIVER_REMINDER_TEMPLATES.get(
            template_key,
            "Автомобильное напоминание",
        )

        async with async_session_maker() as session:
            context.user_data["user_timezone"] = await _get_user_timezone(update, session)

        await query.edit_message_text(
            _build_driver_reminder_template_text(template_key, context.user_data["reminder_text"]),
            reply_markup=get_driver_reminder_repeat_keyboard(),
        )
        return ReminderStates.WAIT_REPEAT

    if query and query.data.startswith("list_remind:"):
        await query.answer()
        list_id = int(query.data.split(":", 1)[1])

        async with async_session_maker() as session:
            user_id = await _get_app_user_id(update, session)
            context.user_data["user_timezone"] = await _get_user_timezone(update, session)
            list_service = ListService(session)
            list_obj = await list_service.get_list(list_id, user_id)

        if not list_obj:
            await query.edit_message_text(
                "❌ Список не найден",
                reply_markup=get_back_home_inline_keyboard("reminders_list"),
            )
            return ConversationHandler.END

        _clear_linked_reminder_context(context)
        context.user_data["linked_list_id"] = list_id
        context.user_data["linked_list_title"] = list_obj.title
        context.user_data["reminder_source_module"] = "list"
        context.user_data["reminder_text"] = f"Напомнить про список: {list_obj.title}"

        await query.edit_message_text(
            f"⏰ Напоминание о списке\n\n📋 {list_obj.title}\n\nКогда напомнить?",
            reply_markup=get_reminder_date_keyboard(),
        )
        return ReminderStates.WAIT_DATE

    if query and query.data.startswith("note_remind:"):
        await query.answer()
        note_id = int(query.data.split(":", 1)[1])

        async with async_session_maker() as session:
            user_id = await _get_app_user_id(update, session)
            context.user_data["user_timezone"] = await _get_user_timezone(update, session)
            note = await NoteService(session).get_note(note_id, user_id)

        if not note:
            await query.edit_message_text(
                "❌ Заметка не найдена",
                reply_markup=get_back_home_inline_keyboard("reminders_list"),
            )
            return ConversationHandler.END

        _clear_linked_reminder_context(context)
        context.user_data["linked_note_id"] = note_id
        context.user_data["linked_note_title"] = note.title
        context.user_data["reminder_source_module"] = "note"
        context.user_data["reminder_text"] = f"Напомнить про заметку: {note.title}"

        await query.edit_message_text(
            f"⏰ Напоминание о заметке\n\n📝 {note.title}\n\nКогда напомнить?",
            reply_markup=get_reminder_date_keyboard(),
        )
        return ReminderStates.WAIT_DATE

    _clear_linked_reminder_context(context)

    async with async_session_maker() as session:
        context.user_data["user_timezone"] = await _get_user_timezone(update, session)

    if query:
        await query.answer()
        await query.edit_message_text(
            "⏰ Создание напоминания\n\nВведите текст напоминания:",
            reply_markup=get_cancel_inline_keyboard(),
        )
        _remember_reminder_message(context, query.message.chat_id, query.message.message_id)
    else:
        message = await update.message.reply_text(
            "⏰ Создание напоминания\n\nВведите текст напоминания:",
            reply_markup=get_cancel_keyboard(),
        )
        _remember_reminder_message(context, message.chat_id, message.message_id)
    
    return ReminderStates.WAIT_TEXT


async def reminder_save_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Save reminder text and show date selection."""
    text = update.message.text.strip()
    await _delete_user_message(update)
    return await _apply_reminder_text(update, context, text)


async def reminder_from_free_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """«⏰ Напоминание» under a message typed outside any section."""
    query = update.callback_query
    await query.answer()
    text = (context.user_data.pop("free_text", None) or "").strip()
    if not text:
        await query.edit_message_text(
            "Текст не найден — напишите его ещё раз.",
            reply_markup=get_back_home_inline_keyboard("reminders_list"),
        )
        return ConversationHandler.END
    _clear_linked_reminder_context(context)
    async with async_session_maker() as session:
        context.user_data["user_timezone"] = await _get_user_timezone(update, session)
    _remember_reminder_message(context, query.message.chat_id, query.message.message_id)
    return await _apply_reminder_text(update, context, text)


async def _apply_reminder_text(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> int:
    """Use the reminder text; take the date/time from it when it has them."""
    context.user_data["reminder_text"] = text

    # "завтра в 10 позвонить маме": take the date/time from the phrase itself
    # instead of asking for them again (most people abandoned those steps).
    quick = None
    try:
        quick = extract_reminder_datetime(text, _context_timezone(context))
    except Exception:
        quick = None
    if quick is not None:
        kind, value, rest = quick
        if rest and rest != text:
            if kind == "datetime" and not _is_in_past(value.astimezone(timezone.utc)):
                context.user_data["reminder_text"] = rest
                context.user_data["remind_at_utc"] = value.astimezone(timezone.utc).isoformat()
                return await _show_notification_plan_step(update, context)
            if kind == "date":
                context.user_data["reminder_text"] = rest
                context.user_data["selected_date"] = value.isoformat()
                await _show_reminder_message(
                    update,
                    context,
                    _time_prompt(f"Текст: {rest[:100]}\n🗓 {value.strftime('%d.%m.%Y')}"),
                    get_reminder_time_keyboard(),
                )
                return ReminderStates.WAIT_TIME

    await _show_reminder_message(
        update,
        context,
        f"Текст: {text[:100]}{'...' if len(text) > 100 else ''}\n\n"
        "Когда напомнить?\n\n"
        "💡 В следующий раз можно сразу написать, например: «завтра в 10 позвонить маме».",
        get_reminder_date_keyboard(),
    )

    return ReminderStates.WAIT_DATE


async def reminder_date_today(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Select today's date."""
    query = update.callback_query
    await query.answer()
    
    now = datetime.now(ZoneInfo(_context_timezone(context)))
    context.user_data["selected_date"] = now.date().isoformat()
    
    await query.edit_message_text(
        _time_prompt("📅 Сегодня"),
        reply_markup=get_reminder_time_keyboard(),
    )
    
    return ReminderStates.WAIT_TIME


async def reminder_date_tomorrow(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Select tomorrow's date."""
    query = update.callback_query
    await query.answer()
    
    tomorrow = datetime.now(ZoneInfo(_context_timezone(context))).date() + timedelta(days=1)
    context.user_data["selected_date"] = tomorrow.isoformat()
    
    await query.edit_message_text(
        _time_prompt("📅 Завтра"),
        reply_markup=get_reminder_time_keyboard(),
    )
    
    return ReminderStates.WAIT_TIME


async def reminder_date_after_tomorrow(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Select the day after tomorrow."""
    query = update.callback_query
    await query.answer()

    selected_date = datetime.now(ZoneInfo(_context_timezone(context))).date() + timedelta(days=2)
    context.user_data["selected_date"] = selected_date.isoformat()

    await query.edit_message_text(
        _time_prompt("📅 Послезавтра"),
        reply_markup=get_reminder_time_keyboard(),
    )

    return ReminderStates.WAIT_TIME


async def reminder_date_next_week(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Select the same weekday next week."""
    query = update.callback_query
    await query.answer()

    selected_date = datetime.now(ZoneInfo(_context_timezone(context))).date() + timedelta(days=7)
    context.user_data["selected_date"] = selected_date.isoformat()

    await query.edit_message_text(
        _time_prompt("📆 Через неделю"),
        reply_markup=get_reminder_time_keyboard(),
    )

    return ReminderStates.WAIT_TIME


async def reminder_date_custom(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Custom date selection."""
    query = update.callback_query
    await query.answer()
    
    await query.edit_message_text(
        "📆 Введите дату или фразу\n\n"
        "Примеры:\n"
        "25.12.2026\n"
        "25.12\n"
        "28 мая 15\n"
        "послезавтра вечером\n"
        "завтра 10\n"
        "через 2 часа",
        reply_markup=get_cancel_inline_keyboard(),
    )
    
    return ReminderStates.WAIT_DATE


async def reminder_save_custom_date(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Save custom date."""
    date_str = update.message.text.strip()

    quick = None
    try:
        quick = extract_reminder_datetime(date_str, _context_timezone(context))
    except Exception:
        quick = None
    if quick is not None and quick[0] == "datetime" and not _is_in_past(quick[1].astimezone(timezone.utc)):
        context.user_data["remind_at_utc"] = quick[1].astimezone(timezone.utc).isoformat()
        await _delete_user_message(update)
        return await _show_notification_plan_step(update, context)

    try:
        if _looks_like_full_datetime(date_str):
            remind_at = _parse_flexible_datetime(date_str, context)
            context.user_data["remind_at_utc"] = remind_at.isoformat()
            await _delete_user_message(update)
            return await _show_notification_plan_step(update, context)

        selected_date = _parse_date_only(date_str, context)
        context.user_data["selected_date"] = selected_date.isoformat()
        await _delete_user_message(update)

        await _show_reminder_message(
            update,
            context,
            _time_prompt(f"📅 Выбрано: {selected_date.strftime('%d.%m.%Y')}"),
            get_reminder_time_keyboard(),
        )

        return ReminderStates.WAIT_TIME
    except (ValueError, IndexError):
        await update.message.reply_text(
            "❌ Не понял дату. Попробуйте так: 25.12, 28 мая 15, послезавтра вечером, через 2 часа",
            reply_markup=get_cancel_keyboard(),
        )
        return ReminderStates.WAIT_DATE


async def reminder_time_preset(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle time preset selection."""
    query = update.callback_query

    preset = query.data.removeprefix("rem_time_")
    now = datetime.now(timezone.utc)

    if preset.startswith("clock_"):
        hhmm = preset.removeprefix("clock_")
        selected_date = _selected_date(context, _context_timezone(context))
        remind_at = _parse_time_on_date(
            f"{hhmm[:2]}:{hhmm[2:]}",
            selected_date,
            _context_timezone(context),
        )
    elif preset == "10min":
        remind_at = now + timedelta(minutes=10)
    elif preset == "30min":
        remind_at = now + timedelta(minutes=30)
    elif preset == "1hour":
        remind_at = now + timedelta(hours=1)
    elif preset == "2hour":
        remind_at = now + timedelta(hours=2)
    else:
        remind_at = now + timedelta(hours=1)
    
    remind_at = _roll_forward_if_needed(remind_at, context)
    if _is_in_past(remind_at):
        await query.answer(PAST_TIME_TEXT, show_alert=True)
        return ReminderStates.WAIT_TIME
    await query.answer()
    context.user_data["remind_at_utc"] = remind_at.isoformat()

    return await _show_notification_plan_step(update, context)


async def reminder_time_back(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Return from time selection to date selection."""
    query = update.callback_query
    await query.answer()

    if context.user_data.get("driver_reminder_template"):
        await query.edit_message_text(
            _build_driver_reminder_template_text(
                context.user_data["driver_reminder_template"],
                context.user_data.get("reminder_text", "Автомобильное напоминание"),
            ),
            reply_markup=get_driver_reminder_repeat_keyboard(),
        )
        return ReminderStates.WAIT_REPEAT

    await query.edit_message_text(
        "Когда напомнить?",
        reply_markup=get_reminder_date_keyboard(),
    )

    return ReminderStates.WAIT_DATE


async def reminder_time_custom(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Custom time selection."""
    query = update.callback_query
    await query.answer()
    
    await query.edit_message_text(
        "🕒 Введите время или фразу\n\n"
        "Примеры:\n"
        "10\n"
        "10:30\n"
        "15,00\n"
        "вечером\n"
        "завтра 10\n"
        "через 2 часа",
        reply_markup=get_cancel_inline_keyboard(),
    )
    
    return ReminderStates.WAIT_TIME_CUSTOM


async def _apply_time_input(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    retry_state: int,
) -> int:
    """Turn a typed time or phrase into remind_at_utc and save the reminder.

    Used both by «✍️ Ввести время/фразу» and by typing the time right at the
    buttons step. On a bad input the wizard stays at `retry_state`; before,
    the message fell through to the free-text handler, which answered
    «Что сделать с этим текстом?» and started the whole flow over — the time
    was asked again and again.
    """
    time_str = update.message.text.strip()

    try:
        try:
            remind_at = _parse_flexible_datetime(time_str, context)
        except (ValueError, IndexError):
            # "7 вечера", "в 3 дня", "к 9" on the already chosen date.
            quick = extract_reminder_datetime(time_str, _context_timezone(context))
            if quick is None or quick[0] != "datetime":
                raise ValueError(time_str)
            chosen = _selected_date(context, _context_timezone(context))
            remind_at = quick[1].replace(year=chosen.year, month=chosen.month, day=chosen.day).astimezone(timezone.utc)
        remind_at = _roll_forward_if_needed(remind_at, context)
        if _is_in_past(remind_at):
            await update.message.reply_text(PAST_TIME_TEXT, reply_markup=get_cancel_keyboard())
            return retry_state
        context.user_data["remind_at_utc"] = remind_at.isoformat()
        await _delete_user_message(update)
        return await _show_notification_plan_step(update, context)
    except (ValueError, IndexError):
        await update.message.reply_text(
            "❌ Не понял время. Попробуйте так: 10, 10:30, 15,00, вечером, завтра 10, через 2 часа",
            reply_markup=get_cancel_keyboard(),
        )
        return retry_state


async def reminder_save_custom_time(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Save custom time («✍️ Ввести время/фразу»)."""
    return await _apply_time_input(update, context, ReminderStates.WAIT_TIME_CUSTOM)


async def reminder_save_time_from_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Time typed right at the «Выберите время» step, without the extra button."""
    return await _apply_time_input(update, context, ReminderStates.WAIT_TIME)


def _build_confirmation_text(
    context: ContextTypes.DEFAULT_TYPE,
    remind_at: datetime,
    prefix: str = "",
) -> str:
    """Build confirmation text, including linked list context when present."""
    linked_list_title = context.user_data.get("linked_list_title")
    linked_note_title = context.user_data.get("linked_note_title")
    list_line = f"📋 Список: {linked_list_title}\n" if linked_list_title else ""
    note_line = f"📝 Заметка: {linked_note_title}\n" if linked_note_title else ""
    return (
        f"{prefix}"
        f"⏰ Подтверждение\n\n"
        f"{list_line}"
        f"{note_line}"
        f"Когда: {_format_remind_at(context, remind_at)}\n\n"
        f"Подтвердить создание?"
    )


async def show_confirmation(query, context: ContextTypes.DEFAULT_TYPE, remind_at: datetime) -> None:
    """Show confirmation screen."""
    text = _build_confirmation_text(context, remind_at)
    
    await query.edit_message_text(
        text,
        reply_markup=get_reminder_confirm_keyboard(remind_at),
    )


async def _save_reminder_from_context(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    """Create the reminder once, or update the one created in this wizard."""
    user_id = update.effective_user.id
    text = context.user_data.get("reminder_text", "")
    remind_at_utc = datetime.fromisoformat(context.user_data["remind_at_utc"])
    repeat_rule = context.user_data.get("repeat_rule", RepeatRule.NONE)
    linked_list_id = context.user_data.get("linked_list_id")
    linked_note_id = context.user_data.get("linked_note_id")
    source_module = context.user_data.get("reminder_source_module")
    notify_offsets = _context_notify_offsets(context)
    saved_id = context.user_data.get("saved_reminder_id")

    async with async_session_maker() as session:
        user_repo = UserRepository(session)
        user = await user_repo.get_by_telegram_id(user_id)
        app_user_id = user.id if user else user_id
        reminder_service = ReminderService(session)

        if saved_id:
            reminder = await reminder_service.get_reminder(saved_id, app_user_id)
            if reminder is not None:
                current_at = reminder.remind_at_utc
                if current_at.tzinfo is None:
                    current_at = current_at.replace(tzinfo=timezone.utc)
                if current_at != remind_at_utc:
                    reminder = await reminder_service.update_reminder_time(
                        saved_id, app_user_id, remind_at_utc, notify_offsets_minutes=notify_offsets
                    )
                else:
                    reminder = await reminder_service.update_notification_plan(saved_id, app_user_id, notify_offsets)
                if reminder is not None and reminder.repeat_rule != repeat_rule:
                    reminder = await reminder_service.update_reminder_repeat(saved_id, app_user_id, repeat_rule)
                await session.commit()
                return reminder

        reminder = await reminder_service.create_reminder(
            user_id=app_user_id,
            text=text,
            remind_at_utc=remind_at_utc,
            repeat_rule=repeat_rule,
            list_id=linked_list_id,
            note_id=linked_note_id,
            source_module=source_module,
            notify_offsets_minutes=notify_offsets,
        )
        if reminder is None:
            await session.rollback()
            await _show_reminder_message(
                update,
                context,
                "❌ Не удалось создать напоминание: связанный объект не найден.",
                get_back_home_inline_keyboard("reminders_list"),
            )
            context.user_data.clear()
            return None
        driver_template = context.user_data.get("driver_reminder_template")
        if source_module == "driver" and driver_template:
            await DriverService(session).create_journal_entry(
                user_id=app_user_id,
                event_type=f"{driver_template}_reminder",
                title=_driver_reminder_journal_title(driver_template),
                description=f"Напоминание: {text}",
                happened_at_utc=datetime.now(timezone.utc),
                metadata={
                    "reminder_id": reminder.id,
                    "template": driver_template,
                    "remind_at_utc": reminder.remind_at_utc.isoformat(),
                    "repeat_rule": reminder.repeat_rule.value if hasattr(reminder.repeat_rule, "value") else str(reminder.repeat_rule),
                },
            )
        if repeat_rule == RepeatRule.NONE and text:
            # Same one-time reminder created again and again → suggest a repeat.
            from sqlalchemy import func, select

            from src.db.models import Reminder

            same = (await session.execute(
                select(func.count(Reminder.id)).where(
                    Reminder.user_id == app_user_id,
                    Reminder.repeat_rule == RepeatRule.NONE,
                    func.lower(Reminder.text) == text.lower(),
                    Reminder.created_at >= datetime.now(timezone.utc) - timedelta(days=30),
                )
            )).scalar() or 0
            context.user_data["suggest_repeat"] = same >= 3
        await session.commit()
        context.user_data["saved_reminder_id"] = reminder.id
        return reminder


async def _create_reminder_from_context(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> int:
    """Save the reminder (create or update) and show its final card."""
    if not context.user_data.get("remind_at_utc"):
        await _show_reminder_message(
            update,
            context,
            "❌ Не указано время напоминания.",
            get_back_home_inline_keyboard("reminders_list"),
        )
        context.user_data.clear()
        return ConversationHandler.END

    reminder = await _save_reminder_from_context(update, context)
    if reminder is None:
        return ConversationHandler.END

    text = context.user_data.get("reminder_text", "")
    remind_at_utc = datetime.fromisoformat(context.user_data["remind_at_utc"])
    await _show_reminder_message(
        update,
        context,
        f"✅ Напоминание создано!\n\n"
        f"📝 {text[:100]}{'...' if len(text) > 100 else ''}\n\n"
        f"⏰ {_format_remind_at(context, remind_at_utc)}\n"
        f"🔔 {_format_notify_offsets(_context_notify_offsets(context))}",
        get_reminder_view_keyboard(
            reminder.id,
            list_id=context.user_data.get("linked_list_id"),
            note_id=context.user_data.get("linked_note_id"),
            source_module=context.user_data.get("reminder_source_module"),
            can_complete=False,
        ),
    )

    context.user_data.clear()
    return ConversationHandler.END


async def reminder_finish_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """«Готово» on the saved-reminder card."""
    query = update.callback_query
    await query.answer("Сохранено")
    return await _create_reminder_from_context(update, context)


async def reminder_confirm_create(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Backward-compatible handler for old confirmation buttons."""
    query = update.callback_query
    await query.answer()
    return await _create_reminder_from_context(update, context)


async def reminder_cancel_create(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Cancel reminder creation (and drop the reminder saved in this wizard)."""
    query = update.callback_query
    await query.answer("Отменено")

    saved_id = context.user_data.get("saved_reminder_id")
    if saved_id:
        async with async_session_maker() as session:
            user_id = await _get_app_user_id(update, session)
            await ReminderService(session).delete_reminder(saved_id, user_id)
            await session.commit()

    await query.edit_message_text(
        "🗑 Напоминание не создано" if saved_id else "❌ Создание отменено",
        reply_markup=get_back_home_inline_keyboard("reminders_list"),
    )
    
    context.user_data.clear()
    return ConversationHandler.END


async def reminder_repeat_set(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Set repeat rule."""
    query = update.callback_query
    await query.answer()
    
    current = context.user_data.get("repeat_rule", RepeatRule.NONE)
    
    await query.edit_message_text(
        "🔁 Повтор напоминания\n\nВыберите правило:",
        reply_markup=get_reminder_repeat_keyboard(current.value if hasattr(current, 'value') else current),
    )
    
    return ReminderStates.WAIT_REPEAT


async def reminder_notify_offsets_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Save notification offsets and create the reminder."""
    query = update.callback_query
    await query.answer()

    try:
        context.user_data["notify_offsets_minutes"] = _parse_notify_offsets_callback(query.data)
    except (ValueError, IndexError):
        await query.edit_message_text(
            "❌ Не удалось разобрать настройки уведомления.",
            reply_markup=get_back_home_inline_keyboard("reminders_list"),
        )
        context.user_data.clear()
        return ConversationHandler.END

    return await _create_reminder_from_context(update, context)


async def driver_reminder_repeat_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Save repeat rule for a ready-made driver reminder and ask only for time."""
    query = update.callback_query
    await query.answer()

    repeat_value = query.data.split(":", 1)[1]
    try:
        repeat_rule = RepeatRule(repeat_value)
    except ValueError:
        repeat_rule = RepeatRule.NONE

    context.user_data["repeat_rule"] = repeat_rule
    context.user_data["selected_date"] = datetime.now(ZoneInfo(_context_timezone(context))).date().isoformat()
    context.user_data["reminder_time_rollover_if_past"] = True

    await query.edit_message_text(
        f"🔁 Периодичность: {repeat_rule_label(repeat_rule)}\n\n"
        "Теперь выберите время напоминания:",
        reply_markup=get_reminder_time_keyboard(),
    )
    return ReminderStates.WAIT_TIME


async def reminder_back_to_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Return from repeat settings to notification plan."""
    query = update.callback_query
    await query.answer()

    return await _show_notification_plan_step(update, context)


async def reminder_save_repeat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Save repeat rule."""
    query = update.callback_query
    await query.answer()
    
    rule_map = {
        "rem_repeat_none": RepeatRule.NONE,
        "rem_repeat_daily": RepeatRule.DAILY,
        "rem_repeat_weekly": RepeatRule.WEEKLY,
        "rem_repeat_monthly": RepeatRule.MONTHLY,
    }
    
    selected = query.data
    repeat_rule = rule_map.get(selected, RepeatRule.NONE)
    context.user_data["repeat_rule"] = repeat_rule

    return await _show_notification_plan_step(update, context)


async def reminder_change_time(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Return from confirmation to time selection."""
    query = update.callback_query
    await query.answer()

    await query.edit_message_text(
        _time_prompt("🕒 Выберите новое время"),
        reply_markup=get_reminder_time_keyboard(),
    )

    return ReminderStates.WAIT_TIME


async def reminder_view_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """View reminder details."""
    query = update.callback_query
    await query.answer()

    reminder_id = int(query.data.split(":")[1])

    return await _refresh_reminder_screen(update, context, reminder_id, clear_context=False)


async def _render_reminder_screen(
    reminder_id: int,
    user_id: int,
    user_timezone: str,
) -> tuple[str | None, object | None]:
    """Build reminder details screen."""
    async with async_session_maker() as session:
        reminder_service = ReminderService(session)
        reminder = await reminder_service.get_reminder(reminder_id, user_id)
        can_complete = await reminder_service.can_complete_reminder(
            reminder_id,
            user_id,
        )

    if not reminder:
        return None, None

    remind_at = reminder.remind_at_utc
    if remind_at.tzinfo is None:
        remind_at = remind_at.replace(tzinfo=timezone.utc)
    time_str = remind_at.astimezone(ZoneInfo(user_timezone)).strftime("%d.%m.%Y %H:%M")
    status_value = reminder.status.value if hasattr(reminder.status, "value") else reminder.status
    linked_lines = []
    if reminder.list_id:
        linked_title = reminder.todo_list.title if getattr(reminder, "todo_list", None) else "список удален"
        linked_lines.append(f"📋 Список: {linked_title}")
    if reminder.note_id:
        linked_title = reminder.note.title if getattr(reminder, "note", None) else "заметка удалена"
        linked_lines.append(f"📝 Заметка: {linked_title}")
    linked_block = ("\n".join(linked_lines) + "\n") if linked_lines else ""
    notification_offsets = [
        notification.offset_minutes
        for notification in reminder.notifications
        if (
            notification.status.value
            if hasattr(notification.status, "value")
            else str(notification.status)
        )
        in {
            ReminderNotificationStatus.PENDING.value,
            ReminderNotificationStatus.SENT.value,
        }
    ]
    notify_line = f"🔔 Уведомления: {_format_notify_offsets(notification_offsets)}\n"

    text = (
        f"⏰ Напоминание #{reminder.id}\n\n"
        f"{reminder.text}\n\n"
        f"{linked_block}"
        f"📅 Запланировано: {time_str} ({user_timezone})\n"
        f"{notify_line}"
        f"🔁 Повтор: {repeat_rule_label(reminder.repeat_rule)}\n"
        f"⏰ Статус: {reminder_status_label(status_value)}"
    )

    return text, get_reminder_view_keyboard(
        reminder.id,
        status_value,
        reminder.list_id,
        reminder.source_module,
        note_id=reminder.note_id,
        can_complete=can_complete,
    )


async def _refresh_reminder_screen(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    reminder_id: int,
    clear_context: bool = True,
) -> int:
    """Render reminder details after edit actions."""
    async with async_session_maker() as session:
        user_id = await _get_app_user_id(update, session)
        user_timezone = await _get_user_timezone(update, session)

    text, keyboard = await _render_reminder_screen(reminder_id, user_id, user_timezone)
    if not text:
        text = "❌ Напоминание не найдено"
        keyboard = get_back_home_inline_keyboard("reminders_list")

    await _show_reminder_message(update, context, text, keyboard)
    if clear_context:
        context.user_data.clear()
    return ConversationHandler.END


async def reminder_edit_menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Show reminder edit choices from a compact edit button."""
    query = update.callback_query
    await query.answer()

    reminder_id = int(query.data.split(":")[1])
    async with async_session_maker() as session:
        user_id = await _get_app_user_id(update, session)
        reminder_service = ReminderService(session)
        reminder = await reminder_service.get_reminder(reminder_id, user_id)

    if not reminder:
        await query.edit_message_text(
            "❌ Напоминание не найдено",
            reply_markup=get_back_home_inline_keyboard("reminders_list"),
        )
        return ConversationHandler.END

    await query.edit_message_text(
        "✏️ Что изменить в напоминании?",
        reply_markup=get_reminder_edit_keyboard(reminder_id),
    )
    return ConversationHandler.END


async def reminder_edit_text_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Ask for new reminder text."""
    query = update.callback_query
    await query.answer()

    reminder_id = int(query.data.split(":")[1])
    context.user_data["reminder_edit_id"] = reminder_id

    await query.edit_message_text(
        "✏️ Введите новый текст напоминания:",
        reply_markup=get_cancel_inline_keyboard(),
    )
    _remember_reminder_message(context, query.message.chat_id, query.message.message_id)
    return ReminderStates.WAIT_EDIT_TEXT


async def reminder_edit_text_save(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Save new reminder text."""
    reminder_id = context.user_data.get("reminder_edit_id")
    value = update.message.text.strip() if update.message else ""
    await _delete_user_message(update)

    if not reminder_id:
        await _show_reminder_message(update, context, "❌ Сценарий редактирования устарел.", get_back_home_inline_keyboard("reminders_list"))
        context.user_data.clear()
        return ConversationHandler.END

    if not value:
        await _show_reminder_message(
            update,
            context,
            "Текст не должен быть пустым. Введите новый текст напоминания:",
            get_cancel_inline_keyboard(),
        )
        return ReminderStates.WAIT_EDIT_TEXT

    async with async_session_maker() as session:
        user_id = await _get_app_user_id(update, session)
        reminder_service = ReminderService(session)
        await reminder_service.update_reminder_text(reminder_id, user_id, value)
        await session.commit()

    return await _refresh_reminder_screen(update, context, reminder_id)


async def reminder_edit_time_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Ask for a new reminder time."""
    query = update.callback_query
    await query.answer()

    reminder_id = int(query.data.split(":")[1])
    context.user_data["reminder_edit_id"] = reminder_id

    async with async_session_maker() as session:
        context.user_data["user_timezone"] = await _get_user_timezone(update, session)

    await query.edit_message_text(
        "🕒 Введите новое время или фразу:\n\n10\n10:30\n15,00\nвечером\nзавтра 10\nчерез 2 часа",
        reply_markup=get_cancel_inline_keyboard(),
    )
    _remember_reminder_message(context, query.message.chat_id, query.message.message_id)
    return ReminderStates.WAIT_EDIT_TIME


async def reminder_edit_time_save(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Save new reminder time."""
    reminder_id = context.user_data.get("reminder_edit_id")
    if not reminder_id:
        await _delete_user_message(update)
        await _show_reminder_message(update, context, "❌ Сценарий редактирования устарел.", get_back_home_inline_keyboard("reminders_list"))
        context.user_data.clear()
        return ConversationHandler.END

    try:
        remind_at_utc = _parse_flexible_datetime(update.message.text.strip(), context)
    except ValueError:
        await _delete_user_message(update)
        await _show_reminder_message(
            update,
            context,
            "❌ Не понял время. Попробуйте так: 10, 10:30, 15,00, вечером, завтра 10, через 2 часа",
            get_cancel_inline_keyboard(),
        )
        return ReminderStates.WAIT_EDIT_TIME

    await _delete_user_message(update)
    if _is_in_past(remind_at_utc):
        await _show_reminder_message(update, context, PAST_TIME_TEXT, get_cancel_inline_keyboard())
        return ReminderStates.WAIT_EDIT_TIME
    async with async_session_maker() as session:
        user_id = await _get_app_user_id(update, session)
        reminder_service = ReminderService(session)
        await reminder_service.update_reminder_time(reminder_id, user_id, remind_at_utc)
        await session.commit()

    return await _refresh_reminder_screen(update, context, reminder_id)


async def reminder_edit_repeat_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Show repeat choices for an existing reminder."""
    query = update.callback_query
    await query.answer()

    reminder_id = int(query.data.split(":")[1])
    async with async_session_maker() as session:
        user_id = await _get_app_user_id(update, session)
        reminder_service = ReminderService(session)
        reminder = await reminder_service.get_reminder(reminder_id, user_id)

    if not reminder:
        await query.edit_message_text("❌ Напоминание не найдено", reply_markup=get_back_home_inline_keyboard("reminders_list"))
        return ConversationHandler.END

    repeat_value = reminder.repeat_rule.value if hasattr(reminder.repeat_rule, "value") else reminder.repeat_rule
    await query.edit_message_text(
        "🔁 Выберите повтор напоминания:",
        reply_markup=get_reminder_edit_repeat_keyboard(reminder_id, repeat_value),
    )
    return ConversationHandler.END


async def reminder_edit_repeat_value_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Save repeat rule for an existing reminder."""
    query = update.callback_query
    await query.answer("Сохранено")

    _, reminder_id_str, repeat_value = query.data.split(":", 2)
    reminder_id = int(reminder_id_str)
    try:
        repeat_rule = RepeatRule(repeat_value)
    except ValueError:
        repeat_rule = RepeatRule.NONE

    async with async_session_maker() as session:
        user_id = await _get_app_user_id(update, session)
        reminder_service = ReminderService(session)
        await reminder_service.update_reminder_repeat(reminder_id, user_id, repeat_rule)
        await session.commit()

    return await _refresh_reminder_screen(update, context, reminder_id)


async def reminder_done_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Mark reminder as done."""
    query = update.callback_query
    await query.answer()
    
    reminder_id = int(query.data.split(":")[1])
    user_id = update.effective_user.id
    
    async with async_session_maker() as session:
        user_repo = UserRepository(session)
        user = await user_repo.get_by_telegram_id(user_id)
        
        reminder_service = ReminderService(session)
        reminder = await reminder_service.mark_reminder_done(reminder_id, user.id if user else user_id)
        repeats = bool(reminder) and reminder.repeat_rule != RepeatRule.NONE
        await session.commit()

    text = "✅ Напоминание выполнено!"
    if repeats:
        text += "\n\n🔁 Следующее придёт по расписанию."
    await query.edit_message_text(text, reply_markup=get_back_home_inline_keyboard("reminders_list"))
    return ConversationHandler.END


REMINDER_SNOOZE_LABELS = {15: "15 минут", 60: "1 час", 1440: "завтра в это же время"}


async def reminder_ack_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """«✅ Сделано» under a reminder message: close it and drop the buttons."""
    query = update.callback_query
    reminder_id = int(query.data.split(":")[1])
    async with async_session_maker() as session:
        user_id = await _get_app_user_id(update, session)
        user_timezone = await _get_user_timezone(update, session)
        service = ReminderService(session)
        reminder = await service.get_reminder(reminder_id, user_id)
        if reminder is not None and reminder.status == ReminderStatus.ACTIVE:
            # A pre-reminder (e.g. 15 min before) still has the main one pending.
            await service.mark_reminder_done(reminder_id, user_id)
        await session.commit()
    await query.answer("✅ Отмечено")
    stamp = datetime.now(ZoneInfo(user_timezone)).strftime("%H:%M")
    try:
        await query.edit_message_reply_markup(
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(f"✅ Сделано в {stamp}", callback_data="noop")]])
        )
    except Exception:
        pass
    return ConversationHandler.END


async def reminder_snooze_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """«⏰ +15 мин / 1 час / завтра» under a reminder message: one more reminder later."""
    query = update.callback_query
    _, reminder_id, minutes = query.data.split(":")
    minutes = int(minutes)
    if minutes not in REMINDER_SNOOZE_LABELS:
        await query.answer()
        return ConversationHandler.END
    async with async_session_maker() as session:
        user_id = await _get_app_user_id(update, session)
        user_timezone = await _get_user_timezone(update, session)
        service = ReminderService(session)
        original = await service.get_reminder(int(reminder_id), user_id)
        if original is None:
            await query.answer("Напоминание не найдено", show_alert=True)
            return ConversationHandler.END
        when = datetime.now(timezone.utc).replace(second=0, microsecond=0) + timedelta(minutes=minutes)
        await service.create_reminder(
            user_id=user_id,
            text=original.text,
            title=original.title,
            remind_at_utc=when,
            list_id=original.list_id,
            note_id=original.note_id,
            source_module=original.source_module or "general",
        )
        if original.repeat_rule == RepeatRule.NONE and original.status == ReminderStatus.ACTIVE:
            # Snoozing a pre-reminder of a one-time reminder replaces it.
            await service.mark_reminder_done(original.id, user_id)
        await session.commit()
    local = when.astimezone(ZoneInfo(user_timezone))
    label = local.strftime("%H:%M") if minutes < 1440 else local.strftime("%d.%m в %H:%M")
    await query.answer(f"⏰ Напомню {label}")
    try:
        await query.edit_message_reply_markup(
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(f"⏰ Отложено: {label}", callback_data="noop")]])
        )
    except Exception:
        pass
    return ConversationHandler.END


async def reminder_cancel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Cancel reminder."""
    query = update.callback_query
    await query.answer()
    
    reminder_id = int(query.data.split(":")[1])
    user_id = update.effective_user.id
    
    async with async_session_maker() as session:
        user_repo = UserRepository(session)
        user = await user_repo.get_by_telegram_id(user_id)
        
        reminder_service = ReminderService(session)
        await reminder_service.mark_reminder_canceled(reminder_id, user.id if user else user_id)
        await session.commit()
    
    await query.edit_message_text("🚫 Напоминание отменено!", reply_markup=get_back_home_inline_keyboard("reminders_list"))
    return ConversationHandler.END


async def reminder_delete_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Delete reminder."""
    query = update.callback_query
    await query.answer()
    
    reminder_id = int(query.data.split(":")[1])
    user_id = update.effective_user.id
    
    async with async_session_maker() as session:
        user_repo = UserRepository(session)
        user = await user_repo.get_by_telegram_id(user_id)
        
        reminder_service = ReminderService(session)
        await reminder_service.delete_reminder(reminder_id, user.id if user else user_id)
        await session.commit()
    
    await query.edit_message_text("🗑 Напоминание удалено!", reply_markup=get_back_home_inline_keyboard("reminders_list"))
    context.user_data.clear()
    return ConversationHandler.END


async def reminders_filter_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Toggle reminders filter."""
    query = update.callback_query
    await query.answer()
    
    if "active" in query.data:
        context.user_data["reminders_filter_active"] = True
    else:
        context.user_data["reminders_filter_active"] = False
    
    # Refresh list
    return await reminders_list_callback(update, context)


async def cancel_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Cancel current operation."""
    if update.callback_query:
        await update.callback_query.answer("Отменено")
        await update.callback_query.edit_message_text(
            "❌ Отменено",
            reply_markup=get_back_home_inline_keyboard("reminders_list"),
        )
    else:
        await update.message.reply_text(
            "❌ Отменено",
            reply_markup=get_back_home_inline_keyboard("reminders_list"),
        )
    context.user_data.clear()
    return ConversationHandler.END


reminder_edit_conv = ConversationHandler(
    conversation_timeout=WIZARD_TIMEOUT_SECONDS,
    allow_reentry=True,
    entry_points=[
        CallbackQueryHandler(reminder_edit_text_start, pattern="^reminder_edit_text:"),
        CallbackQueryHandler(reminder_edit_time_start, pattern="^reminder_edit_time:"),
    ],
    states={
        ReminderStates.WAIT_EDIT_TEXT: [
            MessageHandler(TEXT_INPUT, reminder_edit_text_save),
        ],
        ReminderStates.WAIT_EDIT_TIME: [
            MessageHandler(TEXT_INPUT, reminder_edit_time_save),
        ],
    },
    fallbacks=[
        *exit_fallbacks(),
        CommandHandler("cancel", cancel_handler),
        CallbackQueryHandler(cancel_handler, pattern="^cancel$"),
        *leave_wizard_fallbacks(),
    ],
)


# Conversation handler for reminder creation
reminder_create_conv = ConversationHandler(
    conversation_timeout=WIZARD_TIMEOUT_SECONDS,
    allow_reentry=True,
    entry_points=[
        CallbackQueryHandler(reminder_create_start, pattern="^reminder_create$"),
        CallbackQueryHandler(reminder_create_start, pattern="^list_remind:"),
        CallbackQueryHandler(reminder_create_start, pattern="^note_remind:"),
        CallbackQueryHandler(reminder_create_start, pattern="^driver_reminder_template:"),
        CallbackQueryHandler(reminder_from_free_text, pattern="^free_reminder$"),
    ],
    states={
        ReminderStates.WAIT_TEXT: [
            MessageHandler(TEXT_INPUT, reminder_save_text),
        ],
        ReminderStates.WAIT_DATE: [
            CallbackQueryHandler(reminder_date_today, pattern="^rem_date_today$"),
            CallbackQueryHandler(reminder_date_tomorrow, pattern="^rem_date_tomorrow$"),
            CallbackQueryHandler(reminder_date_after_tomorrow, pattern="^rem_date_after_tomorrow$"),
            CallbackQueryHandler(reminder_date_next_week, pattern="^rem_date_next_week$"),
            CallbackQueryHandler(reminder_date_custom, pattern="^rem_date_custom$"),
            CallbackQueryHandler(reminder_cancel_create, pattern="^rem_cancel_create$"),
            MessageHandler(TEXT_INPUT, reminder_save_custom_date),
        ],
        ReminderStates.WAIT_TIME: [
            CallbackQueryHandler(reminder_time_back, pattern="^rem_time_back$"),
            CallbackQueryHandler(reminder_time_custom, pattern="^rem_time_custom$"),
            CallbackQueryHandler(reminder_time_preset, pattern="^rem_time_"),
            MessageHandler(TEXT_INPUT, reminder_save_time_from_text),
        ],
        ReminderStates.WAIT_TIME_CUSTOM: [
            CallbackQueryHandler(reminder_time_back, pattern="^rem_time_back$"),
            MessageHandler(TEXT_INPUT, reminder_save_custom_time),
        ],
        ReminderStates.WAIT_NOTIFY: [
            CallbackQueryHandler(reminder_finish_callback, pattern="^rem_finish$"),
            CallbackQueryHandler(reminder_notify_offsets_callback, pattern="^rem_notify:"),
            CallbackQueryHandler(reminder_repeat_set, pattern="^rem_repeat_set$"),
            CallbackQueryHandler(reminder_change_time, pattern="^rem_time_change$"),
            CallbackQueryHandler(reminder_cancel_create, pattern="^rem_cancel_create$"),
        ],
        ReminderStates.WAIT_CONFIRM: [
            CallbackQueryHandler(reminder_confirm_create, pattern="^rem_confirm_create$"),
            CallbackQueryHandler(reminder_cancel_create, pattern="^rem_cancel_create$"),
            CallbackQueryHandler(reminder_repeat_set, pattern="^rem_repeat_set$"),
            CallbackQueryHandler(reminder_change_time, pattern="^rem_time_change$"),
        ],
        ReminderStates.WAIT_REPEAT: [
            CallbackQueryHandler(driver_reminder_repeat_callback, pattern="^driver_rem_repeat:"),
            CallbackQueryHandler(reminder_back_to_confirm, pattern="^rem_confirm_back$"),
            CallbackQueryHandler(reminder_save_repeat, pattern="^rem_repeat_"),
        ],
    },
    fallbacks=[
        *exit_fallbacks(),
        CommandHandler("cancel", cancel_handler),
        CallbackQueryHandler(cancel_handler, pattern="^cancel$"),
        *leave_wizard_fallbacks(),
    ],
)
