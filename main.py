import requests
import pickle
from datetime import datetime, timezone, timedelta
import telebot
import time
import os
from html.parser import HTMLParser

# Configuration
BASE_URL = os.getenv("BASE_URL")
# Base URL for API calls. Defaults to BASE_URL; inside Docker point it at the
# Kan container (e.g. http://kan-web:3000/) so polling never leaves the host.
API_BASE_URL = os.getenv("API_BASE_URL") or BASE_URL
KANBN_API_KEY = os.getenv("KANBN_API_KEY")
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
TELEGRAM_THREAD_ID = os.getenv("TELEGRAM_THREAD_ID")

WORKSPACE_ID = os.getenv("WORKSPACE_ID")
BOARD_ID = os.getenv("BOARD_ID")

# Kan allows 100 API requests per minute per API key; beyond that it answers
# 429 (or 500 when called directly). Stay below it and retry when we hit it.
REQUEST_DELAY = float(os.getenv("REQUEST_DELAY", "0.65"))
POLL_INTERVAL = int(os.getenv("POLL_INTERVAL", "60"))
MAX_RETRIES = 4
RETRYABLE_STATUS = {429, 500, 502, 503, 504}

KANBN_BASE_URL = f"{API_BASE_URL}api/v1"
STATE_FILE = os.path.join("db", "bot_state.pkl")
# BOARD_ID = "ro8lbgsa5fqc"  # Board de prueba
HEADERS = {"x-api-key": KANBN_API_KEY}

session = requests.Session()
session.headers.update(HEADERS)


class KanError(Exception):
    pass


def get_json(endpoint):
    """GET an API endpoint, retrying rate limits and transient errors.

    Raises KanError if it still fails, so callers never mistake a failure
    for "no data" (which used to drop notifications silently).
    """
    url = f"{KANBN_BASE_URL}{endpoint}"
    for attempt in range(MAX_RETRIES + 1):
        time.sleep(REQUEST_DELAY)
        try:
            r = session.get(url, timeout=30)
        except requests.RequestException as e:
            error = f"{type(e).__name__}: {e}"
        else:
            if r.status_code == 200:
                return r.json()
            error = f"HTTP {r.status_code}"
            if r.status_code not in RETRYABLE_STATUS:
                break
            retry_after = r.headers.get("Retry-After", "")
            if retry_after.isdigit():
                time.sleep(min(int(retry_after), 60))
        if attempt < MAX_RETRIES:
            time.sleep(2**attempt * 5)  # 5, 10, 20, 40 s
    raise KanError(f"{endpoint}: {error}")


def parse_ts(value):
    """Parse an ISO timestamp ("...Z" or "+00:00") into an aware datetime."""
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def load_state():
    try:
        with open(STATE_FILE, "rb") as f:
            state = pickle.load(f)
    except Exception:
        # Default: Start from 1 hour ago if no state exists
        state = {
            "last_check": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        }
    # "baseline": cutoff for cards we have never read successfully.
    # "cards": per-card timestamp of the newest activity already notified.
    # Tracking each card separately means a card that fails to load is simply
    # retried on the next run instead of losing its notifications.
    state.setdefault("baseline", state["last_check"])
    state.setdefault("cards", {})
    return state


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "wb") as f:
        pickle.dump(state, f)
    os.replace(tmp, STATE_FILE)


class TelegramHTMLFilter(HTMLParser):
    def __init__(self):
        super().__init__()
        self.result = []
        self.allowed_tags = {
            "b",
            "strong",
            "i",
            "em",
            "u",
            "ins",
            "s",
            "strike",
            "del",
            "span",
            "tg-spoiler",
            "a",
            "tg-emoji",
            "code",
            "pre",
            "blockquote",
        }

    def handle_starttag(self, tag, attrs):
        if tag in self.allowed_tags:
            # Reconstruct the tag with its attributes
            attrs_str = "".join(f' {k}="{v}"' for k, v in attrs)
            self.result.append(f"<{tag}{attrs_str}>")
        elif tag in ("ul", "ol"):
            # Skip list containers
            pass
        elif tag == "li":
            self.result.append("- ")
        elif tag == "br":
            self.result.append("\n")
        elif tag == "p":
            # Opening p tag doesn't add anything
            pass

    def handle_endtag(self, tag):
        if tag in self.allowed_tags:
            self.result.append(f"</{tag}>")
        elif tag in ("ul", "ol"):
            pass
        elif tag == "li":
            self.result.append("\n")
        elif tag == "p":
            self.result.append("\n")

    def handle_data(self, data):
        self.result.append(data)

    def get_result(self):
        return "".join(self.result)


def filter_html_for_telegram(html_string):
    parser = TelegramHTMLFilter()
    parser.feed(html_string)
    return parser.get_result()


def build_message(card, act):
    link = f'<a href="{BASE_URL}cards/{card["publicId"]}">{card["title"]}</a>'
    if act["type"] == "card.created":
        msg = f"🆕 Nueva tarea: {link}\nDescripción:\n{card['description']}"
    elif act["type"] == "card.updated.label.added":
        msg = f"🔄 Tarea actualizada: {link}\n\nEtiqueta agregada: <strong>{act['label']['name']}</strong>"
    elif act["type"] == "card.updated.comment.added":
        msg = f"💬 Comentario agregado: {link}\n\n:{act['comment']['comment']}"
    elif act["type"] == "card.updated.list":
        msg = f"🔀Tarea movida a otra lista: {link}\n\n<strong>{act['fromList']['name']} ==> {act['toList']['name']}</strong>"
    elif act["type"] == "card.updated.member.added":
        msg = f"🐸 Asignacion de tarea: {link}\n\nAsignada a <strong>{act['member']['user']['name']}</strong>"
    elif act["type"] == "card.updated.attachment.added":
        msg = f"📎 Agregó documento adjunto: {link}"
    else:
        msg = f'🤔 {act["type"]}: {link}'

    msg = f"Actualizacion de {act['user']['name']}\n" + msg
    return filter_html_for_telegram(msg)


def send_telegram(msg):
    bot = telebot.TeleBot(TELEGRAM_TOKEN, parse_mode="html")
    bot.send_message(
        TELEGRAM_CHAT_ID,
        msg,
        disable_web_page_preview=True,
        message_thread_id=TELEGRAM_THREAD_ID,
    )


def process_card(card, state):
    """Notify new activities of one card. Returns False if the card must be retried."""
    card_id = card["publicId"]
    try:
        data = get_json(f"/cards/{card_id}/activities")
    except KanError as e:
        print(f"Could not read activities of card {card_id}: {e}")
        return False

    watermark = parse_ts(state["cards"].get(card_id, state["baseline"]))
    new_acts = sorted(
        (a for a in data.get("activities", []) if parse_ts(a["createdAt"]) > watermark),
        key=lambda a: parse_ts(a["createdAt"]),
    )
    for act in new_acts:
        try:
            msg = build_message(card, act)
        except Exception as e:
            # Malformed activity: skip it rather than block the card forever.
            print(f"Error building message for card {card_id}: {e}")
        else:
            try:
                send_telegram(msg)
            except Exception as e:
                # Keep the watermark before this activity so it is retried.
                print(f"Error sending activity of card {card_id}: {e}")
                return False
        state["cards"][card_id] = act["createdAt"]
    if card_id not in state["cards"]:
        state["cards"][card_id] = state["baseline"]
    return True


def main():
    state = load_state()
    started = datetime.now(timezone.utc).isoformat()

    try:
        board = get_json(f"/boards/{BOARD_ID}")
    except KanError as e:
        print(f"Could not read board, skipping this run: {e}")
        return

    cards = [card for l in board["lists"] for card in l["cards"]]
    failed = 0
    for card in cards:
        if not process_card(card, state):
            failed += 1
        save_state(state)

    state["last_check"] = started
    save_state(state)
    print(f"Checked {len(cards)} cards at {started} ({failed} to retry)")


# {
# 'card.updated.label.added',
# 'card.updated.description',
# 'card.updated.comment.added',
# 'card.updated.list',
# 'card.created',
# 'card.updated.attachment.added',
# 'card.updated.member.added',
# 'card.updated.member.removed'
# }


if __name__ == "__main__":
    while True:
        try:
            main()
        except Exception as e:
            print(f"Error: {e}")
        time.sleep(POLL_INTERVAL)
