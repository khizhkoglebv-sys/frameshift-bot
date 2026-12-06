"""Точка входа Telegram-бота переноса внешности (aiogram 3, long polling).

Содержит меню, FSM-сценарий генерации, роли, права доступа и админ-панель.
Все секреты берутся из переменных окружения (см. config.py).
"""
import asyncio
import logging
import uuid
from typing import Optional

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

import config
import db
from ai_engine import generate_first_pass, get_site_balance, refine_face

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("photo_bot")

if not config.BOT_TOKEN:
    raise SystemExit("BOT_TOKEN не задан: заполните переменные окружения или файл .env")

bot = Bot(token=config.BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())
router = Router()
dp.include_router(router)

BOT_USERNAME: Optional[str] = None


class GenStates(StatesGroup):
    waiting_photo = State()
    waiting_reference = State()


class LimitInputState(StatesGroup):
    waiting_number = State()


# ---------------------------------------------------------------------------
# Вспомогательные функции
# ---------------------------------------------------------------------------

def display_name(user: dict) -> str:
    if user.get("full_name"):
        return user["full_name"]
    if user.get("username"):
        return f"@{user['username']}"
    return str(user["user_id"])


def role_label(role: str) -> str:
    return {
        "user": "Пользователь",
        "admin": "Админ",
        "main_admin": "Главный админ",
    }.get(role, role)


async def main_menu_kb(user: dict) -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(text="🚀 Старт"), KeyboardButton(text="👤 Баланс и статус")],
    ]
    if user["role"] in ("admin", "main_admin"):
        rows.append([KeyboardButton(text="👑 Админ-панель")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


async def send_main_menu(chat_id: int, user: dict) -> None:
    await bot.send_message(chat_id, "Главное меню", reply_markup=await main_menu_kb(user))


async def show_main_menu(message: Message, user: Optional[dict] = None) -> None:
    if user is None:
        user = await db.get_user(message.from_user.id)
    if user:
        await send_main_menu(message.chat.id, user)


def result_buttons_kb(token: str) -> InlineKeyboardMarkup:
    """Кнопки под сгенерированным фото."""
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Всё отлично", callback_data=f"done:{token}"),
        InlineKeyboardButton(text="🔧 Отправить на доработку", callback_data=f"refine:{token}"),
    ]])


def gender_kb(token: str) -> InlineKeyboardMarkup:
    """Выбор пола для точной подгонки черт лица при доработке."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="👨 Мужской", callback_data=f"gender:male:{token}"),
            InlineKeyboardButton(text="👩 Женский", callback_data=f"gender:female:{token}"),
        ],
        [InlineKeyboardButton(text="↩️ Отмена", callback_data=f"refine_cancel:{token}")],
    ])


async def download_file_bytes(file_id: str) -> bytes:
    file = await bot.get_file(file_id)
    buffer = await bot.download_file(file.file_path)
    return buffer.read()


def extract_image_file_id(message: Message) -> Optional[str]:
    """Принимает фото и обычным сообщением, и документом (image/*)."""
    if message.photo:
        return message.photo[-1].file_id
    if message.document and (message.document.mime_type or "").startswith("image/"):
        return message.document.file_id
    return None


async def is_admin(user_id: int) -> bool:
    user = await db.get_user(user_id)
    return bool(user and user["status"] == "approved" and user["role"] in ("admin", "main_admin"))


async def is_main_admin(user_id: int) -> bool:
    user = await db.get_user(user_id)
    return bool(user and user["role"] == "main_admin")


# ---------------------------------------------------------------------------
# Контроль доступа: /start — всем, остальное — только одобренным
# ---------------------------------------------------------------------------

@router.message.middleware()
async def access_middleware(handler, event: Message, data: dict):
    if event.text and event.text.startswith("/start"):
        return await handler(event, data)
    user = await db.get_user(event.from_user.id)
    if not user or user["status"] != "approved":
        return None
    return await handler(event, data)


# ---------------------------------------------------------------------------
# Вход по пригласительной ссылке
# ---------------------------------------------------------------------------

@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext, command: CommandObject):
    user_id = message.from_user.id
    user = await db.get_user(user_id)

    # Главный админ всегда проходит без кода
    if user_id == config.MAIN_ADMIN_ID:
        await db.ensure_main_admin(user_id)
        await db.upsert_identity(user_id, message.from_user.username, message.from_user.full_name)
        user = await db.get_user(user_id)
        await state.clear()
        await message.answer("Добро пожаловать, главный администратор!")
        await show_main_menu(message, user)
        return

    code_ok = bool(config.INVITE_CODE) and (command.args or "").strip() == config.INVITE_CODE

    if user and user["status"] == "approved":
        await db.upsert_identity(user_id, message.from_user.username, message.from_user.full_name)
        await state.clear()
        await show_main_menu(message, user)
        return

    if user and user["status"] == "rejected":
        await message.answer("Доступ к боту только по пригласительной ссылке.")
        return

    if user and user["status"] == "pending":
        await message.answer("Заявка отправлена. Ожидайте одобрения администратора.")
        return

    # Новый пользователь: только по правильному коду
    if not code_ok:
        await message.answer("Доступ к боту только по пригласительной ссылке.")
        return

    inserted = await db.create_pending_user(
        user_id,
        message.from_user.username,
        message.from_user.full_name,
        config.DEFAULT_MONTHLY_LIMIT,
    )
    await message.answer("Заявка отправлена. Ожидайте одобрения администратора.")
    if inserted:
        await notify_admins_new_request(user_id)


def request_text(user: dict) -> str:
    username = f"@{user['username']}" if user.get("username") else "—"
    return (
        "📥 Новая заявка на доступ\n"
        f"Имя: {user.get('full_name') or '—'}\n"
        f"Username: {username}\n"
        f"ID: {user['user_id']}\n\n"
        "Ожидает одобрения."
    )


def decision_kb(target_user_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Разрешить", callback_data=f"approve:{target_user_id}"),
        InlineKeyboardButton(text="❌ Отклонить", callback_data=f"reject:{target_user_id}"),
    ]])


async def send_request_to_admin(admin_id: int, target: dict) -> None:
    try:
        message = await bot.send_message(
            admin_id, request_text(target), reply_markup=decision_kb(target["user_id"])
        )
        await db.add_pending_message(target["user_id"], admin_id, message.message_id)
    except Exception as exc:
        logger.warning("Не удалось отправить заявку админу %s: %s", admin_id, exc)


async def notify_admins_new_request(target_user_id: int) -> None:
    target = await db.get_user(target_user_id)
    if not target:
        return
    for admin in await db.list_admins():
        if admin["user_id"] == target_user_id:
            continue
        await send_request_to_admin(admin["user_id"], target)


# ---------------------------------------------------------------------------
# Решение по заявке: один админ решает — уведомления остальных редактируются
# ---------------------------------------------------------------------------

async def process_decision(cb: CallbackQuery, approve: bool) -> None:
    admin = await db.get_user(cb.from_user.id)
    if not admin or admin["role"] not in ("admin", "main_admin"):
        await cb.answer("Недостаточно прав.", show_alert=True)
        return
    try:
        target_id = int(cb.data.split(":", 1)[1])
    except (IndexError, ValueError):
        await cb.answer()
        return

    target = await db.get_user(target_id)
    if not target or target["status"] != "pending":
        await cb.answer("Заявка уже обработана.", show_alert=True)
        try:
            await cb.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        return

    new_status = "approved" if approve else "rejected"
    await db.update_status(target_id, new_status)

    decision_line = (
        f"Решение: {'✅ Одобрено' if approve else '❌ Отклонено'} "
        f"админом {display_name(admin)}"
    )
    final_text = f"{request_text(target)}\n\n{decision_line}"

    for row in await db.get_pending_messages(target_id):
        try:
            await bot.edit_message_text(
                chat_id=row["admin_id"],
                message_id=row["message_id"],
                text=final_text,
                reply_markup=None,
            )
        except Exception:
            pass
    await db.clear_pending(target_id)

    if approve:
        try:
            await bot.send_message(target_id, "✅ Ваша заявка одобрена! Добро пожаловать!")
            await send_main_menu(target_id, target)
        except Exception as exc:
            logger.warning("Не удалось уведомить пользователя %s: %s", target_id, exc)
    else:
        try:
            await bot.send_message(target_id, "❌ Ваша заявка отклонена администратором.")
        except Exception as exc:
            logger.warning("Не удалось уведомить пользователя %s: %s", target_id, exc)

    await cb.answer("✅ Одобрено" if approve else "❌ Отклонено")


@router.callback_query(F.data.startswith("approve:"))
async def on_approve(cb: CallbackQuery):
    await process_decision(cb, approve=True)


@router.callback_query(F.data.startswith("reject:"))
async def on_reject(cb: CallbackQuery):
    await process_decision(cb, approve=False)


# ---------------------------------------------------------------------------
# Главное меню
# ---------------------------------------------------------------------------

@router.message(F.text == "🚀 Старт")
async def start_generation(message: Message, state: FSMContext):
    user = await db.get_user(message.from_user.id)
    if not user:
        return
    # Шаг 1: проверка лимита (только для роли user)
    if user["role"] == "user":
        used = await db.get_monthly_count(user["user_id"])
        if used >= user["monthly_limit"]:
            await message.answer("Лимит на этот месяц исчерпан. Обновление 1-го числа.")
            return
    await state.clear()
    # Шаг 2: выбор качества
    await message.answer(
        "Выберите качество результата:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🖼 1K (стандарт)", callback_data="quality:1K"),
            InlineKeyboardButton(text="✨ 2K (высокая чёткость)", callback_data="quality:2K"),
        ]]),
    )


@router.callback_query(F.data.startswith("quality:"))
async def quality_chosen(cb: CallbackQuery, state: FSMContext):
    resolution = cb.data.split(":", 1)[1]
    if resolution not in ("1K", "2K"):
        await cb.answer()
        return
    await state.update_data(resolution=resolution)
    await state.set_state(GenStates.waiting_photo)
    await cb.answer(f"Качество: {resolution}")
    try:
        await cb.message.edit_text(f"Качество: {resolution}")
    except Exception:
        pass
    # Шаг 3
    await cb.message.answer(
        "Шаг 1 из 2. Сначала скинь своё фото "
        "(лучше крупно лицо при ровном дневном свете, без очков)."
    )


@router.message(GenStates.waiting_photo)
async def got_user_photo(message: Message, state: FSMContext):
    file_id = extract_image_file_id(message)
    if not file_id:
        await message.answer("Пожалуйста, отправьте фото: обычным изображением или документом.")
        return
    await state.update_data(user_photo_file_id=file_id)
    await state.set_state(GenStates.waiting_reference)
    # Шаг 4
    await message.answer(
        "Шаг 2 из 2. Теперь скинь референс — фото с фотосессии, "
        "на которое нужно перенести внешность."
    )


@router.message(GenStates.waiting_reference)
async def got_reference(message: Message, state: FSMContext):
    ref_file_id = extract_image_file_id(message)
    if not ref_file_id:
        await message.answer(
            "Пожалуйста, отправьте фото референса (обычным фото или документом)."
        )
        return

    data = await state.get_data()
    user_photo_file_id = data.get("user_photo_file_id")
    resolution = data.get("resolution") or "1K"
    await state.clear()

    # Шаг 5: скачивание обоих файлов и генерация
    status_msg = await message.answer("⏳ Генерирую фото...")
    try:
        user_bytes = await download_file_bytes(user_photo_file_id)
        ref_bytes = await download_file_bytes(ref_file_id)
    except Exception as exc:
        logger.warning("Не удалось скачать файлы: %s", exc)
        await status_msg.edit_text("Не удалось скачать фото. Попробуйте ещё раз.")
        await show_main_menu(message)
        return

    try:
        result = await generate_first_pass(user_bytes, ref_bytes, resolution)
    except Exception as exc:
        logger.warning("Генерация не удалась: %s", exc)
        await status_msg.edit_text(
            "Произошла ошибка при генерации. Попытка не потрачена — попробуйте ещё раз."
        )
        await show_main_menu(message)
        return

    token = uuid.uuid4().hex[:8]
    try:
        sent = await message.answer_document(
            BufferedInputFile(result, filename="result.png"),
            caption="✅ Готово!",
            reply_markup=result_buttons_kb(token),
        )
        generated_doc_file_id = sent.document.file_id
    except Exception as exc:
        logger.warning("Не удалось отправить результат: %s", exc)
        await status_msg.edit_text("Не удалось отправить результат. Попробуйте ещё раз.")
        await show_main_menu(message)
        return

    # Шаг 6: счётчик +1 только при успехе и только для роли user
    current = await db.get_user(message.from_user.id)
    if current and current["role"] == "user":
        await db.increment_usage(message.from_user.id)

    await state.update_data(
        user_photo_file_id=user_photo_file_id,
        generated_doc_file_id=generated_doc_file_id,
        refined=False,
        token=token,
    )
    try:
        await status_msg.delete()
    except Exception:
        pass


@router.callback_query(F.data.startswith("done:"))
async def on_done(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if data.get("token") != cb.data.split(":", 1)[1]:
        await cb.answer("Этот результат устарел.", show_alert=True)
        try:
            await cb.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        return
    # Шаг 8: кнопки убираются, возврат в главное меню
    await cb.answer()
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await state.clear()
    await show_main_menu(cb.message)


@router.callback_query(F.data.startswith("refine:"))
async def on_refine(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    token = cb.data.split(":", 1)[1]
    if data.get("token") != token:
        await cb.answer("Этот результат устарел.", show_alert=True)
        try:
            await cb.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        return
    # Шаг 7: доработка доступна строго 1 раз
    if data.get("refined"):
        await cb.answer("Доработка уже использована для этого фото.", show_alert=True)
        return
    await cb.answer()
    # Сначала — выбор пола для точной подгонки черт лица
    try:
        await cb.message.edit_reply_markup(reply_markup=gender_kb(token))
    except Exception:
        pass


@router.callback_query(F.data.startswith("gender:"))
async def on_gender_chosen(cb: CallbackQuery, state: FSMContext):
    parts = cb.data.split(":")
    if len(parts) != 3 or parts[1] not in ("male", "female"):
        await cb.answer()
        return
    gender, token = parts[1], parts[2]
    data = await state.get_data()
    if data.get("token") != token:
        await cb.answer("Этот результат устарел.", show_alert=True)
        try:
            await cb.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        return
    if data.get("refined"):
        await cb.answer("Доработка уже использована для этого фото.", show_alert=True)
        return
    # Пол выбран: кнопки убираем, доработку фиксируем (строго 1 раз, без списания попытки)
    await state.update_data(refined=True, gender=gender)
    await cb.answer()
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass

    status_msg = await cb.message.answer("⏳ Отправляю на доработку...")
    try:
        user_bytes = await download_file_bytes(data.get("user_photo_file_id"))
        gen_bytes = await download_file_bytes(data.get("generated_doc_file_id"))
        refined_bytes = await refine_face(user_bytes, gen_bytes, gender=gender)
        await cb.message.answer_document(
            BufferedInputFile(refined_bytes, filename="result_refined.png"),
            caption="✅ Результат доработки",
        )
        try:
            await status_msg.delete()
        except Exception:
            pass
    except Exception as exc:
        logger.warning("Доработка не удалась: %s", exc)
        await status_msg.edit_text(
            "Не удалось выполнить доработку. Запустите генерацию заново."
        )
    await state.clear()
    await show_main_menu(cb.message)


@router.callback_query(F.data.startswith("refine_cancel:"))
async def refine_cancel(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    token = cb.data.split(":", 1)[1]
    if data.get("token") != token:
        await cb.answer("Этот результат устарел.", show_alert=True)
        try:
            await cb.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        return
    if data.get("refined"):
        await cb.answer("Доработка уже использована для этого фото.", show_alert=True)
        return
    await cb.answer()
    # Возвращаем исходные кнопки под фото
    try:
        await cb.message.edit_reply_markup(reply_markup=result_buttons_kb(token))
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Баланс и статус
# ---------------------------------------------------------------------------

@router.message(F.text == "👤 Баланс и статус")
async def balance_status(message: Message):
    user = await db.get_user(message.from_user.id)
    if not user:
        return
    if user["role"] == "user":
        used = await db.get_monthly_count(user["user_id"])
        remaining = max(0, user["monthly_limit"] - used)
        await message.answer(
            f"Статус: Пользователь | Осталось фото в этом месяце: {remaining} "
            f"из {user['monthly_limit']} (обновление 1-го числа)"
        )
    elif user["role"] == "admin":
        await message.answer("Статус: Админ | Лимит фото: Безлимит")
    else:
        balance = await get_site_balance()
        await message.answer(
            f"Статус: Главный админ | Лимит фото: Безлимит | Баланс GenAPI: {balance} ₽"
        )


# ---------------------------------------------------------------------------
# Админ-панель
# ---------------------------------------------------------------------------

@router.message(F.text == "👑 Админ-панель")
async def admin_panel(message: Message):
    user = await db.get_user(message.from_user.id)
    if not user or user["role"] not in ("admin", "main_admin"):
        return
    rows = [
        [InlineKeyboardButton(text="🔗 Пригласительная ссылка", callback_data="apanel:invite")],
        [InlineKeyboardButton(text="📥 Показать заявки", callback_data="apanel:requests")],
    ]
    if user["role"] == "main_admin":
        rows.append([
            InlineKeyboardButton(text="👥 Пользователи и лимиты", callback_data="apanel:users")
        ])
    await message.answer(
        "👑 Админ-панель", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
    )


@router.callback_query(F.data == "apanel:invite")
async def panel_invite(cb: CallbackQuery):
    if not await is_admin(cb.from_user.id):
        await cb.answer("Недостаточно прав.", show_alert=True)
        return
    await cb.answer()
    if not config.INVITE_CODE:
        await cb.message.answer("⚠️ INVITE_CODE не задан в переменных окружения.")
        return
    if not BOT_USERNAME:
        await cb.message.answer("⚠️ Не удалось получить username бота.")
        return
    await cb.message.answer(
        "🔗 Пригласительная ссылка:\n"
        f"https://t.me/{BOT_USERNAME}?start={config.INVITE_CODE}"
    )


@router.callback_query(F.data == "apanel:requests")
async def panel_requests(cb: CallbackQuery):
    if not await is_admin(cb.from_user.id):
        await cb.answer("Недостаточно прав.", show_alert=True)
        return
    await cb.answer()
    pending = await db.list_users("pending")
    if not pending:
        await cb.message.answer("Нет новых заявок.")
        return
    await cb.message.answer(f"Заявок в ожидании: {len(pending)}")
    for target in pending:
        await send_request_to_admin(cb.from_user.id, target)


# ---------------------------------------------------------------------------
# Пользователи и лимиты (только main_admin)
# ---------------------------------------------------------------------------

async def users_list_content():
    users = await db.list_users("approved")
    if not users:
        return None, None
    lines = ["👥 Пользователи и лимиты:"]
    for user in users:
        if user["role"] == "user":
            used = await db.get_monthly_count(user["user_id"])
            usage_text = f"{used} / {user['monthly_limit']}"
        else:
            usage_text = "∞"
        icon = {"main_admin": "👑", "admin": "⭐"}.get(user["role"], "👤")
        lines.append(
            f"{icon} {display_name(user)} (ID {user['user_id']}) — "
            f"{role_label(user['role'])}, расход: {usage_text}"
        )
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=f"👤 {display_name(user)}", callback_data=f"user:{user['user_id']}"
        )]
        for user in users
    ])
    return "\n".join(lines), keyboard


async def user_card_content(target_id: int):
    target = await db.get_user(target_id)
    if not target or target["status"] != "approved":
        return None, None
    if target["role"] == "user":
        used = await db.get_monthly_count(target_id)
        usage_text = f"{used} / {target['monthly_limit']}"
    else:
        usage_text = "∞"
    username = f"@{target['username']}" if target.get("username") else "—"
    text = (
        "👤 Карточка пользователя\n"
        f"Имя: {target.get('full_name') or '—'}\n"
        f"Username: {username}\n"
        f"ID: {target_id}\n"
        f"Роль: {role_label(target['role'])}\n"
        f"Расход за месяц: {usage_text}"
    )
    rows = []
    if target["role"] == "user":
        rows.append([
            InlineKeyboardButton(text="➕ +1 к лимиту", callback_data=f"limit:{target_id}:1"),
            InlineKeyboardButton(text="➕ +3 к лимиту", callback_data=f"limit:{target_id}:3"),
        ])
        rows.append([
            InlineKeyboardButton(text="➖ -1 от лимита", callback_data=f"limit:{target_id}:-1"),
            InlineKeyboardButton(text="✏️ Задать число", callback_data=f"limit:set:{target_id}"),
        ])
    if target_id != config.MAIN_ADMIN_ID:
        if target["role"] == "user":
            rows.append([
                InlineKeyboardButton(
                    text="⭐ Назначить админом", callback_data=f"role:{target_id}:admin"
                )
            ])
        elif target["role"] == "admin":
            rows.append([
                InlineKeyboardButton(text="⬇️ Снять админа", callback_data=f"role:{target_id}:user")
            ])
        rows.append([
            InlineKeyboardButton(text="🗑 Удалить пользователя", callback_data=f"del:{target_id}")
        ])
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="apanel:users")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def render_user_card(message: Message, target_id: int) -> None:
    text, keyboard = await user_card_content(target_id)
    if text is None:
        await message.edit_text("Пользователь не найден или доступ закрыт.")
        return
    await message.edit_text(text, reply_markup=keyboard)


async def edit_user_card(chat_id: int, message_id: int, target_id: int) -> None:
    text, keyboard = await user_card_content(target_id)
    if text is None:
        return
    try:
        await bot.edit_message_text(
            chat_id=chat_id, message_id=message_id, text=text, reply_markup=keyboard
        )
    except Exception:
        pass


@router.callback_query(F.data == "apanel:users")
async def panel_users(cb: CallbackQuery):
    if not await is_main_admin(cb.from_user.id):
        await cb.answer("Недостаточно прав.", show_alert=True)
        return
    await cb.answer()
    text, keyboard = await users_list_content()
    if text is None:
        await cb.message.edit_text("Список пользователей пуст.")
        return
    await cb.message.edit_text(text, reply_markup=keyboard)


@router.callback_query(F.data.startswith("user:"))
async def user_card_cb(cb: CallbackQuery):
    if not await is_main_admin(cb.from_user.id):
        await cb.answer("Недостаточно прав.", show_alert=True)
        return
    try:
        target_id = int(cb.data.split(":", 1)[1])
    except (IndexError, ValueError):
        await cb.answer()
        return
    await cb.answer()
    await render_user_card(cb.message, target_id)


@router.callback_query(F.data.startswith("limit:"))
async def limit_cb(cb: CallbackQuery, state: FSMContext):
    if not await is_main_admin(cb.from_user.id):
        await cb.answer("Недостаточно прав.", show_alert=True)
        return
    rest = cb.data.split(":", 1)[1]

    if rest.startswith("set:"):
        try:
            target_id = int(rest.split(":", 1)[1])
        except (IndexError, ValueError):
            await cb.answer()
            return
        target = await db.get_user(target_id)
        if not target or target["role"] != "user":
            await cb.answer("Лимит задаётся только для роли «Пользователь».", show_alert=True)
            return
        await state.set_state(LimitInputState.waiting_number)
        await state.update_data(
            target_id=target_id,
            card_chat_id=cb.message.chat.id,
            card_message_id=cb.message.message_id,
        )
        await cb.answer()
        await cb.message.answer(
            f"✏️ Введите новый месячный лимит для {display_name(target)} "
            "(целое число от 0 до 100000):"
        )
        return

    try:
        target_id_str, delta_str = rest.split(":", 1)
        target_id = int(target_id_str)
        delta = int(delta_str)
    except (IndexError, ValueError):
        await cb.answer()
        return
    target = await db.get_user(target_id)
    if not target or target["role"] != "user":
        await cb.answer("Лимит задаётся только для роли «Пользователь».", show_alert=True)
        return
    new_limit = max(0, target["monthly_limit"] + delta)
    await db.set_limit(target_id, new_limit)
    await cb.answer(f"Новый лимит: {new_limit}")
    await render_user_card(cb.message, target_id)


@router.message(LimitInputState.waiting_number)
async def limit_input(message: Message, state: FSMContext):
    raw = (message.text or "").strip()
    try:
        value = int(raw)
        if not 0 <= value <= 100000:
            raise ValueError
    except ValueError:
        await message.answer("Введите целое число от 0 до 100000.")
        return
    data = await state.get_data()
    target_id = int(data.get("target_id", 0))
    await state.clear()
    await db.set_limit(target_id, value)
    await message.answer(f"✅ Лимит обновлён: {value}.")
    await edit_user_card(data.get("card_chat_id"), data.get("card_message_id"), target_id)


@router.callback_query(F.data.startswith("role:"))
async def role_cb(cb: CallbackQuery):
    if not await is_main_admin(cb.from_user.id):
        await cb.answer("Недостаточно прав.", show_alert=True)
        return
    try:
        _, target_id_str, new_role = cb.data.split(":", 2)
        target_id = int(target_id_str)
    except (IndexError, ValueError):
        await cb.answer()
        return
    if new_role not in ("admin", "user"):
        await cb.answer()
        return
    if target_id == config.MAIN_ADMIN_ID:
        await cb.answer("Нельзя менять роль главного администратора.", show_alert=True)
        return
    await db.set_role(target_id, new_role)
    await cb.answer("Готово.")
    await render_user_card(cb.message, target_id)


@router.callback_query(F.data.startswith("del:"))
async def del_cb(cb: CallbackQuery):
    if not await is_main_admin(cb.from_user.id):
        await cb.answer("Недостаточно прав.", show_alert=True)
        return
    rest = cb.data.split(":", 1)[1]

    if rest.startswith("confirm:"):
        try:
            target_id = int(rest.split(":", 1)[1])
        except (IndexError, ValueError):
            await cb.answer()
            return
        if target_id == config.MAIN_ADMIN_ID:
            await cb.answer("Нельзя удалить главного администратора.", show_alert=True)
            return
        await db.update_status(target_id, "rejected")
        await db.clear_pending(target_id)
        await cb.answer("Пользователь удалён.")
        try:
            await bot.send_message(target_id, "❌ Ваш доступ к боту закрыт администратором.")
        except Exception:
            pass
        await cb.message.edit_text(
            f"🗑 Пользователь (ID {target_id}) удалён — доступ закрыт.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="⬅️ Назад", callback_data="apanel:users"),
            ]]),
        )
        return

    try:
        target_id = int(rest)
    except ValueError:
        await cb.answer()
        return
    if target_id == config.MAIN_ADMIN_ID:
        await cb.answer("Нельзя удалить главного администратора.", show_alert=True)
        return
    await cb.answer()
    await cb.message.edit_text(
        "🗑 Удалить пользователя? Доступ будет закрыт.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✅ Да, удалить", callback_data=f"del:confirm:{target_id}"),
            InlineKeyboardButton(text="❌ Отмена", callback_data=f"user:{target_id}"),
        ]]),
    )


# ---------------------------------------------------------------------------
# Запуск
# ---------------------------------------------------------------------------

async def on_startup() -> None:
    global BOT_USERNAME
    await db.init_db()
    if config.MAIN_ADMIN_ID:
        await db.ensure_main_admin(config.MAIN_ADMIN_ID)
    else:
        logger.warning("MAIN_ADMIN_ID не задан — главный администратор не настроен")
    me = await bot.get_me()
    BOT_USERNAME = me.username
    logger.info("Бот запущен: @%s", BOT_USERNAME)


dp.startup.register(on_startup)


async def main() -> None:
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot, allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Бот остановлен")
