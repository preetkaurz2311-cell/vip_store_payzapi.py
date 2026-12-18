import os
import sqlite3
import threading
import time
import math
import uuid
import base64
import io
from datetime import datetime, timedelta

import requests
import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton

# =========================================================
# CONFIGURATION
# =========================================================
TOKEN = os.getenv("BOT_TOKEN")
PAYZAPI_API_KEY = os.getenv("PAYZAPI_API_KEY")

if not TOKEN:
    raise RuntimeError("BOT_TOKEN is missing in Render Environment.")
if not PAYZAPI_API_KEY:
    raise RuntimeError("PAYZAPI_API_KEY is missing in Render Environment.")

bot = telebot.TeleBot(TOKEN)

ADMIN_ID = 8280336928
DEMO_LINK = "https://t.me/+YbsAOLv2JJEwZGE1"
SUPPORT_LINK = "https://t.me/VIPSUPPORRTBOT"

PAYZAPI_BASE = "https://payzapi.in/api/v1"
PAYMENT_PROVIDER = "paytm"
ORDER_EXPIRY_MINUTES = 5
STATUS_CHECK_SECONDS = 15
DB_PATH = os.getenv("DB_PATH", "subscriptions.db")

PLANS = {
    "monthly": ("Monthly", 199, 30),
    "three_months": ("3 Monthly", 499, 90),
    "yearly": ("1 Yearly", 999, 365),
}

# =========================================================
# DATABASE
# =========================================================
conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=30)
conn.row_factory = sqlite3.Row
db_lock = threading.RLock()

with db_lock:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS subscriptions (
            user_id INTEGER PRIMARY KEY,
            plan TEXT NOT NULL,
            expiry TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS payment_orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id TEXT UNIQUE NOT NULL,
            user_id INTEGER NOT NULL,
            plan TEXT NOT NULL,
            price INTEGER NOT NULL,
            days INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            payment_url TEXT,
            utr TEXT
        )
    """)
    conn.commit()

# =========================================================
# MESSAGES
# =========================================================
WELCOME_MESSAGE = """
ð¥ WELCOME TO VIP STORE ð¥

Welcome! We're glad to have you here.

â¨ Explore our subscription plans.
ð¯ Check out the demo.
â¡ Get support whenever you need assistance.

ð Select an option below:
"""

VIP_MESSAGE = """
â¡ VIP
âââââââââââââââââââââââ

ð Choose your VIP plan and step into exclusive content âï¸

ð 1 Month â â¹199
ð 3 Months â â¹499 (16% cheaper)
ð 12 Months â â¹999 (58% cheaper)

ð Access our premium video collection
â¡ Instant activation after payment approval
ð Upgrade now and enjoy a true VIP experience.
"""

# =========================================================
# KEYBOARDS
# =========================================================
def main_menu():
    kb = InlineKeyboardMarkup(row_width=2)
    kb.add(
        InlineKeyboardButton("ð Buy Now (UPI)", callback_data="buy"),
        InlineKeyboardButton("ðº DEMO", url=DEMO_LINK),
        InlineKeyboardButton("ð My Plan", callback_data="plan"),
        InlineKeyboardButton("ð¬ Contact Support", url=SUPPORT_LINK),
    )
    return kb


def vip_menu():
    kb = InlineKeyboardMarkup(row_width=1)
    kb.add(
        InlineKeyboardButton("ð Monthly (30 days) â¹199", callback_data="monthly"),
        InlineKeyboardButton("ð 3 Monthly (90 days) â¹499", callback_data="three_months"),
        InlineKeyboardButton("ð 1 Yearly (365 days) â¹999", callback_data="yearly"),
        InlineKeyboardButton("â¬ï¸ Back", callback_data="back"),
    )
    return kb


def payment_menu():
    kb = InlineKeyboardMarkup(row_width=1)
    kb.add(InlineKeyboardButton("â¬ï¸ Back to plans", callback_data="buy"))
    return kb


# =========================================================
# PAYZAPI HELPERS
# =========================================================
def payzapi_headers():
    return {
        "Content-Type": "application/json",
        "x-api-key": PAYZAPI_API_KEY,
    }


def create_payzapi_order(amount, client_order_id, customer_name):
    url = f"{PAYZAPI_BASE}/create"
    payload = {
        "amount": amount,
        "payment_provider": PAYMENT_PROVIDER,
        "client_order_id": client_order_id,
        "customer_name": customer_name[:80],
        "description": "VIP STORE subscription",
        "expiry_minutes": ORDER_EXPIRY_MINUTES,
    }

    response = requests.post(
        url, json=payload, headers=payzapi_headers(), timeout=25
    )
    response.raise_for_status()
    data = response.json()

    # Fail safely if API did not return a usable order identifier.
    order_id = data.get("order_id") or data.get("id")
    if not order_id:
        raise ValueError(f"PayZapi response missing order_id: {data}")

    return str(order_id), data


def check_payzapi_order(order_id):
    response = requests.get(
        f"{PAYZAPI_BASE}/check",
        params={"order_id": order_id},
        headers=payzapi_headers(),
        timeout=20,
    )
    response.raise_for_status()
    return response.json()


def send_qr_or_checkout(chat_id, data, caption):
    # Docs describe qr_image_url and payment_url. Some responses may return
    # a QR data URL instead; support both forms.
    qr_value = (
        data.get("qr_image_url")
        or data.get("qr_code")
        or data.get("qr")
    )
    payment_url = data.get("payment_url") or data.get("checkout_url")

    try:
        if isinstance(qr_value, str) and qr_value.startswith("data:image"):
            encoded = qr_value.split(",", 1)[1]
            image_bytes = base64.b64decode(encoded)
            bot.send_photo(
                chat_id, io.BytesIO(image_bytes),
                caption=caption, reply_markup=payment_menu()
            )
            return

        if isinstance(qr_value, str) and qr_value.startswith(("https://", "http://")):
            bot.send_photo(
                chat_id, qr_value,
                caption=caption, reply_markup=payment_menu()
            )
            return
    except Exception as exc:
        print("QR display error:", exc)

    if payment_url:
        bot.send_message(
            chat_id,
            caption + f"\n\nð Open secure payment page:\n{payment_url}",
            reply_markup=payment_menu(),
            disable_web_page_preview=False,
        )
    else:
        bot.send_message(
            chat_id,
            caption + "\n\nâ ï¸ QR image/payment URL was not returned. "
                      "Please contact support.",
            reply_markup=payment_menu(),
        )


# =========================================================
# SUBSCRIPTION ACTIVATION
# =========================================================
def activate_subscription(order_row, utr=None):
    """Activate once only. Safe to call repeatedly for the same order."""
    user_id = order_row["user_id"]
    now = datetime.now()

    with db_lock:
        current = conn.execute(
            "SELECT status FROM payment_orders WHERE order_id = ?",
            (order_row["order_id"],)
        ).fetchone()

        if not current or current["status"] == "completed":
            return False

        existing = conn.execute(
            "SELECT expiry FROM subscriptions WHERE user_id = ?",
            (user_id,)
        ).fetchone()

        base = now
        if existing:
            try:
                old_expiry = datetime.strptime(
                    existing["expiry"], "%Y-%m-%d %H:%M:%S"
                )
                if old_expiry > now:
                    base = old_expiry
            except ValueError:
                pass

        expiry = base + timedelta(days=order_row["days"])
        expiry_text = expiry.strftime("%Y-%m-%d %H:%M:%S")

        conn.execute("""
            INSERT OR REPLACE INTO subscriptions (user_id, plan, expiry)
            VALUES (?, ?, ?)
        """, (user_id, order_row["plan"], expiry_text))

        conn.execute("""
            UPDATE payment_orders
            SET status = 'completed', utr = ?
            WHERE order_id = ?
        """, (utr, order_row["order_id"]))
        conn.commit()

    try:
        bot.send_message(
            user_id,
            "ð PAYMENT CONFIRMED!\n\n"
            "â Your VIP subscription is now active.\n\n"
            f"ð Plan: {order_row['plan']}\n"
            f"ð° Paid: â¹{order_row['price']}\n"
            f"ð Expiry: {expiry_text}\n\n"
            "Thank you for purchasing VIP!",
            reply_markup=main_menu(),
        )
    except Exception as exc:
        print("User activation message error:", exc)

    try:
        bot.send_message(
            ADMIN_ID,
            "â PAYZAPI PAYMENT VERIFIED\n\n"
            f"Order: {order_row['order_id']}\n"
            f"User ID: {user_id}\n"
            f"Plan: {order_row['plan']}\n"
            f"Amount: â¹{order_row['price']}\n"
            f"UTR: {utr or 'Not supplied'}\n"
            f"Expiry: {expiry_text}",
        )
    except Exception as exc:
        print("Admin notification error:", exc)

    return True


# =========================================================
# CREATE PAYMENT ORDER
# =========================================================
def select_plan(user_id, chat_id, plan_key):
    plan, price, days = PLANS[plan_key]
    client_order_id = f"VIP-{user_id}-{uuid.uuid4().hex[:12].upper()}"

    try:
        order_id, api_data = create_payzapi_order(
            price, client_order_id, f"Telegram User {user_id}"
        )
    except Exception as exc:
        print("PayZapi create order failed:", exc)
        bot.send_message(
            chat_id,
            "â ï¸ Payment gateway order create nahi ho sakeya.\n"
            "Thodi der baad dubara try karo jaan support naal contact karo.",
            reply_markup=vip_menu(),
        )
        return

    created = datetime.now()
    expires = created + timedelta(minutes=ORDER_EXPIRY_MINUTES)

    with db_lock:
        conn.execute("""
            INSERT INTO payment_orders
            (order_id, user_id, plan, price, days, status,
             created_at, expires_at, payment_url)
            VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?)
        """, (
            order_id, user_id, plan, price, days,
            created.strftime("%Y-%m-%d %H:%M:%S"),
            expires.strftime("%Y-%m-%d %H:%M:%S"),
            api_data.get("payment_url") or api_data.get("checkout_url"),
        ))
        conn.commit()

    caption = (
        "ð³ VIP STORE â PAY & BUY PLAN\n\n"
        f"ð Plan: {plan}\n"
        f"ð° Amount: â¹{price}\n"
        f"ð Duration: {days} days\n\n"
        "ð² HOW TO PAY\n"
        "1. Scan this QR or open the payment page.\n"
        "2. Pay the exact amount.\n"
        "3. Wait while payment is verified automatically.\n\n"
        f"ð§¾ Order ID: {order_id}\n"
        "â±ï¸ Validity: 05:00 minutes\n"
        "â Payment status: Waiting for payment\n\n"
        "â ï¸ Pay before the order expires."
    )
    send_qr_or_checkout(chat_id, api_data, caption)


# =========================================================
# PAYMENT STATUS WORKER
# =========================================================
def payment_monitor():
    while True:
        try:
            with db_lock:
                rows = conn.execute("""
                    SELECT * FROM payment_orders
                    WHERE status = 'pending'
                """).fetchall()

            now = datetime.now()

            for row in rows:
                # Ask gateway first: a payment made near expiry may already
                # have been confirmed by the provider.
                try:
                    result = check_payzapi_order(row["order_id"])
                    status = str(result.get("status", "")).lower()

                    if status == "completed":
                        amount = result.get("amount")
                        if amount is not None and float(amount) != float(row["price"]):
                            print("Amount mismatch; not activating:", row["order_id"], amount)
                            continue
                        activate_subscription(row, result.get("utr"))
                        continue

                    if status == "expired":
                        with db_lock:
                            conn.execute(
                                "UPDATE payment_orders SET status='expired' "
                                "WHERE order_id=? AND status='pending'",
                                (row["order_id"],)
                            )
                            conn.commit()
                        try:
                            bot.send_message(
                                row["user_id"],
                                "â YOUR PAYMENT QR HAS EXPIRED.\n\n"
                                "Please return to Buy Now and select your plan again.",
                                reply_markup=main_menu(),
                            )
                        except Exception as exc:
                            print("Expiry message error:", exc)
                        continue

                except Exception as exc:
                    print("PayZapi status check error:", row["order_id"], exc)

                # Local expiry fallback if provider status check is unavailable.
                try:
                    expires_at = datetime.strptime(
                        row["expires_at"], "%Y-%m-%d %H:%M:%S"
                    )
                    if now >= expires_at:
                        with db_lock:
                            conn.execute(
                                "UPDATE payment_orders SET status='expired' "
                                "WHERE order_id=? AND status='pending'",
                                (row["order_id"],)
                            )
                            conn.commit()
                        bot.send_message(
                            row["user_id"],
                            "â YOUR PAYMENT QR HAS EXPIRED.\n\n"
                            "Please return to Buy Now and select your plan again.",
                            reply_markup=main_menu(),
                        )
                except Exception as exc:
                    print("Local expiry error:", exc)

        except Exception as exc:
            print("Payment monitor error:", exc)

        time.sleep(STATUS_CHECK_SECONDS)


# =========================================================
# BOT HANDLERS
# =========================================================
@bot.message_handler(commands=["start"])
def start(message):
    bot.send_message(
        message.chat.id, WELCOME_MESSAGE, reply_markup=main_menu()
    )


@bot.message_handler(commands=["cancel"])
def cancel(message):
    bot.send_message(
        message.chat.id,
        "â Payment process cancelled. Any already-created gateway order "
        "will remain subject to its expiry.",
        reply_markup=main_menu(),
    )


@bot.callback_query_handler(func=lambda call: True)
def callbacks(call):
    chat_id = call.message.chat.id
    message_id = call.message.message_id

    if call.data == "buy":
        bot.answer_callback_query(call.id)
        bot.edit_message_text(
            VIP_MESSAGE, chat_id, message_id, reply_markup=vip_menu()
        )

    elif call.data == "back":
        bot.answer_callback_query(call.id)
        bot.edit_message_text(
            WELCOME_MESSAGE, chat_id, message_id, reply_markup=main_menu()
        )

    elif call.data in PLANS:
        bot.answer_callback_query(call.id, "Creating your payment QR...")
        select_plan(call.from_user.id, chat_id, call.data)

    elif call.data == "plan":
        bot.answer_callback_query(call.id)
        kb = InlineKeyboardMarkup()
        kb.add(InlineKeyboardButton("â¬ï¸ Back", callback_data="home"))

        with db_lock:
            result = conn.execute(
                "SELECT plan, expiry FROM subscriptions WHERE user_id=?",
                (call.from_user.id,)
            ).fetchone()

        if result:
            expiry = datetime.strptime(result["expiry"], "%Y-%m-%d %H:%M:%S")
            remaining = expiry - datetime.now()
            if remaining.total_seconds() > 0:
                days_left = math.ceil(remaining.total_seconds() / 86400)
                msg = (
                    "â ACTIVE SUBSCRIPTION\n\n"
                    f"ð Plan: {result['plan']}\n"
                    f"ð Expiry: {result['expiry']}\n"
                    f"â³ Remaining: {days_left} days"
                )
            else:
                msg = "â YOUR SUBSCRIPTION HAS EXPIRED."
        else:
            msg = "â NO ACTIVE SUBSCRIPTION FOUND.\n\nð Buy a plan to get VIP access."

        bot.send_message(chat_id, msg, reply_markup=kb)

    elif call.data == "home":
        bot.answer_callback_query(call.id)
        bot.send_message(chat_id, WELCOME_MESSAGE, reply_markup=main_menu())

    else:
        bot.answer_callback_query(call.id, "Invalid option!")


# =========================================================
# RUN
# =========================================================
if __name__ == "__main__":
    threading.Thread(target=payment_monitor, daemon=True).start()
    print("VIP STORE BOT STARTED â PayZapi Paytm integration enabled.")
    bot.infinity_polling(skip_pending=True, timeout=30, long_polling_timeout=30)
