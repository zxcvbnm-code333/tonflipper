
import asyncio
import hashlib
import hmac
import html
import json
import logging
import os
import sqlite3
import time
from pathlib import Path
from urllib.parse import parse_qsl

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    Message,
    WebAppInfo,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    CallbackQuery,
)
from dotenv import load_dotenv


# =========================================================
# CONFIG
# =========================================================

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
TON_WALLET_ADDRESS = os.getenv("TON_WALLET_ADDRESS", "").strip()
WEBAPP_URL = os.getenv(
    "WEBAPP_URL",
    "https://scaling-cod-774wjgw6gq66fpq59-8000.app.github.dev/"
).strip()

PORT = int(os.getenv("PORT", "8000"))
DB_PATH = Path(__file__).with_name("ton_flipper.db")

if not BOT_TOKEN:
    raise RuntimeError("В .env отсутствует BOT_TOKEN")

if not ADMIN_ID:
    raise RuntimeError("В .env отсутствует ADMIN_ID")

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("ton_flipper")

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

# Здесь хранится пользователь, которому администратор собирается ответить.
admin_reply_target = None

# Цены в долларах.
MINERS = {
    "mini": {
        "name": "Flipper Mini",
        "price": 4.99,
    },
    "core": {
        "name": "Flipper Core",
        "price": 14.99,
    },
    "plus": {
        "name": "Flipper Plus",
        "price": 19.99,
    },
    "pro": {
        "name": "Flipper Pro",
        "price": 49.99,
    },
    "ultra": {
        "name": "Flipper Ultra",
        "price": 99.99,
    },
}


# =========================================================
# DATABASE
# =========================================================

db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row

db.execute("""
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    username TEXT DEFAULT '',
    first_name TEXT DEFAULT '',
    balance_ton REAL DEFAULT 0,
    promo_balance REAL DEFAULT 0,
    referrer_id INTEGER,
    created_at INTEGER
)
""")

db.execute("""
CREATE TABLE IF NOT EXISTS miners (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    model TEXT NOT NULL,
    name TEXT NOT NULL,
    price REAL NOT NULL,
    quantity INTEGER NOT NULL,
    created_at INTEGER
)
""")

db.execute("""
CREATE TABLE IF NOT EXISTS deposits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    amount_usd REAL NOT NULL,
    amount_ton REAL NOT NULL,
    status TEXT DEFAULT 'pending',
    created_at INTEGER
)
""")

db.execute("""
CREATE TABLE IF NOT EXISTS withdrawals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    amount_usd REAL NOT NULL,
    amount_ton REAL NOT NULL,
    wallet TEXT NOT NULL,
    status TEXT DEFAULT 'pending',
    created_at INTEGER
)
""")

db.execute("""
CREATE TABLE IF NOT EXISTS support_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    message TEXT NOT NULL,
    created_at INTEGER
)
""")

db.execute("""
CREATE TABLE IF NOT EXISTS referral_rewards (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    referrer_id INTEGER NOT NULL,
    deposit_id INTEGER NOT NULL,
    amount_ton REAL NOT NULL,
    created_at INTEGER,
    UNIQUE(deposit_id)
)
""")

db.commit()


def get_user(user_id):
    return db.execute(
        "SELECT * FROM users WHERE user_id = ?",
        (user_id,)
    ).fetchone()


def save_user(user_id, username="", first_name="", referrer_id=None):
    existing = get_user(user_id)

    if existing:
        db.execute(
            """
            UPDATE users
            SET username = ?, first_name = ?
            WHERE user_id = ?
            """,
            (username or "", first_name or "", user_id)
        )
    else:
        if referrer_id == user_id:
            referrer_id = None

        if referrer_id and not get_user(referrer_id):
            referrer_id = None

        db.execute(
            """
            INSERT INTO users
            (user_id, username, first_name, referrer_id, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                user_id,
                username or "",
                first_name or "",
                referrer_id,
                int(time.time())
            )
        )

    db.commit()


# =========================================================
# TELEGRAM MINI APP AUTH
# =========================================================

def validate_init_data(init_data):
    if not init_data:
        return None

    try:
        parsed = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = parsed.pop("hash", None)

        if not received_hash:
            return None

        data_check_string = "\n".join(
            f"{key}={value}"
            for key, value in sorted(parsed.items())
        )

        secret_key = hmac.new(
            b"WebAppData",
            BOT_TOKEN.encode(),
            hashlib.sha256
        ).digest()

        calculated_hash = hmac.new(
            secret_key,
            data_check_string.encode(),
            hashlib.sha256
        ).hexdigest()

        if not hmac.compare_digest(calculated_hash, received_hash):
            return None

        auth_date = int(parsed.get("auth_date", "0"))

        # Не принимаем очень старые данные авторизации.
        if time.time() - auth_date > 86400:
            return None

        user_data = json.loads(parsed.get("user", "{}"))

        if not user_data.get("id"):
            return None

        return user_data

    except Exception:
        logger.exception("Ошибка проверки Telegram initData")
        return None


def get_webapp_user(request):
    init_data = request.headers.get("X-Telegram-Init-Data", "")
    return validate_init_data(init_data)


def require_user(request):
    user = get_webapp_user(request)

    if not user:
        raise web.HTTPUnauthorized(
            text=json.dumps({"error": "Не удалось проверить Telegram"}),
            content_type="application/json"
        )

    save_user(
        int(user["id"]),
        user.get("username", ""),
        user.get("first_name", "")
    )

    return user


def is_admin(user):
    return int(user.get("id", 0)) == ADMIN_ID


# =========================================================
# TON PRICE
# =========================================================

rate_cache = {
    "value": None,
    "updated": 0
}


async def get_ton_rate():
    if rate_cache["value"] and time.time() - rate_cache["updated"] < 60:
        return rate_cache["value"]

    try:
        timeout = aiohttp.ClientTimeout(total=8)

        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                "https://api.coingecko.com/api/v3/simple/price",
                params={
                    "ids": "the-open-network",
                    "vs_currencies": "usd"
                }
            ) as response:
                data = await response.json()

                rate = float(data["the-open-network"]["usd"])

                rate_cache["value"] = rate
                rate_cache["updated"] = time.time()

                return rate

    except Exception:
        logger.exception("Не удалось получить курс TON")

        if rate_cache["value"]:
            return rate_cache["value"]

        return 0


# =========================================================
# BOT COMMANDS
# =========================================================

@dp.message(CommandStart())
async def start_handler(message: Message):
    user_id = message.from_user.id

    parts = (message.text or "").split(maxsplit=1)
    referrer_id = None

    if len(parts) > 1:
        parameter = parts[1].strip()

        if parameter.startswith("ref_"):
            try:
                referrer_id = int(parameter.replace("ref_", "", 1))
            except ValueError:
                referrer_id = None

    save_user(
        user_id,
        message.from_user.username or "",
        message.from_user.first_name or "",
        referrer_id
    )

    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Открыть TON Flipper",
                    web_app=WebAppInfo(url=WEBAPP_URL)
                )
            ]
        ]
    )

    await message.answer(
        "TON Flipper · Облачный кластер TON\n\n"
        "Добро пожаловать! Откройте приложение, "
        "чтобы посмотреть интерфейс и доступные функции.",
        reply_markup=keyboard
    )


@dp.message(Command("id"))
async def id_handler(message: Message):
    await message.answer(f"Твой Telegram ID: {message.from_user.id}")


@dp.message(Command("promo"))
async def promo_command(message: Message):
    if message.from_user.id != ADMIN_ID:
        return

    parts = (message.text or "").split()

    if len(parts) != 3:
        await message.answer(
            "Использование:\n/promo USER_ID СУММА\n\n"
            "Например:\n/promo 123456789 100"
        )
        return

    try:
        target_id = int(parts[1])
        amount = float(parts[2])

        if amount <= 0:
            raise ValueError

    except ValueError:
        await message.answer("Проверь ID и сумму.")
        return

    target = get_user(target_id)

    if not target:
        await message.answer(
            "Пользователь ещё не запускал бота."
        )
        return

    db.execute(
        """
        UPDATE users
        SET promo_balance = promo_balance + ?
        WHERE user_id = ?
        """,
        (amount, target_id)
    )
    db.commit()

    await message.answer(
        f"Промо-баланс пользователя {target_id} "
        f"увеличен на ${amount:.2f}."
    )

    try:
        await bot.send_message(
            target_id,
            f"Твой тестовый промо-баланс пополнен на ${amount:.2f}."
        )
    except Exception:
        pass


# =========================================================
# ADMIN SUPPORT REPLIES
# =========================================================

@dp.callback_query(F.data.startswith("support_reply:"))
async def support_reply_button(callback: CallbackQuery):
    global admin_reply_target

    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Нет доступа.", show_alert=True)
        return

    try:
        target_id = int(callback.data.split(":", 1)[1])
    except ValueError:
        await callback.answer("Ошибка ID пользователя.", show_alert=True)
        return

    admin_reply_target = target_id

    await callback.answer("Можно писать ответ.")

    await callback.message.answer(
        f"Напиши ответ пользователю {target_id} следующим сообщением."
    )


@dp.message()
async def admin_text_handler(message: Message):
    global admin_reply_target

    if message.from_user.id != ADMIN_ID:
        return

    if not admin_reply_target:
        return

    if not message.text:
        await message.answer("Отправь ответ обычным текстом.")
        return

    target_id = admin_reply_target
    admin_reply_target = None

    try:
        await bot.send_message(
            target_id,
            "Ответ поддержки:\n\n" + message.text
        )

        await message.answer("Ответ отправлен пользователю.")

    except Exception as error:
        logger.exception("Не удалось отправить ответ поддержки")
        await message.answer(
            "Не удалось отправить сообщение. "
            "Возможно, пользователь заблокировал бота.\n"
            f"Ошибка: {error}"
        )


# =========================================================
# API HELPERS
# =========================================================

async def json_body(request):
    try:
        return await request.json()
    except Exception:
        raise web.HTTPBadRequest(
            text=json.dumps({"error": "Некорректный JSON"}),
            content_type="application/json"
        )


def json_response(data, status=200):
    return web.json_response(data, status=status)


# =========================================================
# API: CONFIG
# =========================================================

async def api_config(request):
    rate = await get_ton_rate()

    return json_response({
        "wallet": TON_WALLET_ADDRESS,
        "ton_rate": rate,
        "miners": MINERS,
        "deposit_min_usd": 5,
        "withdraw_min_usd": 50,
        "referral_percent": 5
    })


# =========================================================
# API: ME
# =========================================================

async def api_me(request):
    user = require_user(request)
    user_id = int(user["id"])

    row = get_user(user_id)
    rate = await get_ton_rate()

    miners = db.execute(
        """
        SELECT model, name, price, quantity, created_at
        FROM miners
        WHERE user_id = ?
        ORDER BY id DESC
        """,
        (user_id,)
    ).fetchall()

    created_at = row["created_at"] or int(time.time())
    days = max(1, (int(time.time()) - created_at) // 86400 + 1)

    return json_response({
        "id": user_id,
        "username": user.get("username", ""),
        "first_name": user.get("first_name", ""),
        "is_admin": is_admin(user),
        "balance_ton": row["balance_ton"],
        "balance_usd": row["balance_ton"] * rate,
        "promo_balance": row["promo_balance"],
        "days": days,
        "miners": [dict(item) for item in miners]
    })


# =========================================================
# API: WALLET
# =========================================================

async def api_wallet(request):
    require_user(request)

    return json_response({
        "address": TON_WALLET_ADDRESS
    })


# =========================================================
# API: BUY MINER
# =========================================================

async def api_buy(request):
    user = require_user(request)
    user_id = int(user["id"])
    data = await json_body(request)

    model = str(data.get("model", "")).lower()
    quantity = int(data.get("quantity", 1))
    currency = str(data.get("currency", "ton")).lower()

    if model not in MINERS:
        return json_response({"error": "Неизвестный майнер"}, 400)

    if quantity < 1 or quantity > 5:
        return json_response({"error": "Количество должно быть от 1 до 5"}, 400)

    price_usd = MINERS[model]["price"] * quantity
    row = get_user(user_id)

    if currency == "promo":
        if not is_admin(user):
            return json_response(
                {"error": "Промо-баланс доступен только администратору"},
                403
            )

        if row["promo_balance"] < price_usd:
            return json_response({"error": "Недостаточно средств"}, 400)

        db.execute(
            """
            UPDATE users
            SET promo_balance = promo_balance - ?
            WHERE user_id = ?
            """,
            (price_usd, user_id)
        )

    else:
        rate = await get_ton_rate()

        if rate <= 0:
            return json_response({"error": "Не удалось получить курс TON"}, 503)

        price_ton = price_usd / rate

        if row["balance_ton"] < price_ton:
            return json_response({"error": "Недостаточно средств"}, 400)

        db.execute(
            """
            UPDATE users
            SET balance_ton = balance_ton - ?
            WHERE user_id = ?
            """,
            (price_ton, user_id)
        )

    db.execute(
        """
        INSERT INTO miners
        (user_id, model, name, price, quantity, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            user_id,
            model,
            MINERS[model]["name"],
            price_usd,
            quantity,
            int(time.time())
        )
    )

    db.commit()

    return json_response({
        "success": True,
        "message": "Покупка оформлена",
        "model": model,
        "quantity": quantity
    })


# =========================================================
# API: DEPOSIT REQUEST
# =========================================================

async def api_deposit(request):
    user = require_user(request)
    user_id = int(user["id"])
    data = await json_body(request)

    try:
        amount_usd = float(data.get("amount_usd", 0))
    except (TypeError, ValueError):
        return json_response({"error": "Некорректная сумма"}, 400)

    if amount_usd < 5:
        return json_response({"error": "Минимальное пополнение — $5"}, 400)

    rate = await get_ton_rate()

    if rate <= 0:
        return json_response({"error": "Не удалось получить курс TON"}, 503)

    amount_ton = amount_usd / rate

    cursor = db.execute(
        """
        INSERT INTO deposits
        (user_id, amount_usd, amount_ton, created_at)
        VALUES (?, ?, ?, ?)
        """,
        (user_id, amount_usd, amount_ton, int(time.time()))
    )
    db.commit()

    deposit_id = cursor.lastrowid

    try:
        await bot.send_message(
            ADMIN_ID,
            "Новая заявка на пополнение\n\n"
            f"Пользователь: {user_id}\n"
            f"Сумма: ${amount_usd:.2f}\n"
            f"Ориентировочно: {amount_ton:.4f} TON\n"
            f"Заявка: #{deposit_id}\n\n"
            "Проверь транзакцию в блокчейне вручную."
        )
    except Exception:
        logger.exception("Не удалось уведомить администратора")

    return json_response({
        "success": True,
        "id": deposit_id,
        "amount_usd": amount_usd,
        "amount_ton": amount_ton,
        "wallet": TON_WALLET_ADDRESS,
        "message": "Заявка создана. После отправки платежа запроси проверку."
    })


# =========================================================
# API: CHECK DEPOSIT
# =========================================================

async def api_deposit_check(request):
    user = require_user(request)
    user_id = int(user["id"])
    data = await json_body(request)

    try:
        deposit_id = int(data.get("id", 0))
    except (TypeError, ValueError):
        return json_response({"error": "Некорректный номер заявки"}, 400)

    deposit = db.execute(
        """
        SELECT * FROM deposits
        WHERE id = ? AND user_id = ?
        """,
        (deposit_id, user_id)
    ).fetchone()

    if not deposit:
        return json_response({"error": "Заявка не найдена"}, 404)

    if deposit["status"] != "pending":
        return json_response({"error": "Заявка уже обработана"}, 400)

    await bot.send_message(
        ADMIN_ID,
        "Пользователь просит проверить пополнение.\n\n"
        f"ID пользователя: {user_id}\n"
        f"Заявка: #{deposit_id}\n"
        f"Сумма: {deposit['amount_ton']:.4f} TON\n"
        f"Адрес получателя: {TON_WALLET_ADDRESS}\n\n"
        "Проверка блокчейна и зачисление пока выполняются вручную."
    )

    return json_response({
        "success": True,
        "message": "Запрос отправлен администратору. Баланс изменится после проверки."
    })


# =========================================================
# API: WITHDRAW
# =========================================================

async def api_withdraw(request):
    user = require_user(request)
    user_id = int(user["id"])
    data = await json_body(request)

    try:
        amount_usd = float(data.get("amount_usd", 0))
    except (TypeError, ValueError):
        return json_response({"error": "Некорректная сумма"}, 400)

    wallet = str(data.get("wallet", "")).strip()

    if amount_usd < 50:
        return json_response({"error": "Минимальный вывод — $50"}, 400)

    if not wallet:
        return json_response({"error": "Укажи TON-адрес"}, 400)

    rate = await get_ton_rate()

    if rate <= 0:
        return json_response({"error": "Не удалось получить курс TON"}, 503)

    amount_ton = amount_usd / rate

    # Атомарное списание: нельзя создать несколько заявок на одни средства.
    cursor = db.execute(
        """
        UPDATE users
        SET balance_ton = balance_ton - ?
        WHERE user_id = ? AND balance_ton >= ?
        """,
        (amount_ton, user_id, amount_ton)
    )

    if cursor.rowcount == 0:
        db.rollback()
        return json_response({"error": "Недостаточно средств"}, 400)

    db.execute(
        """
        INSERT INTO withdrawals
        (user_id, amount_usd, amount_ton, wallet, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (user_id, amount_usd, amount_ton, wallet, int(time.time()))
    )

    withdrawal_id = db.execute(
        "SELECT last_insert_rowid()"
    ).fetchone()[0]

    db.commit()

    try:
        await bot.send_message(
            ADMIN_ID,
            "Новая заявка на вывод\n\n"
            f"Пользователь: {user_id}\n"
            f"Сумма: ${amount_usd:.2f}\n"
            f"Сумма TON: {amount_ton:.4f}\n"
            f"Адрес: {wallet}\n"
            f"Заявка: #{withdrawal_id}\n\n"
            "Выплата выполняется вручную."
        )
    except Exception:
        logger.exception("Не удалось уведомить администратора")

    return json_response({
        "success": True,
        "message": "Заявка создана и отправлена администратору."
    })


# =========================================================
# API: REFERRAL
# =========================================================

async def api_referral(request):
    user = require_user(request)
    user_id = int(user["id"])

    count = db.execute(
        "SELECT COUNT(*) FROM users WHERE referrer_id = ?",
        (user_id,)
    ).fetchone()[0]

    return json_response({
        "link": f"https://t.me/{(await bot.get_me()).username}?start=ref_{user_id}",
        "count": count,
        "percent": 5
    })


# =========================================================
# API: SUPPORT
# =========================================================

async def api_support(request):
    user = require_user(request)
    user_id = int(user["id"])
    data = await json_body(request)

    message_text = str(data.get("message", "")).strip()

    if not message_text:
        return json_response({"error": "Напиши сообщение"}, 400)

    if len(message_text) > 3000:
        return json_response({"error": "Сообщение слишком длинное"}, 400)

    cursor = db.execute(
        """
        INSERT INTO support_messages
        (user_id, message, created_at)
        VALUES (?, ?, ?)
        """,
        (user_id, message_text, int(time.time()))
    )
    db.commit()

    support_id = cursor.lastrowid

    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Ответить",
                    callback_data=f"support_reply:{user_id}"
                )
            ]
        ]
    )

    safe_message = html.escape(message_text)

    try:
        await bot.send_message(
            ADMIN_ID,
            "Новое сообщение в поддержку\n\n"
            f"Пользователь: {user_id}\n"
            f"Сообщение №{support_id}\n\n"
            f"{safe_message}",
            reply_markup=keyboard
        )
    except Exception:
        logger.exception("Не удалось отправить сообщение поддержки")
        return json_response(
            {"error": "Не удалось отправить сообщение администратору"},
            500
        )

    return json_response({
        "success": True,
        "message": "Сообщение отправлено."
    })


# =========================================================
# API: ADMIN PROMO BALANCE
# =========================================================

async def api_admin_promo(request):
    user = require_user(request)

    if not is_admin(user):
        return json_response({"error": "Нет доступа"}, 403)

    data = await json_body(request)

    try:
        amount = float(data.get("amount", 0))
    except (TypeError, ValueError):
        return json_response({"error": "Некорректная сумма"}, 400)

    if amount <= 0 or amount > 1000000:
        return json_response({"error": "Некорректная сумма"}, 400)

    user_id = int(user["id"])

    db.execute(
        """
        UPDATE users
        SET promo_balance = promo_balance + ?
        WHERE user_id = ?
        """,
        (amount, user_id)
    )
    db.commit()

    row = get_user(user_id)

    return json_response({
        "success": True,
        "promo_balance": row["promo_balance"]
    })


# =========================================================
# HTTP SERVER
# =========================================================

async def index_handler(request):
    index_path = Path(__file__).with_name("index.html")

    if not index_path.exists():
        return web.Response(
            text="index.html не найден",
            status=404
        )

    return web.FileResponse(index_path)


async def health_handler(request):
    return json_response({"status": "ok"})


def create_app():
    app = web.Application()

    app.router.add_get("/", index_handler)
    app.router.add_get("/health", health_handler)

    app.router.add_get("/api/config", api_config)
    app.router.add_get("/api/me", api_me)
    app.router.add_get("/api/wallet", api_wallet)
    app.router.add_post("/api/buy", api_buy)
    app.router.add_post("/api/deposit", api_deposit)
    app.router.add_post("/api/deposit/check", api_deposit_check)
    app.router.add_post("/api/withdraw", api_withdraw)
    app.router.add_get("/api/referral", api_referral)
    app.router.add_post("/api/support", api_support)
    app.router.add_post("/api/admin/promo", api_admin_promo)

    return app


# =========================================================
# START
# =========================================================

async def main():
    app = create_app()

    runner = web.AppRunner(app)
    await runner.setup()

    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()

    logger.info("HTTP server started on port %s", PORT)

    await bot.delete_webhook(drop_pending_updates=True)

    logger.info("Telegram bot started")

    try:
        await dp.start_polling(bot)
    finally:
        await runner.cleanup()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())

