import os, re, json, secrets, logging
from functools import wraps
from flask import Flask, request, jsonify, render_template
import requests
from cryptography.fernet import Fernet
import firebase_admin
from firebase_admin import credentials, db

app = Flask(__name__)
logging.basicConfig(level=logging.INFO)
ADMIN_PASSWORD = os.environ["ADMIN_PASSWORD"]
PUBLIC_URL = os.environ["PUBLIC_URL"].rstrip("/")
DATABASE_URL = os.environ["FIREBASE_DATABASE_URL"]
FERNET = Fernet(os.environ["FERNET_KEY"].encode())

if not PUBLIC_URL.startswith("https://"):
    raise RuntimeError("PUBLIC_URL must be your Render HTTPS URL.")

def init_firebase():
    if firebase_admin._apps:
        return
    raw = os.environ.get("FIREBASE_SERVICE_ACCOUNT_JSON", "").strip()
    if raw:
        try:
            service_account = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError("FIREBASE_SERVICE_ACCOUNT_JSON is not valid JSON.") from exc
        cred = credentials.Certificate(service_account)
    else:
        path = os.environ.get("FIREBASE_SERVICE_ACCOUNT_FILE", "serviceAccountKey.json")
        if not os.path.isfile(path):
            raise RuntimeError("Set FIREBASE_SERVICE_ACCOUNT_JSON in Render environment variables.")
        cred = credentials.Certificate(path)
    firebase_admin.initialize_app(cred, {"databaseURL": DATABASE_URL})

init_firebase()

def admin_required(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        supplied = request.headers.get("X-Admin-Key", "")
        if not secrets.compare_digest(supplied, ADMIN_PASSWORD):
            return jsonify(error="Unauthorized"), 401
        return fn(*args, **kwargs)
    return wrapped

def tg(token, method, payload):
    response = requests.post(
        f"https://api.telegram.org/bot{token}/{method}",
        json=payload, timeout=20
    )
    response.raise_for_status()
    result = response.json()
    if not result.get("ok"):
        raise RuntimeError(result.get("description", "Telegram API error"))
    return result["result"]

def bot_ref(bot_id):
    return db.reference(f"bots/{bot_id}")

def get_bot(bot_id):
    data = bot_ref(bot_id).get()
    if not isinstance(data, dict):
        return None
    try:
        data["token"] = FERNET.decrypt(data["token_enc"].encode()).decode()
        data["id"] = str(bot_id)
        return data
    except Exception:
        app.logger.exception("Could not decrypt bot token for %s", bot_id)
        return None

def state_ref(bot_id, chat_id):
    return db.reference(f"bot_states/{bot_id}/{chat_id}")

def get_state(bot_id, chat_id):
    value = state_ref(bot_id, chat_id).get() or {}
    return value.get("state", ""), value.get("data", {}) or {}

def set_state(bot_id, chat_id, state, data=None):
    state_ref(bot_id, chat_id).set({"state": state, "data": data or {}})

def clear_state(bot_id, chat_id):
    state_ref(bot_id, chat_id).delete()

def send_text(token, chat_id, text, keyboard=None):
    payload = {"chat_id": chat_id, "text": text}
    if keyboard:
        payload["reply_markup"] = keyboard
    tg(token, "sendMessage", payload)

def main_menu():
    return {"keyboard": [[{"text": "Editing"}, {"text": "FF 1v1 Challenge"}]],
            "resize_keyboard": True}

def price_keyboard():
    return {"inline_keyboard": [
        [{"text": "₹80", "callback_data": "price:80"},
         {"text": "₹160", "callback_data": "price:160"}],
        [{"text": "₹800", "callback_data": "price:800"},
         {"text": "Custom amount", "callback_data": "price:custom"}]
    ]}

def save_order(bot, chat_id, user, service, amount, details):
    payload = {
        "bot_id": bot["id"],
        "bot_username": bot["username"],
        "telegram_user_id": str(chat_id),
        "telegram_username": user.get("username", ""),
        "customer_name": " ".join(
            part for part in [user.get("first_name", ""), user.get("last_name", "")] if part
        ),
        "order_type": service,
        "amount": int(amount),
        "details": details,
        "status": "new"
    }
    db.reference(f"orders/{bot['id']}").push(payload)

def process_update(bot, update):
    token, bot_id = bot["token"], bot["id"]
    callback = update.get("callback_query")
    if callback:
        tg(token, "answerCallbackQuery", {"callback_query_id": callback["id"]})
        chat_id = callback.get("message", {}).get("chat", {}).get("id")
        if chat_id is None:
            return
        choice = callback.get("data", "")
        if choice.startswith("price:"):
            amount = choice.split(":", 1)[1]
            if amount == "custom":
                set_state(bot_id, chat_id, "custom_amount")
                send_text(token, chat_id, "Enter your custom amount in ₹ (numbers only).")
            elif amount in {"80", "160", "800"}:
                set_state(bot_id, chat_id, "editing_details", {"amount": int(amount)})
                send_text(token, chat_id, f"You selected ₹{amount}. Describe your editing requirements.")
        return

    message = update.get("message")
    if not message or not isinstance(message.get("text"), str):
        return
    chat_id = message["chat"]["id"]
    user = message.get("from", {})
    text = message["text"].strip()
    state, data = get_state(bot_id, chat_id)

    if text == "/start":
        clear_state(bot_id, chat_id)
        send_text(token, chat_id, "Welcome to DARKSIDE bot ⚡\nChoose a service below.", main_menu())
    elif text == "Editing":
        set_state(bot_id, chat_id, "editing_price")
        send_text(token, chat_id, "Enter your editing quality / package:", price_keyboard())
    elif text == "FF 1v1 Challenge":
        set_state(bot_id, chat_id, "ff_uid")
        send_text(token, chat_id, "Enter your Free Fire UID:")
    elif state == "custom_amount":
        if not re.fullmatch(r"[0-9]{1,7}", text) or int(text) < 1:
            send_text(token, chat_id, "Please enter a valid amount using numbers only.")
            return
        set_state(bot_id, chat_id, "editing_details", {"amount": int(text)})
        send_text(token, chat_id, "Now describe your editing requirements.")
    elif state == "editing_details":
        try:
            amount = int(data["amount"])
            save_order(bot, chat_id, user, "Editing", amount, {"requirements": text})
            clear_state(bot_id, chat_id)
            send_text(token, chat_id, f"✅ Order received!\nService: Editing\nAmount: ₹{amount}\nYour order has been sent to the admin.")
        except Exception:
            app.logger.exception("Failed to save editing order")
            send_text(token, chat_id, "Sorry, the order could not be saved. Please try again later.")
    elif state == "ff_uid":
        if not re.fullmatch(r"[0-9]{5,20}", text):
            send_text(token, chat_id, "Please enter a valid Free Fire UID.")
            return
        set_state(bot_id, chat_id, "ff_nickname", {"uid": text})
        send_text(token, chat_id, "Now enter your Free Fire nickname:")
    elif state == "ff_nickname":
        if not 1 <= len(text) <= 50:
            send_text(token, chat_id, "Nickname must be 1–50 characters.")
            return
        try:
            save_order(bot, chat_id, user, "FF 1v1 Challenge", 0,
                       {"free_fire_uid": data["uid"], "nickname": text})
            clear_state(bot_id, chat_id)
            send_text(token, chat_id, "✅ Challenge request received!\nYour details have been sent to the admin.")
        except Exception:
            app.logger.exception("Failed to save FF 1v1 request")
            send_text(token, chat_id, "Sorry, your request could not be saved. Please try again later.")
    else:
        send_text(token, chat_id, "Send /start to open the DARKSIDE menu.")

@app.get("/")
def index():
    return render_template("index.html")

@app.get("/health")
def health():
    return jsonify(status="ok")

@app.post("/api/login")
def login():
    supplied = str((request.get_json(silent=True) or {}).get("password", ""))
    if not secrets.compare_digest(supplied, ADMIN_PASSWORD):
        return jsonify(error="Incorrect password"), 401
    return jsonify(ok=True)

@app.get("/api/bots")
@admin_required
def list_bots():
    data = db.reference("bots").get() or {}
    result = []
    if isinstance(data, dict):
        for bot_id, item in data.items():
            if isinstance(item, dict):
                result.append({"id": str(bot_id), "name": item.get("name", ""),
                               "username": item.get("username", "")})
    result.sort(key=lambda item: item["name"].lower())
    return jsonify(result)

@app.post("/api/bots")
@admin_required
def add_bot():
    token = str((request.get_json(silent=True) or {}).get("token", "")).strip()
    if not re.fullmatch(r"[0-9]{5,}:[A-Za-z0-9_-]{20,}", token):
        return jsonify(error="That token format is invalid."), 400
    try:
        info = tg(token, "getMe", {})
        bot_id = str(info["id"])
        username = info["username"]
        secret = secrets.token_urlsafe(32)
        webhook_url = f"{PUBLIC_URL}/telegram/webhook/{bot_id}"
        tg(token, "setWebhook", {
            "url": webhook_url,
            "secret_token": secret,
            "allowed_updates": ["message", "callback_query"]
        })
        bot_ref(bot_id).set({
            "name": info.get("first_name", username),
            "username": username,
            "token_enc": FERNET.encrypt(token.encode()).decode(),
            "hook_secret": secret
        })
        return jsonify(ok=True, id=bot_id, username=username)
    except Exception as exc:
        app.logger.exception("Telegram bot setup failed")
        return jsonify(error=f"Bot setup failed: {str(exc)[:160]}"), 400

@app.delete("/api/bots/<bot_id>")
@admin_required
def delete_bot(bot_id):
    bot = get_bot(bot_id)
    if not bot:
        return jsonify(error="Bot not found"), 404
    try:
        tg(bot["token"], "deleteWebhook", {"drop_pending_updates": False})
    except Exception:
        app.logger.exception("Could not remove Telegram webhook")
    bot_ref(bot_id).delete()
    db.reference(f"bot_states/{bot_id}").delete()
    return jsonify(ok=True)

@app.get("/api/orders")
@admin_required
def list_orders():
    bot_id = request.args.get("bot_id", "").strip()
    path = f"orders/{bot_id}" if bot_id else "orders"
    data = db.reference(path).get() or {}
    rows = []
    if bot_id:
        if isinstance(data, dict):
            rows = [{"id": key, **value} for key, value in data.items() if isinstance(value, dict)]
    else:
        if isinstance(data, dict):
            for bucket in data.values():
                if isinstance(bucket, dict):
                    rows.extend({"id": key, **value} for key, value in bucket.items()
                                if isinstance(value, dict))
    rows.sort(key=lambda item: str(item.get("created_at", "")), reverse=True)
    return jsonify(rows)

@app.post("/telegram/webhook/<bot_id>")
def telegram_webhook(bot_id):
    bot = get_bot(bot_id)
    if not bot:
        return jsonify(error="Unknown bot"), 404
    supplied = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not secrets.compare_digest(supplied, bot["hook_secret"]):
        return jsonify(error="Forbidden"), 403
    try:
        process_update(bot, request.get_json(force=True))
    except Exception:
        app.logger.exception("Webhook update processing failed")
    return jsonify(ok=True)

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "10000")))
