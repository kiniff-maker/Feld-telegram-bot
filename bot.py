

import asyncio
import os
from datetime import datetime
from zoneinfo import ZoneInfo
from typing import Optional, Union


import aiosqlite
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    Message, CallbackQuery,
    InlineKeyboardMarkup, InlineKeyboardButton,
    LinkPreviewOptions, FSInputFile
)
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "").strip().lstrip("@")
BOT_USERNAME = os.getenv("BOT_USERNAME", "").strip().lstrip("@")
JOIN_LINK = os.getenv("JOIN_LINK", "").strip()
PAYMENT_TEXT = os.getenv("PAYMENT_TEXT", "ЧЕРНОВИК").strip()
TIMEZONE = os.getenv("TIMEZONE", "Europe/Moscow").strip()

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is empty. Put it into .env")

TZ = ZoneInfo(TIMEZONE)
DB_PATH = "bot.sqlite3"

REMINDERS_DIR = "reminders_audio"

# day_of_week: 0=понедельник ... 4=пятница
WEEKDAY_FOLDERS = {
    0: "mon",
    1: "tue",
    2: "wed",
    3: "thu",
    4: "fri",
}

WEEKDAY_TEXTS = {
    0: "Доброе утро! Начинаем неделю с короткой практики. Включайте запись и делайте.",
    1: "Доброе утро! Новая практика уже ждет вас. Включайте запись и делайте.",
    2: "Доброе утро! Новая практика уже ждет вас. Включайте запись и делайте.",
    3: "Доброе утро! Новая практика уже ждет вас. Включайте запись и делайте.",
    4: "Доброе утро! Заканчиваем неделю еще одной практикой. Просто включите запись и делайте.",
}


def get_weekday_audio_path(day_idx: int) -> Optional[str]:
    """Берёт первый аудиофайл из папки соответствующего дня — имя файла не важно."""
    folder = WEEKDAY_FOLDERS.get(day_idx)
    if not folder:
        return None
    folder_path = os.path.join(REMINDERS_DIR, folder)
    if not os.path.isdir(folder_path):
        return None
    for filename in sorted(os.listdir(folder_path)):
        if filename.startswith("."):
            continue
        return os.path.join(folder_path, filename)
    return None

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()


# ----------------- DB -----------------

async def db_init():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            full_name TEXT,
            balance INTEGER NOT NULL DEFAULT 0,
            last_checkin_date TEXT DEFAULT NULL,
            notify INTEGER NOT NULL DEFAULT 1,
            ever_had_access INTEGER NOT NULL DEFAULT 0
        )
        """)
        await db.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT
        )
        """)
        # Миграции для уже существующей базы (если колонок ещё нет)
        try:
            await db.execute("ALTER TABLE users ADD COLUMN notify INTEGER NOT NULL DEFAULT 1")
        except Exception:
            pass
        try:
            await db.execute("ALTER TABLE users ADD COLUMN ever_had_access INTEGER NOT NULL DEFAULT 0")
        except Exception:
            pass
        # Проставим флаг тем, у кого баланс уже больше 0
        await db.execute("UPDATE users SET ever_had_access = 1 WHERE balance > 0")
        await db.commit()


async def set_setting(key: str, value: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value)
        )
        await db.commit()


def escape_markdown(text: str) -> str:
    """Экранирует спецсимволы легаси-Markdown Telegram (_, *, `, [),
    чтобы произвольный текст из .env/переменных не ломал парсинг разметки."""
    for ch in ("_", "*", "`", "["):
        text = text.replace(ch, "\\" + ch)
    return text


def weeks_word(n: int) -> str:
    n = abs(n) % 100
    if 11 <= n <= 14:
        return "недель"
    n2 = n % 10
    if n2 == 1:
        return "неделя"
    if 2 <= n2 <= 4:
        return "недели"
    return "недель"


async def get_setting(key: str) -> Optional[str]:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT value FROM settings WHERE key=?", (key,))
        row = await cur.fetchone()
        return row[0] if row else None


async def upsert_user(m: Union[Message, CallbackQuery]):
    u = m.from_user
    if not u:
        return
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
        INSERT INTO users(user_id, username, full_name)
        VALUES(?,?,?)
        ON CONFLICT(user_id) DO UPDATE SET
            username=excluded.username,
            full_name=excluded.full_name
        """, (u.id, u.username or "", u.full_name or ""))
        await db.commit()


async def get_user(user_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT user_id, username, full_name, balance, last_checkin_date, ever_had_access FROM users WHERE user_id=?",
            (user_id,)
        )
        return await cur.fetchone()


async def has_ever_had_access(user_id: int) -> bool:
    row = await get_user(user_id)
    return bool(row[5]) if row else False


async def change_balance(user_id: int, delta: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET balance = MAX(balance + ?, 0) WHERE user_id=?",
            (delta, user_id)
        )
        await db.execute(
            "UPDATE users SET ever_had_access = 1 WHERE user_id=? AND balance > 0",
            (user_id,)
        )
        await db.commit()


async def set_balance(user_id: int, value: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET balance = MAX(?, 0) WHERE user_id=?",
            (value, user_id)
        )
        await db.execute(
            "UPDATE users SET ever_had_access = 1 WHERE user_id=? AND balance > 0",
            (user_id,)
        )
        await db.commit()


async def get_users_with_access():
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT user_id FROM users WHERE balance > 0 AND notify = 1")
        rows = await cur.fetchall()
        return [r[0] for r in rows]


async def get_all_user_ids_with_access():
    """Все, у кого баланс > 0 — без фильтра по notify (для списания баланса)."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT user_id FROM users WHERE balance > 0")
        rows = await cur.fetchall()
        return [r[0] for r in rows]


async def get_users_without_access():
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT user_id FROM users WHERE balance <= 0 AND notify = 1")
        rows = await cur.fetchall()
        return [r[0] for r in rows]


async def set_notify(user_id: int, value: bool):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET notify=? WHERE user_id=?",
            (1 if value else 0, user_id)
        )
        await db.commit()


# ----------------- UI -----------------

def kb_no_access() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🧾 Как оплатить", callback_data="how_pay")],
        [InlineKeyboardButton(text="ℹ️ Помощь", callback_data="help")],
    ])


def kb_channel_button() -> Optional[InlineKeyboardMarkup]:
    # Кнопка в канале убрана по просьбе — сообщения публикуются без кнопки
    return None


def kb_admin_grant(user_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ +1", callback_data=f"grant:{user_id}:1"),
         InlineKeyboardButton(text="➕ +4", callback_data=f"grant:{user_id}:4"),
         InlineKeyboardButton(text="➕ +8", callback_data=f"grant:{user_id}:8")],
        [InlineKeyboardButton(text="🚫 Обнулить", callback_data=f"set0:{user_id}")]
    ])


# ----------------- Helpers -----------------

def is_admin(m: Union[Message, CallbackQuery]) -> bool:
    u = m.from_user
    if not u:
        return False
    return (u.username or "").lower() == ADMIN_USERNAME.lower()


# ----------------- USER HANDLERS (private) -----------------

@dp.callback_query(F.data == "schedule")
async def schedule(cb: CallbackQuery):
    text = (
        "🗓 Расписание занятий\n\n"
        "Воскресенье (30 августа) 09:00 по Мск\n"
        "Тема урока: \n\n"
        "Понедельник (31 августа) 21:30 по Мск\n"
        "Тема урока: \n\n"
        "Чтобы записаться на урок, напишите мне @antoninasterina"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="5 минут в день", callback_data="five_minutes"),
        ],
        [
            InlineKeyboardButton(text="📦 Мой баланс", callback_data="my_balance"),
            InlineKeyboardButton(text="🧾 Как оплатить", callback_data="how_pay"),
        ],
        [
            InlineKeyboardButton(text="ℹ️ Помощь", callback_data="help"),
        ],
    ])
    await cb.message.answer(text, reply_markup=kb)
    await cb.answer()

WEEKDAY_NAMES = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница"]


async def send_weekly_practice_list(chat_id: int):
    today_wd = datetime.now(TZ).weekday()  # 0=пн ... 6=вс
    last_day = min(today_wd, 4)  # на выходных показываем всю неделю (пн-пт)

    await bot.send_message(chat_id, "🎧 Практики этой недели:")

    for day_idx in range(0, last_day + 1):
        audio_path = get_weekday_audio_path(day_idx)
        if not audio_path:
            continue
        try:
            await bot.send_audio(
                chat_id,
                audio=FSInputFile(audio_path),
                caption=WEEKDAY_NAMES[day_idx]
            )
        except Exception as e:
            print(f"[practice] Не смог отправить {WEEKDAY_NAMES[day_idx]} пользователю {chat_id}: {e}")


@dp.callback_query(F.data == "five_minutes")
async def five_minutes(cb: CallbackQuery):
    await upsert_user(cb)
    row = await get_user(cb.from_user.id)
    bal = row[3] if row else 0

    if bal > 0:
        # Доступ есть — сразу открываем практику, минуя промежуточный экран
        await send_weekly_practice_list(cb.from_user.id)
        await cb.message.answer("Хорошей практики! 🌿", reply_markup=kb_private_menu_no_five_minutes())
        await cb.answer()
        return

    text = "[ТЕКСТ про «5 минут в день»]"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Практиковать", callback_data="practice")],
        [InlineKeyboardButton(text="🧾 Оплатить", callback_data="how_pay")],
        [InlineKeyboardButton(text="ℹ️ Помощь", callback_data="help")],
        [InlineKeyboardButton(text="◀️ Вернуться в основное меню", callback_data="back_menu")],
    ])
    await cb.message.answer(text, reply_markup=kb)
    await cb.answer()


@dp.callback_query(F.data == "practice")
async def practice(cb: CallbackQuery):
    await upsert_user(cb)
    row = await get_user(cb.from_user.id)
    bal = row[3] if row else 0
    if bal <= 0:
        await cb.message.answer(
            "Доступ к практике сейчас закрыт: на балансе *0* недель.\n"
            "Оплатите участие и напишите администратору — мы откроем вам доступ.",
            parse_mode="Markdown",
            reply_markup=kb_no_access()
        )
    else:
        await send_weekly_practice_list(cb.from_user.id)
        await cb.message.answer("Хорошей практики! 🌿", reply_markup=kb_private_menu_no_five_minutes())
    await cb.answer()

@dp.callback_query(F.data == "how_pay")
async def how_pay(cb: CallbackQuery):
    await upsert_user(cb)
    safe_payment_text = escape_markdown(PAYMENT_TEXT)
    txt = (
        "💳 *Оплата участия*\n\n"
        f"{safe_payment_text}\n\n"
        "Пришлите мне ([вот сюда](https://t.me/antoninasterina)) скриншот об оплате и я открою вам доступ"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="5 минут в день", callback_data="five_minutes"),
            InlineKeyboardButton(text="🗓 Занятия в группе", callback_data="schedule"),
        ],
        [
            InlineKeyboardButton(text="📦 Мой баланс", callback_data="my_balance"),
            InlineKeyboardButton(text="ℹ️ Помощь", callback_data="help"),
        ],
    ])
    await cb.message.answer(
        txt,
        parse_mode="Markdown",
        reply_markup=kb,
        link_preview_options=LinkPreviewOptions(is_disabled=True)
    )
    await cb.answer()


@dp.message(Command("whois"))
async def whois_cmd(m: Message):
    # Работает только в личке с ботом
    if m.chat.type != "private":
        return

    u = m.from_user
    if not u:
        return

    text = (
        "Ваши данные:\n\n"
        f"Имя: {u.full_name}\n"
        f"Username: @{u.username if u.username else '—'}\n"
        f"user_id: {u.id}"
    )

    await m.answer(text)  # без Markdown, чтобы не было ошибок


@dp.message(CommandStart())
async def start(m: Message):
    await upsert_user(m)
    text = (
        "Привет! Это бот занятий по методу Фельденкрайза\n"
        "Занятия веду я, Антонина Стерина\n\n"
        "В этом боте вы можете\n"
        "почитать о том, что такое мини-практики «5 минут в день»\n"
        "посмотреть расписание онлайн-группы\n"
        "оплатить участие в неделе мини-практик\n\n"
        "Как только вы оплатите участие в неделе мини-практик, этот бот начнет присылать вам по утрам будних дней аудио с мини-практиками\n\n"
        "А еще вы можете почитать канал [Тело как инструмент](https://t.me/use_your_gift) о том, как жить и выходить на сцену, играть легко, в полную силу и в кайф\n\n"
        "ИЛИ\n\n"
        "Написать [мне](https://t.me/antoninasterina), чтобы начать заниматься со мной индивидуально"
    )
    await m.answer(
        text,
        parse_mode="Markdown",
        reply_markup=kb_private_menu(),
        link_preview_options=LinkPreviewOptions(is_disabled=True)
    )


@dp.message(Command("stop"))
async def stop_cmd(m: Message):
    if m.chat.type != "private":
        return
    await upsert_user(m)
    await set_notify(m.from_user.id, False)
    await m.answer(
        "Уведомления и напоминалки отключены 🔕\n"
        "Бот по-прежнему работает — меню и кнопки доступны как обычно.\n"
        "Чтобы снова получать напоминалки, напишите /resume."
    )


@dp.message(Command("resume"))
async def resume_cmd(m: Message):
    if m.chat.type != "private":
        return
    await upsert_user(m)
    await set_notify(m.from_user.id, True)
    await m.answer("Уведомления и напоминалки снова включены 🔔")


@dp.callback_query(F.data == "my_balance")
async def my_balance(cb: CallbackQuery):
    await upsert_user(cb)
    row = await get_user(cb.from_user.id)
    bal = row[3] if row else 0
    if bal > 0:
        txt = (
            f"Ваш баланс: *{bal}* {weeks_word(bal)}\n"
            "Статус доступа: *АКТИВЕН ✅*"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text="5 минут в день", callback_data="five_minutes"),
                InlineKeyboardButton(text="🗓 Занятия в группе", callback_data="schedule"),
            ],
            [
                InlineKeyboardButton(text="🧾 Как оплатить", callback_data="how_pay"),
                InlineKeyboardButton(text="ℹ️ Помощь", callback_data="help"),
            ],
        ])
    else:
        txt = (
            "Ваш баланс: *0*\n"
            "Оплатите участие (кнопка «Как оплатить»), чтобы получить доступ к мини-практикам"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text="🧾 Как оплатить", callback_data="how_pay"),
                InlineKeyboardButton(text="Что такое 5 минут в день", callback_data="five_minutes"),
            ],
            [
                InlineKeyboardButton(text="🗓 Занятия в группе", callback_data="schedule"),
                InlineKeyboardButton(text="ℹ️ Помощь", callback_data="help"),
            ],
        ])
    await cb.message.answer(txt, parse_mode="Markdown", reply_markup=kb)
    await cb.answer()


@dp.callback_query(F.data == "back_menu")
async def back_menu(cb: CallbackQuery):
    await cb.message.answer("Главное меню 🗂", reply_markup=kb_private_menu())
    await cb.answer()


@dp.callback_query(F.data == "help")
async def help_handler(cb: CallbackQuery):
    text = (
        "Если возникли проблемы, напишите мне "
        "[напрямую](https://t.me/antoninasterina)"
    )
    await cb.message.answer(
        text,
        parse_mode="Markdown",
        reply_markup=kb_private_menu(),
        link_preview_options=LinkPreviewOptions(is_disabled=True)
    )
    await cb.answer()



# ----------------- ADMIN (private) -----------------

@dp.message(Command("test_reminder"))
async def admin_test_reminder_cmd(m: Message):
    """
    /test_reminder — прогнать рассылку «5 минут в день» прямо сейчас (для теста)
    """
    if not is_admin(m):
        return
    await job_weekday_practice_reminder()
    await m.reply("Готово ✅ Рассылка отправлена всем с доступом.")


@dp.message(Command("test_week_reminder"))
async def admin_test_week_reminder_cmd(m: Message):
    """
    /test_week_reminder — прогнать напоминалку об окончании недели прямо сейчас (для теста)
    """
    if not is_admin(m):
        return
    await job_week_finished_reminder()
    await m.reply("Готово ✅ Напоминалка об окончании недели отправлена всем с доступом.")


@dp.message(Command("test_sunday_reminder"))
async def admin_test_sunday_reminder_cmd(m: Message):
    """
    /test_sunday_reminder — прогнать воскресную анонс-напоминалку прямо сейчас (для теста)
    """
    if not is_admin(m):
        return
    await job_sunday_evening_reminder()
    await m.reply("Готово ✅ Напоминалка отправлена всем БЕЗ доступа.")


@dp.message(Command("test_balance_decrement"))
async def admin_test_balance_decrement_cmd(m: Message):
    """
    /test_balance_decrement — прогнать еженедельное списание 1 недели прямо сейчас (для теста)
    """
    if not is_admin(m):
        return
    await job_weekly_balance_decrement()
    await m.reply("Готово ✅ У всех с доступом списана 1 неделя.")


@dp.message(Command("access_list"))
async def admin_access_list_cmd(m: Message):
    """
    /access_list — показать всех, у кого сейчас есть доступ (баланс > 0)
    """
    if not is_admin(m):
        return

    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT user_id, username, full_name, balance FROM users WHERE balance > 0 ORDER BY full_name"
        )
        rows = await cur.fetchall()

    if not rows:
        await m.reply("Сейчас ни у кого нет доступа (баланс > 0).")
        return

    lines = ["👥 С доступом сейчас:\n"]
    for user_id, username, full_name, balance in rows:
        uname = f"@{username}" if username else "—"
        lines.append(f"{full_name or '—'} ({uname}) — {balance} {weeks_word(balance)}")

    await m.reply("\n".join(lines))


@dp.message(Command("grant"))
async def admin_grant_cmd(m: Message):
    """
    /grant USER_ID AMOUNT
    пример: /grant 123456789 4
    """
    if not is_admin(m):
        return
    parts = (m.text or "").split()
    if len(parts) != 3:
        await m.reply("Формат: /grant USER_ID AMOUNT\nПример: /grant 123456789 4")
        return
    try:
        user_id = int(parts[1])
        amount = int(parts[2])
    except ValueError:
        await m.reply("USER_ID и AMOUNT должны быть числами.")
        return

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT OR IGNORE INTO users(user_id, username, full_name, balance) VALUES(?,?,?,0)",
            (user_id, "", "")
        )
        await db.commit()

    await change_balance(user_id, amount)
    row = await get_user(user_id)
    bal = row[3] if row else 0

    await m.reply(f"Готово ✅ Начислено {amount} {weeks_word(amount)}. Новый баланс: {bal} {weeks_word(bal)}")

    try:
        await bot.send_message(
            user_id,
            f"Вам начислено *{amount}* {weeks_word(amount)} ✅\nТеперь вы можете попасть на занятие через «5 минут в день».",
            parse_mode="Markdown",
            reply_markup=kb_private_menu()
        )
    except Exception:
        await m.reply("Не смог(ла) написать пользователю в личку — он/она ещё не нажал(а) /start у бота.")


@dp.message(Command("set0"))
async def admin_set0_cmd(m: Message):
    """
    /set0 USER_ID
    """
    if not is_admin(m):
        return
    parts = (m.text or "").split()
    if len(parts) != 2:
        await m.reply("Формат: /set0 USER_ID\nПример: /set0 123456789")
        return
    try:
        user_id = int(parts[1])
    except ValueError:
        await m.reply("USER_ID должен быть числом.")
        return
    await set_balance(user_id, 0)
    await m.reply("Готово ✅ Баланс обнулён.")


@dp.callback_query(F.data.startswith("grant:"))
async def admin_grant_btn(cb: CallbackQuery):
    if not is_admin(cb):
        await cb.answer("Недостаточно прав", show_alert=True)
        return
    _, user_id_str, amount_str = cb.data.split(":")
    user_id = int(user_id_str)
    amount = int(amount_str)

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT OR IGNORE INTO users(user_id, username, full_name, balance) VALUES(?,?,?,0)",
            (user_id, "", "")
        )
        await db.commit()

    await change_balance(user_id, amount)
    row = await get_user(user_id)
    bal = row[3] if row else 0

    await cb.message.answer(f"Готово ✅ Начислено {amount} {weeks_word(amount)}. Новый баланс: {bal} {weeks_word(bal)}")

    try:
        await bot.send_message(
            user_id,
            f"Вам начислено *{amount}* {weeks_word(amount)} ✅\nТеперь вы можете попасть на занятие через «5 минут в день».",
            parse_mode="Markdown",
            reply_markup=kb_private_menu()
        )
    except Exception:
        pass

    await cb.answer("Начислено ✅")


@dp.callback_query(F.data.startswith("set0:"))
async def admin_set0_btn(cb: CallbackQuery):
    if not is_admin(cb):
        await cb.answer("Недостаточно прав", show_alert=True)
        return
    user_id = int(cb.data.split(":")[1])
    await set_balance(user_id, 0)
    await cb.message.answer("Готово ✅ Баланс обнулён.")
    await cb.answer()


# ----------------- CHANNEL: connect channel id -----------------
# В канале апдейты приходят как channel_post. Тут просто ловим текст "/setchat".

@dp.channel_post()
async def channel_post_handler(m: Message):
    # Если админ канала написал /setchat, запоминаем id канала
    if (m.text or "").strip() == "/setchat":
        await set_setting("CHANNEL_ID", str(m.chat.id))
        await bot.send_message(m.chat.id, "Готово ✅ Я запомнил этот канал для напоминаний.")
        return


# ----------------- SCHEDULER JOBS (send to channel) -----------------

async def post_channel(text: str):
    channel_id = await get_setting("CHANNEL_ID")
    if not channel_id:
        return
    try:
        await bot.send_message(int(channel_id), text, parse_mode="Markdown", reply_markup=kb_channel_button())
    except Exception:
        # обычно это права/бот не админ канала
        pass


async def job_weekday_practice_reminder():
    today = datetime.now(TZ).weekday()  # 0=пн ... 6=вс
    text = WEEKDAY_TEXTS.get(today)
    if not text:
        return

    audio_path = get_weekday_audio_path(today)
    if not audio_path:
        print(f"[reminder] Аудиофайл на сегодня не найден (day_idx={today})")
        return

    user_ids = await get_users_with_access()

    for user_id in user_ids:
        try:
            await bot.send_audio(
                user_id,
                audio=FSInputFile(audio_path),
                caption=text
            )
        except Exception as e:
            print(f"[reminder] Не смог отправить пользователю {user_id}: {e}")


async def job_week_finished_reminder():
    text = (
        "Поздравляю! Вы закончили неделю мини-практик!\n\n"
        "*Что дальше?*\n\n"
        "Оплатите участие в практиках следующей недели.\n\n"
        "Или приходите на урок в группу."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="📦 Проверить баланс", callback_data="my_balance"),
            InlineKeyboardButton(text="🗓 Занятия в группе", callback_data="schedule"),
        ],
        [
            InlineKeyboardButton(text="🧾 Как оплатить", callback_data="how_pay"),
            InlineKeyboardButton(text="ℹ️ Помощь", callback_data="help"),
        ],
    ])
    user_ids = await get_users_with_access()
    for user_id in user_ids:
        try:
            await bot.send_message(user_id, text, parse_mode="Markdown", reply_markup=kb)
        except Exception as e:
            print(f"[reminder] Не смог отправить пользователю {user_id}: {e}")


async def job_sunday_evening_reminder():
    text = (
        "Привет! Завтра начинается новая неделя мини-практик! Вы в деле? "
        "Если да, жмите кнопку «Как оплатить» и присоединяйтесь.\n"
        "Если чувствуете в себе готовность к более длинной практике, жмите «Занятия в группе», "
        "выбирайте день и приходите в онлайн-группу.\n\n"
        "Если вы не хотите получать напоминания от бота, нажмите /stop"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🧾 Как оплатить", callback_data="how_pay"),
            InlineKeyboardButton(text="🗓 Занятия в группе", callback_data="schedule"),
        ],
    ])
    # Всем, у кого запущен бот, но НЕ тем, у кого сейчас баланс > 0
    user_ids = await get_users_without_access()
    for user_id in user_ids:
        try:
            await bot.send_message(user_id, text, reply_markup=kb)
        except Exception as e:
            print(f"[reminder] Не смог отправить пользователю {user_id}: {e}")


async def job_weekly_balance_decrement():
    user_ids = await get_all_user_ids_with_access()
    for user_id in user_ids:
        try:
            await change_balance(user_id, -1)
        except Exception as e:
            print(f"[balance] Не смог списать неделю у {user_id}: {e}")


def setup_scheduler() -> AsyncIOScheduler:
    sch = AsyncIOScheduler(timezone=TZ)
    # Списание 1 недели у всех с доступом — воскресенье 01:00 Мск
    sch.add_job(job_weekly_balance_decrement, CronTrigger(day_of_week="sun", hour=1, minute=0))
    # Практика 5 минут в день — будни 09:00 Мск, только тем, у кого есть доступ
    sch.add_job(job_weekday_practice_reminder, CronTrigger(day_of_week="mon-fri", hour=9, minute=0))
    # Итоги недели — суббота 10:00 Мск, тем, у кого есть доступ
    sch.add_job(job_week_finished_reminder, CronTrigger(day_of_week="sat", hour=10, minute=0))
    # Анонс новой недели — воскресенье 20:00 Мск, тем, у кого НЕТ доступа
    sch.add_job(job_sunday_evening_reminder, CronTrigger(day_of_week="sun", hour=20, minute=0))
    return sch

def kb_private_menu_no_five_minutes() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🗓 Занятия в группе", callback_data="schedule"),
        ],
        [
            InlineKeyboardButton(text="📦 Мой баланс", callback_data="my_balance"),
            InlineKeyboardButton(text="🧾 Как оплатить", callback_data="how_pay"),
        ],
        [
            InlineKeyboardButton(text="ℹ️ Помощь", callback_data="help"),
        ],
    ])


def kb_private_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="5 минут в день", callback_data="five_minutes"),
            InlineKeyboardButton(text="🗓 Занятия в группе", callback_data="schedule"),
        ],
        [
            InlineKeyboardButton(text="📦 Мой баланс", callback_data="my_balance"),
            InlineKeyboardButton(text="🧾 Как оплатить", callback_data="how_pay"),
        ],
        [
            InlineKeyboardButton(text="ℹ️ Помощь", callback_data="help"),
        ],
    ])

async def main():
    await db_init()
    sch = setup_scheduler()
    sch.start()
    print("Bot is running... [version: fix-payment-v2]")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())

