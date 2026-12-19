"""Benjies v0.11 - personal finance Telegram bot for Italy with inline controls."""

import asyncio
import base64
import calendar
import csv
import io
import json
import logging
import math
import os
import re
import sqlite3
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(
    format="%(asctime)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# ---------- Settings (environment variables, never hard-code the token) ----------
TOKEN = os.environ["BOT_TOKEN"]
ALLOWED_USER_ID = int(os.environ.get("ALLOWED_USER_ID", "0"))  # 0 = not set yet
DB_FILE = os.environ.get("BENJIES_DB", "benjies.db")

GITHUB_SYNC_BRANCH_DEFAULT = (os.environ.get("GITHUB_SYNC_BRANCH") or "main").strip() or "main"
GITHUB_BENJIES_SYNC_PATH_DEFAULT = (
    os.environ.get("GITHUB_BENJIES_SYNC_PATH")
    or os.environ.get("MONEY_GITHUB_PATH")
    or "benjies_sync.json"
).strip().lstrip("/") or "benjies_sync.json"

DEFAULT_CATEGORY_TYPES: dict[str, str] = {
    "grocery": "need",
    "liquid": "want",
    "transport": "need",
    "rent": "need",
    "bills": "need",
    "health": "need",
    "clothes": "want",
    "saving": "want",
    "fun": "want",
    "ai": "want",
    "other": "want",
}

DEFAULT_GROCERY_ITEMS: dict[str, str] = {
    "egg": "eggs_dairy",
    "eggs": "eggs_dairy",
    "milk": "eggs_dairy",
    "cheese": "eggs_dairy",
    "yogurt": "eggs_dairy",
    "chicken": "meat_protein",
    "steak": "meat_protein",
    "streaks": "meat_protein",
    "beef": "meat_protein",
    "fish": "meat_protein",
    "bread": "pantry_bakery",
    "pasta": "pantry_bakery",
    "rice": "pantry_bakery",
    "fruit": "produce",
    "veg": "produce",
    "vegetables": "produce",
}

ITALY_BILL_PRESETS = [
    ("luce", 5500, 15),
    ("gas", 4500, 15),
    ("acqua", 2500, 20),
    ("fibra", 2800, 10),
    ("mobile", 1200, 5),
    ("atm_trenord", 3900, 1),
    ("ai_tools", 2000, 12),
]

BOT_COMMANDS = [
    BotCommand("menu", "Open quick-log & dashboard buttons"),
    BotCommand("help", "How each command works"),
    BotCommand("balance", "Show total income, expenses, and left"),
    BotCommand("json", "Download data as a JSON file for sync"),
    BotCommand("sync_benjies", "Force-push benjies_sync.json to GitHub"),
    BotCommand("last", "Browse recent records (20 per page)"),
    BotCommand("undo", "Delete the last logged transaction"),
    BotCommand("find", "Search by word, cat:name, or month:YYYY-MM"),
    BotCommand("top", "Top items/merchants by spend and count"),
    BotCommand("grocery", "Grocery breakdown by food group & item"),
    BotCommand("gitem", "Map a grocery word to a food group"),
    BotCommand("report", "Monthly summary, needs/wants, and categories"),
    BotCommand("pace", "Safe daily spend per budgeted category"),
    BotCommand("budget", "Set, view, or suggest monthly budgets"),
    BotCommand("needswant", "Compare needs vs. wants spending"),
    BotCommand("bills", "Fixed bills with due countdown or presets"),
    BotCommand("fixed", "Add, remove, or list monthly fixed costs"),
    BotCommand("subscriptions", "Detect recurring charges across months"),
    BotCommand("categories", "List categories and need/want tags"),
    BotCommand("addcat", "Add a custom category (need or want)"),
    BotCommand("tagcat", "Change a category between need and want"),
    BotCommand("boxes", "View boxes, goals, and leftover to allocate"),
    BotCommand("box", "Create, set goal, or remove a box"),
    BotCommand("put", "Put leftover money into a box"),
    BotCommand("take", "Take money out of a box"),
    BotCommand("move", "Move money from one box to another"),
    BotCommand("boxreport", "Monthly box balances and movement report"),
    BotCommand("boxlog", "Show recent box actions"),
    BotCommand("undobox", "Undo the last box action"),
    BotCommand("export", "Download transactions as a CSV file"),
    BotCommand("reminder", "Turn 23:00 daily log reminder on/off"),
    BotCommand("carry", "Set starting month for leftover carry-over"),
    BotCommand("backup", "Create and send a database backup now"),
]

HELP_SECTIONS: dict[str, str] = {
    "core": (
        "📌 Core & Logging\n"
        "• Type `45 pizza` or `12,50 coffee` to log an expense; type `+2000 salary` for income.\n"
        "• Type `6,50 grocery chicken` or `12 liquid wine` to set the category directly and teach keywords.\n"
        "• `/menu` — Opens inline buttons for views and quick €5/€10/€20 grocery or €6/€12 liquid logs.\n"
        "• `/balance` — Shows all-time income, expenses, and remaining balance.\n"
        "• `/sync_benjies` — Force-pushes `benjies_sync.json` to GitHub and shows status.\n"
        "• `/last` — Shows recent entries in pages of 20 with Prev / Next buttons.\n"
        "• `/undo` — Removes the most recent transaction.\n"
        "• `/find <query>` — Searches descriptions, `cat:grocery`, or `month:2026-11`.\n"
        "• `/top [YYYY-MM] [cat]` — Ranks top items/merchants by spend and frequency."
    ),
    "grocery": (
        "🥩 Grocery & Liquid\n"
        "• `/grocery [YYYY-MM]` — Breaks down `grocery` expenses by food group (`meat_protein`, `eggs_dairy`, `produce`, `pantry_bakery`, `other_grocery`) and specific items.\n"
        "• `/gitem <word> <group>` — Teaches a grocery keyword, e.g. `/gitem steak meat_protein`.\n"
        "• `liquid` — Built-in category for alcohol and drinks (e.g. `12 liquid wine`, `6,50 liquid beer`)."
    ),
    "budget": (
        "🎯 Budgets, Pace & Needs/Wants\n"
        "• `/budget` — Shows current monthly category limits and % used.\n"
        "• `/budget set <cat> <eur>` — Sets a monthly limit, e.g. `/budget set grocery 250`.\n"
        "• `/budget suggest` & `/budget apply` — Calculates limits from past months (+10%, rounded to €5) and applies them.\n"
        "• `/pace` — Divides remaining budget in each category by days left in the month.\n"
        "• `/needswant [YYYY-MM]` — Shows total and % split between `need` and `want` categories."
    ),
    "bills": (
        "🇮🇹 Bills & Subscriptions\n"
        "• `/fixed` — Lists fixed monthly costs; `/fixed add rent 450 1` adds name, euro amount, and due day (1–31); `/fixed remove <name>` deletes one.\n"
        "• `/bills` — Shows fixed costs with days until due; `/bills presets` loads common Italian bill defaults.\n"
        "• `/subscriptions` — Scans the last 90 days for repeat charges across 2+ months with one-tap add buttons.\n"
        "• Automatic alerts run daily at `08:30` for bills due today or within 48 hours."
    ),
    "boxes": (
        "🏦 Boxes (Savings / Envelopes)\n"
        "• `/box add <name>` — Creates a box (lowercase letters, numbers, `_`).\n"
        "• `/box goal <name> <eur>` — Sets a target progress bar (`0` clears it).\n"
        "• `/boxes` — Shows box balances, progress bars, and unallocated funds with tap-to-put buttons.\n"
        "• `/put <box> <eur> [note]`, `/take <box> <eur> [note]`, `/move <from> <to> <eur> [note]` — Moves money between unallocated funds and boxes.\n"
        "• `/boxreport [YYYY-MM]`, `/boxlog`, `/undobox` — Reports monthly box changes, lists recent moves, or undoes the last box move."
    ),
    "tools": (
        "⚙️ Categories, Export & Settings\n"
        "• `/categories`, `/addcat <name> [need|want]`, `/tagcat <name> <need|want>` — Manage categories and need/want tags.\n"
        "• `/export [YYYY-MM]` — Sends a `.csv` file of transactions.\n"
        "• `/reminder on|off` — Controls the `23:00` nudge when nothing was logged that day.\n"
        "• `/carry [YYYY-MM]` — Shows or sets the first month used for leftover carry-over.\n"
        "• `/backup` — Saves a fresh SQLite snapshot and sends the `.db` file."
    ),
}

PAGE_SIZE = 20
BOX_QUICK_AMOUNTS = [2500, 5000, 10000]  # €25, €50, €100 in cents
RECEIPT_QUICK_AMOUNTS = [500, 1000, 1500, 2500, 5000]

# "45 lunch", "+2000 salary", "12,50 coffee", "-30 taxi"
MESSAGE_PATTERN = re.compile(r"^\s*([+-]?)\s*(\d+(?:[.,]\d{1,2})?)\s*(.*)$")
AMOUNT_TOKEN_PATTERN = re.compile(r"\b(\d{1,5}[.,]\d{2})\b")
BOX_NAME_PATTERN = re.compile(r"[a-z0-9_]{1,20}")

_BENJIES_GH_LOCK = threading.Lock()


# ---------- GitHub Push & JSON Sync ----------
def get_github_benjies_config() -> tuple[str, str, str, str]:
    token = (
        os.environ.get("GITHUB_SYNC_TOKEN")
        or os.environ.get("GITHUB_TOKEN")
        or ""
    ).strip()
    repo = (
        os.environ.get("GITHUB_SYNC_REPO")
        or os.environ.get("GITHUB_REPO")
        or ""
    ).strip()
    branch = (
        os.environ.get("GITHUB_SYNC_BRANCH")
        or GITHUB_SYNC_BRANCH_DEFAULT
    ).strip() or "main"
    path = (
        os.environ.get("GITHUB_BENJIES_SYNC_PATH")
        or os.environ.get("MONEY_GITHUB_PATH")
        or GITHUB_BENJIES_SYNC_PATH_DEFAULT
    ).strip().lstrip("/") or "benjies_sync.json"
    return token, repo, branch, path


def push_json_to_github_with_status(
    payload: dict,
    file_path: str,
    commit_msg: str,
) -> tuple[bool, str]:
    """Publishes a JSON payload to GitHub via Contents API with 409 SHA retry."""
    token, repo, branch, _ = get_github_benjies_config()
    clean_path = (file_path or "").strip().lstrip("/")
    if not token:
        return False, "Missing GITHUB_SYNC_TOKEN / GITHUB_TOKEN"
    if not repo:
        return False, "Missing GITHUB_SYNC_REPO / GITHUB_REPO"
    if not clean_path:
        return False, "Missing target file path"

    encoded_path = urllib.parse.quote(clean_path, safe="/")
    query = urllib.parse.urlencode({"ref": branch})
    url = f"https://api.github.com/repos/{repo}/contents/{encoded_path}?{query}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "BenjiesBotSync/1.1",
    }

    content_str = json.dumps(payload, indent=2, ensure_ascii=False)
    b64_content = base64.b64encode(content_str.encode("utf-8")).decode("ascii")

    with _BENJIES_GH_LOCK:
        for attempt in range(2):
            sha = None
            get_req = urllib.request.Request(url, headers=headers, method="GET")
            try:
                with urllib.request.urlopen(get_req, timeout=12) as resp:
                    existing = json.loads(resp.read().decode("utf-8"))
                    sha = existing.get("sha")
                    existing_b64 = (existing.get("content") or "").replace("\n", "")
                    if existing_b64 == b64_content:
                        logger.info("[Benjies GitHub Unchanged] %s:%s/%s", repo, branch, clean_path)
                        return True, f"Unchanged on {repo}@{branch}:{clean_path}"
            except urllib.error.HTTPError as err:
                if err.code != 404:
                    detail = err.read().decode("utf-8", errors="replace")[:200]
                    logger.warning("[Benjies GitHub GET] %s %s %s", clean_path, err.code, detail)
                    return False, f"GET {err.code}: {detail}"
            except Exception as exc:
                logger.error("[Benjies GitHub GET exc] %s: %s", clean_path, exc)
                return False, f"GET error: {exc}"

            body = {
                "message": commit_msg,
                "content": b64_content,
                "branch": branch,
            }
            if sha:
                body["sha"] = sha

            put_req = urllib.request.Request(
                url,
                data=json.dumps(body).encode("utf-8"),
                headers={**headers, "Content-Type": "application/json"},
                method="PUT",
            )
            try:
                with urllib.request.urlopen(put_req, timeout=15) as resp:
                    if resp.status in (200, 201):
                        logger.info("[Benjies GitHub OK] %s:%s/%s", repo, branch, clean_path)
                        return True, f"Pushed to {repo}@{branch}:{clean_path}"
                    detail = f"PUT unexpected status {resp.status}"
                    logger.warning("[Benjies GitHub] %s %s", clean_path, detail)
                    return False, detail
            except urllib.error.HTTPError as err:
                detail = err.read().decode("utf-8", errors="replace")[:200]
                if err.code == 409 and attempt == 0:
                    logger.warning("[Benjies GitHub 409] Retrying %s", clean_path)
                    continue
                logger.error("[Benjies GitHub PUT] %s %s %s", clean_path, err.code, detail)
                return False, f"PUT {err.code}: {detail}"
            except Exception as exc:
                logger.error("[Benjies GitHub PUT exc] %s: %s", clean_path, exc)
                return False, f"PUT error: {exc}"

    return False, "Exhausted retries after 409 conflict"


def push_json_to_github(
    payload: dict,
    file_path: str,
    commit_msg: str,
) -> bool:
    ok, _ = push_json_to_github_with_status(
        payload=payload,
        file_path=file_path,
        commit_msg=commit_msg,
    )
    return ok


def build_json_payload(month: str | None = None) -> dict:
    now_month = datetime.now().strftime("%Y-%m")
    target_month = month or now_month
    income_all, expense_all = get_totals()
    m_nums = month_numbers(target_month)
    need_c, want_c = needs_wants_for_month(target_month)
    balances = box_balances()
    goals = get_box_goals()
    budgets = list_budgets()

    with get_connection() as conn:
        if month:
            tx_rows = conn.execute(
                "SELECT id, created_at, kind, amount_cents, category, description "
                "FROM transactions WHERE created_at LIKE ? ORDER BY id DESC",
                (month + "%",),
            ).fetchall()
        else:
            tx_rows = conn.execute(
                "SELECT id, created_at, kind, amount_cents, category, description "
                "FROM transactions ORDER BY id DESC"
            ).fetchall()

    return {
        "source": "benjies",
        "exported_at": datetime.now().isoformat(timespec="seconds"),
        "scope_month": month or "all",
        "summary_month": target_month,
        "all_time": {
            "income_eur": round(income_all / 100, 2),
            "expense_eur": round(expense_all / 100, 2),
            "left_eur": round((income_all - expense_all) / 100, 2),
        },
        "monthly": {
            "month": target_month,
            "income_eur": round(m_nums["income"] / 100, 2),
            "fixed_eur": round(m_nums["fixed"] / 100, 2),
            "variable_eur": round(m_nums["variable"] / 100, 2),
            "left_eur": round((m_nums["income"] - m_nums["fixed"] - m_nums["variable"]) / 100, 2),
            "unallocated_eur": round(unallocated(target_month) / 100, 2),
            "needs_eur": round(need_c / 100, 2),
            "wants_eur": round(want_c / 100, 2),
            "by_category": [
                {"category": cat, "spent_eur": round(cents / 100, 2)}
                for cat, cents in m_nums["by_category"]
            ],
        },
        "budgets": [
            {
                "category": cat,
                "limit_eur": round(limit_c / 100, 2),
                "spent_eur": round(category_spent(cat, target_month) / 100, 2),
            }
            for cat, limit_c in sorted(budgets.items())
        ],
        "fixed_costs": [
            {
                "name": name,
                "amount_eur": round(cents / 100, 2),
                "due_day": day,
            }
            for name, cents, day in list_fixed_costs()
        ],
        "boxes": [
            {
                "name": name,
                "balance_eur": round(balances.get(name, 0) / 100, 2),
                "goal_eur": round(goals[name] / 100, 2) if goals.get(name) else None,
            }
            for name in list_boxes()
        ],
        "transactions": [
            {
                "id": tx_id,
                "created_at": created_at,
                "kind": kind,
                "amount_eur": round(cents / 100, 2),
                "signed_amount_eur": round((cents if kind == "income" else -cents) / 100, 2),
                "category": category,
                "description": description,
            }
            for tx_id, created_at, kind, cents, category, description in tx_rows
        ],
    }


def sync_benjies_github_status(
    commit_msg: str = "sync: update benjies_sync.json",
) -> tuple[bool, str]:
    _, _, _, path = get_github_benjies_config()
    payload = build_json_payload(month=None)
    return push_json_to_github_with_status(
        payload=payload,
        file_path=path,
        commit_msg=commit_msg,
    )


def sync_benjies_github(commit_msg: str = "sync: update benjies_sync.json") -> bool:
    ok, _ = sync_benjies_github_status(commit_msg=commit_msg)
    return ok


def schedule_benjies_github_sync(commit_msg: str = "sync: update benjies_sync.json") -> None:
    """Runs GitHub sync off the blocking write path whenever an event loop is active."""
    def _worker() -> None:
        sync_benjies_github_status(commit_msg=commit_msg)

    try:
        loop = asyncio.get_running_loop()
        loop.create_task(asyncio.to_thread(_worker))
    except RuntimeError:
        _worker()


# ---------- Database ----------
def generate_json_bytes(month: str | None = None) -> bytes:
    payload = build_json_payload(month)
    return json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")


async def json_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        return
    month: str | None = None
    if context.args:
        if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", context.args[0]):
            await update.message.reply_text("Use: /json   or   /json 2026-12")
            return
        month = context.args[0]

    sync_status = ""
    if month is None:
        ok, detail = await asyncio.to_thread(
            sync_benjies_github_status, "sync: export benjies_sync.json"
        )
        sync_status = f"\nGitHub: {'✅' if ok else '❌'} {detail}"

    data = generate_json_bytes(month)
    filename = f"benjies_{month}.json" if month else "benjies_sync.json"
    bio = io.BytesIO(data)
    bio.name = filename
    await update.message.reply_document(
        document=bio,
        filename=filename,
        caption=f"📦 JSON export ({month or 'all transactions'}){sync_status}",
    )


async def sync_benjies_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        return
    ok, detail = await asyncio.to_thread(
        sync_benjies_github_status, "sync: manual /sync_benjies"
    )
    payload = build_json_payload(month=None)
    tx_count = len(payload.get("transactions", []))
    icon = "✅" if ok else "❌"
    await update.message.reply_text(
        f"{icon} GitHub sync: {detail}\nTransactions in payload: {tx_count}"
    )


def get_connection() -> sqlite3.Connection:
    db_path = os.path.abspath(DB_FILE)
    parent = os.path.dirname(db_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    return sqlite3.connect(db_path)


def init_db() -> None:
    with get_connection() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                kind TEXT NOT NULL CHECK (kind IN ('income', 'expense')),
                amount_cents INTEGER NOT NULL,
                description TEXT NOT NULL
            )
            """
        )
        columns = [row[1] for row in conn.execute("PRAGMA table_info(transactions)")]
        if "category" not in columns:
            conn.execute(
                "ALTER TABLE transactions ADD COLUMN category TEXT NOT NULL DEFAULT 'other'"
            )

        conn.execute(
            "CREATE TABLE IF NOT EXISTS categories "
            "(name TEXT PRIMARY KEY, kind_tag TEXT NOT NULL DEFAULT 'want')"
        )
        cat_cols = [row[1] for row in conn.execute("PRAGMA table_info(categories)")]
        if "kind_tag" not in cat_cols:
            conn.execute(
                "ALTER TABLE categories ADD COLUMN kind_tag TEXT NOT NULL DEFAULT 'want'"
            )

        conn.execute(
            "CREATE TABLE IF NOT EXISTS keywords "
            "(word TEXT PRIMARY KEY, category TEXT NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS grocery_items "
            "(keyword TEXT PRIMARY KEY, item_group TEXT NOT NULL)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS fixed_costs (
                name TEXT PRIMARY KEY,
                amount_cents INTEGER NOT NULL,
                due_day INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS budgets "
            "(category TEXT PRIMARY KEY, limit_cents INTEGER NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS boxes "
            "(name TEXT PRIMARY KEY, goal_cents INTEGER)"
        )
        box_cols = [row[1] for row in conn.execute("PRAGMA table_info(boxes)")]
        if "goal_cents" not in box_cols:
            conn.execute("ALTER TABLE boxes ADD COLUMN goal_cents INTEGER")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS box_moves (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                kind TEXT NOT NULL CHECK (kind IN ('put', 'take', 'move')),
                box TEXT NOT NULL,
                to_box TEXT,
                amount_cents INTEGER NOT NULL,
                note TEXT NOT NULL DEFAULT ''
            )
            """
        )

        for name, tag in DEFAULT_CATEGORY_TYPES.items():
            conn.execute(
                "INSERT OR IGNORE INTO categories (name, kind_tag) VALUES (?, ?)",
                (name, tag),
            )
        for kw, grp in DEFAULT_GROCERY_ITEMS.items():
            conn.execute(
                "INSERT OR IGNORE INTO grocery_items (keyword, item_group) VALUES (?, ?)",
                (kw, grp),
            )


def add_transaction(kind: str, amount_cents: int, category: str, description: str) -> int:
    with get_connection() as conn:
        cursor = conn.execute(
            "INSERT INTO transactions (created_at, kind, amount_cents, category, description) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                datetime.now().isoformat(timespec="seconds"),
                kind,
                amount_cents,
                category,
                description,
            ),
        )
        tx_id = int(cursor.lastrowid)
    schedule_benjies_github_sync("sync: add transaction")
    return tx_id


def get_transaction(tx_id: int) -> tuple | None:
    with get_connection() as conn:
        return conn.execute(
            "SELECT id, created_at, kind, amount_cents, category, description "
            "FROM transactions WHERE id = ?",
            (tx_id,),
        ).fetchone()


def update_transaction_category(tx_id: int, category: str) -> bool:
    with get_connection() as conn:
        cursor = conn.execute(
            "UPDATE transactions SET category = ? WHERE id = ?",
            (category, tx_id),
        )
        ok = cursor.rowcount == 1
    if ok:
        schedule_benjies_github_sync("sync: update transaction category")
    return ok


def get_totals() -> tuple[int, int]:
    with get_connection() as conn:
        rows = dict(
            conn.execute(
                "SELECT kind, COALESCE(SUM(amount_cents), 0) FROM transactions GROUP BY kind"
            ).fetchall()
        )
    return rows.get("income", 0), rows.get("expense", 0)


def count_transactions() -> int:
    with get_connection() as conn:
        return conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]


def get_page(page: int = 0, page_size: int = PAGE_SIZE) -> list[tuple]:
    offset = max(page, 0) * page_size
    with get_connection() as conn:
        return conn.execute(
            "SELECT id, created_at, kind, amount_cents, category, description "
            "FROM transactions ORDER BY id DESC LIMIT ? OFFSET ?",
            (page_size, offset),
        ).fetchall()


def search_transactions(query_text: str) -> list[tuple]:
    q = query_text.strip().lower()
    if not q:
        return []
    if q.startswith("cat:"):
        cat = q[4:].strip()
        with get_connection() as conn:
            return conn.execute(
                "SELECT id, created_at, kind, amount_cents, category, description "
                "FROM transactions WHERE LOWER(category) = ? ORDER BY id DESC",
                (cat,),
            ).fetchall()
    if q.startswith("month:"):
        m = q[6:].strip()
        with get_connection() as conn:
            return conn.execute(
                "SELECT id, created_at, kind, amount_cents, category, description "
                "FROM transactions WHERE created_at LIKE ? ORDER BY id DESC",
                (m + "%",),
            ).fetchall()

    like = f"%{q}%"
    with get_connection() as conn:
        return conn.execute(
            "SELECT id, created_at, kind, amount_cents, category, description "
            "FROM transactions "
            "WHERE LOWER(description) LIKE ? OR LOWER(category) LIKE ? OR created_at LIKE ? "
            "ORDER BY id DESC",
            (like, like, like),
        ).fetchall()


def delete_last() -> tuple | None:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT id, kind, amount_cents, description FROM transactions "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row:
            conn.execute("DELETE FROM transactions WHERE id = ?", (row[0],))
    if row:
        schedule_benjies_github_sync("sync: undo transaction")
    return row


# ---------- Categories, Needs/Wants, Grocery Items & Learning ----------
def get_categories() -> list[str]:
    with get_connection() as conn:
        return [r[0] for r in conn.execute("SELECT name FROM categories ORDER BY name")]


def get_category_tags() -> dict[str, str]:
    with get_connection() as conn:
        return dict(conn.execute("SELECT name, kind_tag FROM categories").fetchall())


def set_category_tag(name: str, kind_tag: str) -> bool:
    with get_connection() as conn:
        cur = conn.execute(
            "UPDATE categories SET kind_tag = ? WHERE name = ?",
            (kind_tag, name),
        )
        return cur.rowcount == 1


def add_category(name: str, kind_tag: str = "want") -> bool:
    with get_connection() as conn:
        cursor = conn.execute(
            "INSERT OR IGNORE INTO categories (name, kind_tag) VALUES (?, ?)",
            (name, kind_tag),
        )
        return cursor.rowcount == 1


def learn_keyword(word: str, category: str) -> None:
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO keywords (word, category) VALUES (?, ?) "
            "ON CONFLICT(word) DO UPDATE SET category = excluded.category",
            (word, category),
        )


def lookup_keyword(word: str) -> str | None:
    with get_connection() as conn:
        row = conn.execute("SELECT category FROM keywords WHERE word = ?", (word,)).fetchone()
    return row[0] if row else None


def split_category(rest: str) -> tuple[str, str, bool]:
    words = rest.split()
    categories = get_categories()

    if words and words[0].lower() in categories:
        category = words[0].lower()
        description_words = words[1:]
        for word in description_words:
            learn_keyword(word.lower(), category)
        return category, " ".join(description_words) or category, True

    for word in words:
        learned = lookup_keyword(word.lower())
        if learned:
            return learned, rest, True

    return "other", rest or "(no description)", False


def build_category_keyboard(tx_id: int, current_category: str) -> InlineKeyboardMarkup:
    cats = get_categories()
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for cat in cats:
        label = f"✅ {cat}" if cat == current_category else cat
        row.append(InlineKeyboardButton(label, callback_data=f"setcat:{tx_id}:{cat}"))
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(rows)


def set_grocery_item_group(keyword: str, item_group: str) -> None:
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO grocery_items (keyword, item_group) VALUES (?, ?) "
            "ON CONFLICT(keyword) DO UPDATE SET item_group = excluded.item_group",
            (keyword.lower(), item_group.lower()),
        )


def get_grocery_item_map() -> dict[str, str]:
    with get_connection() as conn:
        return dict(conn.execute("SELECT keyword, item_group FROM grocery_items").fetchall())


def build_grocery_breakdown_text(month: str) -> str:
    item_map = get_grocery_item_map()
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT amount_cents, description FROM transactions "
            "WHERE kind = 'expense' AND category = 'grocery' AND created_at LIKE ?",
            (month + "%",),
        ).fetchall()

    if not rows:
        return (
            f"🥩 Grocery Breakdown ({month}): No grocery expenses logged yet.\n"
            "Try: 6,50 grocery chicken   or   4,20 grocery eggs"
        )

    total_cents = sum(r[0] for r in rows)
    by_group: dict[str, int] = {}
    by_item: dict[str, int] = {}

    for cents, desc in rows:
        clean_desc = re.sub(r"\s+", " ", desc.strip().lower()) or "general"
        by_item[clean_desc] = by_item.get(clean_desc, 0) + cents
        matched_group = "other_grocery"
        for token in re.findall(r"[a-z0-9_]+", clean_desc):
            if token in item_map:
                matched_group = item_map[token]
                break
        by_group[matched_group] = by_group.get(matched_group, 0) + cents

    lines = [f"🥩 Grocery Breakdown ({month}) — Total: {euros(total_cents)}", "", "By food type:"]
    for grp, cents in sorted(by_group.items(), key=lambda x: -x[1]):
        pct = cents / total_cents * 100
        lines.append(f"  {grp:<14} {euros(cents)} ({pct:.0f}%)")

    lines.append("")
    lines.append("Top specific items / baskets:")
    for item_name, cents in sorted(by_item.items(), key=lambda x: -x[1])[:8]:
        pct = cents / total_cents * 100
        lines.append(f"  {item_name:<18} {euros(cents)} ({pct:.0f}%)")

    lines.append("\nTip: tag items with /gitem steak meat_protein")
    return "\n".join(lines)


def needs_wants_for_month(month: str) -> tuple[int, int]:
    tags = get_category_tags()
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT category, SUM(amount_cents) FROM transactions "
            "WHERE kind = 'expense' AND created_at LIKE ? GROUP BY category",
            (month + "%",),
        ).fetchall()
    need_cents = 0
    want_cents = 0
    for cat, cents in rows:
        if tags.get(cat, "want") == "need":
            need_cents += cents
        else:
            want_cents += cents
    return need_cents, want_cents


def build_needs_wants_text(month: str) -> str:
    need_c, want_c = needs_wants_for_month(month)
    total = need_c + want_c
    if total == 0:
        return f"⚖️ Needs vs. Wants ({month}): No variable expenses logged yet."
    need_pct = need_c / total * 100
    want_pct = want_c / total * 100
    return (
        f"⚖️ Needs vs. Wants ({month})\n"
        f"  🛡️ Needs: {euros(need_c)} ({need_pct:.0f}%)\n"
        f"  ✨ Wants: {euros(want_c)} ({want_pct:.0f}%)\n"
        f"  Total: {euros(total)}"
    )


# ---------- Fixed costs, Italy bills & Subscriptions ----------
def set_fixed_cost(name: str, amount_cents: int, due_day: int) -> None:
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO fixed_costs (name, amount_cents, due_day) VALUES (?, ?, ?) "
            "ON CONFLICT(name) DO UPDATE SET "
            "amount_cents = excluded.amount_cents, due_day = excluded.due_day",
            (name, amount_cents, due_day),
        )


def remove_fixed_cost(name: str) -> bool:
    with get_connection() as conn:
        return conn.execute("DELETE FROM fixed_costs WHERE name = ?", (name,)).rowcount == 1


def list_fixed_costs() -> list[tuple]:
    with get_connection() as conn:
        return conn.execute(
            "SELECT name, amount_cents, due_day FROM fixed_costs ORDER BY due_day, name"
        ).fetchall()


def days_until_due(due_day: int, ref_date: date | None = None) -> int:
    today = ref_date or date.today()
    last_day = calendar.monthrange(today.year, today.month)[1]
    clamped_day = min(due_day, last_day)
    if clamped_day >= today.day:
        return clamped_day - today.day
    next_y, next_m = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
    next_last = calendar.monthrange(next_y, next_m)[1]
    target = date(next_y, next_m, min(due_day, next_last))
    return (target - today).days


def build_bills_text(ref_date: date | None = None) -> str:
    today = ref_date or date.today()
    rows = list_fixed_costs()
    if not rows:
        return (
            "🇮🇹 No bills or fixed costs saved yet.\n"
            "Add one with: /fixed add luce 55 15\n"
            "Or load Italian presets with: /bills presets"
        )
    lines = [f"🇮🇹 Fixed Bills & Subscriptions ({today.isoformat()}):"]
    total = 0
    for name, cents, day in rows:
        total += cents
        eta = days_until_due(day, today)
        tag = " ⚡ due today" if eta == 0 else (f" ⚠️ due in {eta}d" if eta <= 5 else f" ({eta}d)")
        lines.append(f"  day {day:>2}  {euros(cents):>9}  {name}{tag}")
    lines.append(f"\nMonthly fixed total: {euros(total)}")
    return "\n".join(lines)


def detect_subscriptions(days_back: int = 90) -> list[dict]:
    cutoff = (datetime.now() - timedelta(days=days_back)).isoformat(timespec="seconds")
    fixed_names = {name.lower() for name, _, _ in list_fixed_costs()}

    with get_connection() as conn:
        rows = conn.execute(
            "SELECT created_at, amount_cents, description FROM transactions "
            "WHERE kind = 'expense' AND created_at >= ? ORDER BY created_at ASC",
            (cutoff,),
        ).fetchall()

    groups: dict[tuple[str, int], list[str]] = {}
    for created_at, cents, desc in rows:
        clean_desc = re.sub(r"\s+", " ", desc.strip().lower())
        if not clean_desc or clean_desc == "(no description)":
            continue
        bucket = round(cents / 150) * 150 or cents
        groups.setdefault((clean_desc, bucket), []).append(created_at[:10])

    candidates: list[dict] = []
    for (desc, _bucket), dates_list in groups.items():
        if len(dates_list) < 2:
            continue
        distinct_months = {d[:7] for d in dates_list}
        if len(distinct_months) < 2:
            continue
        safe_slug = re.sub(r"[^a-z0-9_]", "_", desc.split()[0])[:16] or "sub"
        if safe_slug in fixed_names:
            continue
        latest_cents = next(
            (r[1] for r in reversed(rows) if re.sub(r"\s+", " ", r[2].strip().lower()) == desc),
            _bucket,
        )
        avg_day = max(1, min(28, round(sum(int(d[8:10]) for d in dates_list) / len(dates_list))))
        candidates.append(
            {
                "label": desc,
                "slug": safe_slug,
                "cents": latest_cents,
                "due_day": avg_day,
                "count": len(dates_list),
            }
        )

    candidates.sort(key=lambda item: -item["cents"])
    return candidates[:6]


def build_subscriptions_view() -> tuple[str, InlineKeyboardMarkup | None]:
    found = detect_subscriptions()
    if not found:
        return (
            "🔁 Recurring Subscription Detector\n"
            "No new recurring charges spotted across multiple months yet.\n"
            "Once you log a subscription (like Spotify, ChatGPT, or a gym pass) across 2+ months, "
            "I'll suggest adding it to /fixed here.",
            None,
        )
    lines = ["🔁 Detected Recurring Charges (last 90 days):"]
    buttons: list[list[InlineKeyboardButton]] = []
    for item in found:
        lines.append(
            f"  • {item['label']} — {euros(item['cents'])} "
            f"({item['count']}x, ~day {item['due_day']})"
        )
        buttons.append(
            [
                InlineKeyboardButton(
                    f"➕ Add {item['slug']} ({euros(item['cents'])})",
                    callback_data=f"subadd:{item['slug']}:{item['cents']}:{item['due_day']}",
                )
            ]
        )
    return "\n".join(lines), InlineKeyboardMarkup(buttons)


# ---------- Top Merchants / Top Items Leaderboard ----------
def build_top_leaderboard_text(month: str, category_filter: str | None = None) -> str:
    params: list[str] = [month + "%"]
    cat_sql = ""
    if category_filter:
        cat_sql = " AND LOWER(category) = ?"
        params.append(category_filter.lower())

    with get_connection() as conn:
        rows = conn.execute(
            f"SELECT description, category, amount_cents FROM transactions "
            f"WHERE kind = 'expense' AND created_at LIKE ?{cat_sql}",
            tuple(params),
        ).fetchall()

    if not rows:
        scope = f"{month} [{category_filter}]" if category_filter else month
        return f"📉 Top Items ({scope}): No expenses logged yet."

    stats: dict[str, dict] = {}
    for desc, cat, cents in rows:
        key = re.sub(r"\s+", " ", desc.strip().lower()) or "(no description)"
        entry = stats.setdefault(key, {"total": 0, "count": 0, "cat": cat})
        entry["total"] += cents
        entry["count"] += 1

    by_spend = sorted(stats.items(), key=lambda x: -x[1]["total"])[:7]
    by_freq = sorted(stats.items(), key=lambda x: (-x[1]["count"], -x[1]["total"]))[:5]

    title = f"📉 Top Items & Merchants — {month}"
    if category_filter:
        title += f" [{category_filter}]"

    lines = [title, "", "By highest spend:"]
    for idx, (name, info) in enumerate(by_spend, start=1):
        lines.append(
            f"  {idx}. {name:<18} {euros(info['total'])}  ({info['count']}x, {info['cat']})"
        )

    lines.append("")
    lines.append("By frequency:")
    for idx, (name, info) in enumerate(by_freq, start=1):
        lines.append(f"  {idx}. {name:<18} {info['count']}x  ({euros(info['total'])} total)")

    return "\n".join(lines)


# ---------- Reports ----------
def month_numbers(month: str) -> dict:
    pattern = month + "%"
    with get_connection() as conn:
        income = conn.execute(
            "SELECT COALESCE(SUM(amount_cents), 0) FROM transactions "
            "WHERE kind = 'income' AND created_at LIKE ?",
            (pattern,),
        ).fetchone()[0]
        by_category = conn.execute(
            "SELECT category, SUM(amount_cents) FROM transactions "
            "WHERE kind = 'expense' AND created_at LIKE ? "
            "GROUP BY category ORDER BY 2 DESC",
            (pattern,),
        ).fetchall()
        fixed = conn.execute(
            "SELECT COALESCE(SUM(amount_cents), 0) FROM fixed_costs"
        ).fetchone()[0]
    variable = sum(cents for _, cents in by_category)
    return {
        "income": income,
        "fixed": fixed,
        "variable": variable,
        "by_category": by_category,
    }


def previous_month(month: str) -> str:
    year, number = int(month[:4]), int(month[5:7])
    if number == 1:
        return f"{year - 1}-12"
    return f"{year}-{number - 1:02d}"


# ---------- Budgets & Daily Pace ----------
WARN_AT = 0.8


def set_budget(category: str, limit_cents: int) -> None:
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO budgets (category, limit_cents) VALUES (?, ?) "
            "ON CONFLICT(category) DO UPDATE SET limit_cents = excluded.limit_cents",
            (category, limit_cents),
        )


def remove_budget(category: str) -> bool:
    with get_connection() as conn:
        return conn.execute("DELETE FROM budgets WHERE category = ?", (category,)).rowcount == 1


def list_budgets() -> dict[str, int]:
    with get_connection() as conn:
        return dict(conn.execute("SELECT category, limit_cents FROM budgets").fetchall())


def category_spent(category: str, month: str) -> int:
    with get_connection() as conn:
        return conn.execute(
            "SELECT COALESCE(SUM(amount_cents), 0) FROM transactions "
            "WHERE kind = 'expense' AND category = ? AND created_at LIKE ?",
            (category, month + "%"),
        ).fetchone()[0]


def suggest_budgets(current_month: str) -> tuple[dict[str, int], int]:
    months = []
    month = current_month
    for _ in range(3):
        month = previous_month(month)
        months.append(month)

    totals: dict[str, int] = {}
    months_with_data = 0
    with get_connection() as conn:
        for m in months:
            rows = conn.execute(
                "SELECT category, SUM(amount_cents) FROM transactions "
                "WHERE kind = 'expense' AND created_at LIKE ? GROUP BY category",
                (m + "%",),
            ).fetchall()
            if rows:
                months_with_data += 1
                for category, cents in rows:
                    totals[category] = totals.get(category, 0) + cents

    suggestions = {}
    for category, cents in totals.items():
        average = cents / months_with_data
        suggestions[category] = math.ceil(average * 1.10 / 500) * 500
    return suggestions, months_with_data


def budget_warning(category: str, added_cents: int) -> str | None:
    limit = list_budgets().get(category)
    if not limit:
        return None
    now = datetime.now()
    spent = category_spent(category, now.strftime("%Y-%m"))
    before = spent - added_cents
    days_left = calendar.monthrange(now.year, now.month)[1] - now.day

    if before >= limit:
        return f"🚨 Still over budget: {category} is at {euros(spent)} of {euros(limit)}."
    if spent >= limit:
        return f"🚨 Over budget! {category} is at {euros(spent)} of {euros(limit)}."
    if before < limit * WARN_AT <= spent:
        return (
            f"⚠️ Careful: {category} has used {spent / limit * 100:.0f}% of its budget "
            f"({euros(spent)} of {euros(limit)}), {days_left} days left this month."
        )
    return None


def build_pace_text(ref_date: date | None = None) -> str:
    today = ref_date or date.today()
    budgets = list_budgets()
    if not budgets:
        return (
            "🎯 No budgets set yet, so daily pace isn't calculated.\n"
            "Set one with: /budget set grocery 300"
        )
    month = today.strftime("%Y-%m")
    days_in_month = calendar.monthrange(today.year, today.month)[1]
    days_remaining = max(days_in_month - today.day + 1, 1)

    lines = [f"🎯 Safe to Spend Today ({month}, {days_remaining} day(s) left including today):"]
    for category, limit in sorted(budgets.items()):
        spent = category_spent(category, month)
        remaining = limit - spent
        if remaining <= 0:
            lines.append(f"  {category:<10} €0.00/day  (over by {euros(abs(remaining))})")
        else:
            per_day = round(remaining / days_remaining)
            lines.append(
                f"  {category:<10} ~{euros(per_day)}/day  ({euros(remaining)} left of {euros(limit)})"
            )
    return "\n".join(lines)


# ---------- Boxes & Target Progress Bars ----------
def add_box(name: str, goal_cents: int | None = None) -> bool:
    with get_connection() as conn:
        return conn.execute(
            "INSERT OR IGNORE INTO boxes (name, goal_cents) VALUES (?, ?)",
            (name, goal_cents),
        ).rowcount == 1


def set_box_goal(name: str, goal_cents: int | None) -> bool:
    with get_connection() as conn:
        cur = conn.execute(
            "UPDATE boxes SET goal_cents = ? WHERE name = ?",
            (goal_cents, name),
        )
        return cur.rowcount == 1


def remove_box(name: str) -> None:
    with get_connection() as conn:
        conn.execute("DELETE FROM boxes WHERE name = ?", (name,))


def list_boxes() -> list[str]:
    with get_connection() as conn:
        return [r[0] for r in conn.execute("SELECT name FROM boxes ORDER BY name")]


def get_box_goals() -> dict[str, int | None]:
    with get_connection() as conn:
        return dict(conn.execute("SELECT name, goal_cents FROM boxes").fetchall())


def format_progress_bar(current: int, goal: int, width: int = 10) -> str:
    if goal <= 0:
        return ""
    pct = max(0, min(int(current / goal * 100), 999))
    filled = max(0, min(int(round(current / goal * width)), width))
    bar = "█" * filled + "░" * (width - filled)
    return f"[{bar}] {pct}% ({euros(current)} / {euros(goal)})"


def add_box_move(kind: str, box: str, to_box: str | None, cents: int, note: str) -> None:
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO box_moves (created_at, kind, box, to_box, amount_cents, note) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (datetime.now().isoformat(timespec="seconds"), kind, box, to_box, cents, note),
        )
    schedule_benjies_github_sync(f"sync: box {kind}")


def box_deltas(kind: str, box: str, to_box: str | None, cents: int) -> list[tuple[str, int]]:
    if kind == "put":
        return [(box, cents)]
    if kind == "take":
        return [(box, -cents)]
    return [(box, -cents), (to_box, cents)]


def box_balances(before: str | None = None) -> dict[str, int]:
    query = "SELECT kind, box, to_box, amount_cents FROM box_moves"
    params: tuple = ()
    if before:
        query += " WHERE created_at < ?"
        params = (before,)
    with get_connection() as conn:
        rows = conn.execute(query, params).fetchall()
    balances = {name: 0 for name in list_boxes()}
    for row in rows:
        for name, delta in box_deltas(*row):
            balances[name] = balances.get(name, 0) + delta
    return balances


def box_month_flows(month: str) -> dict[str, dict[str, int]]:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT kind, box, to_box, amount_cents FROM box_moves WHERE created_at LIKE ?",
            (month + "%",),
        ).fetchall()
    flows: dict[str, dict[str, int]] = {}
    for kind, box, to_box, cents in rows:
        for name, delta in box_deltas(kind, box, to_box, cents):
            entry = flows.setdefault(name, {"put": 0, "take": 0, "move": 0})
            entry[kind] += delta
    return flows


def month_puts(month: str) -> int:
    with get_connection() as conn:
        return conn.execute(
            "SELECT COALESCE(SUM(amount_cents), 0) FROM box_moves "
            "WHERE kind = 'put' AND created_at LIKE ?",
            (month + "%",),
        ).fetchone()[0]


def last_box_moves(limit: int = 5) -> list[tuple]:
    with get_connection() as conn:
        return conn.execute(
            "SELECT created_at, kind, box, to_box, amount_cents, note "
            "FROM box_moves ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()


def delete_last_box_move() -> tuple | None:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT id, kind, box, to_box, amount_cents, note FROM box_moves "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row:
            conn.execute("DELETE FROM box_moves WHERE id = ?", (row[0],))
    if row:
        schedule_benjies_github_sync("sync: undo box move")
    return row


def get_setting(key: str, default: str | None = None) -> str | None:
    with get_connection() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row[0] if row else default


def set_setting(key: str, value: str) -> None:
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def next_month(month: str) -> str:
    year, number = int(month[:4]), int(month[5:7])
    if number == 12:
        return f"{year + 1}-01"
    return f"{year}-{number + 1:02d}"


def carry_start() -> str | None:
    saved = get_setting("carry_start")
    if saved:
        return saved
    with get_connection() as conn:
        first = conn.execute("SELECT MIN(created_at) FROM transactions").fetchone()[0]
    return next_month(first[:7]) if first else None


def carried_over(month: str) -> int:
    start = carry_start()
    if not start or start >= month:
        return 0
    total = 0
    current = start
    while current < month:
        numbers = month_numbers(current)
        total += numbers["income"] - numbers["fixed"] - numbers["variable"] - month_puts(current)
        current = next_month(current)
    return total


def unallocated(month: str) -> int:
    numbers = month_numbers(month)
    left = numbers["income"] - numbers["fixed"] - numbers["variable"]
    return carried_over(month) + left - month_puts(month)


def describe_move(kind: str, box: str, to_box: str | None, cents: int, note: str) -> str:
    if kind == "put":
        text = f"+{euros(cents)} into {box}"
    elif kind == "take":
        text = f"-{euros(cents)} out of {box}"
    else:
        text = f"{euros(cents)} from {box} to {to_box}"
    return text + (f" ({note})" if note else "")


def signed(cents: int) -> str:
    return ("+" if cents >= 0 else "-") + euros(abs(cents))


def build_boxes_overview_text() -> tuple[str, InlineKeyboardMarkup | None]:
    names = list_boxes()
    if not names:
        return (
            "🏦 No boxes yet. Create some, for example:\n"
            "  /box add emergency\n  /box goal emergency 1000\n  /box add travel",
            None,
        )
    balances = box_balances()
    goals = get_box_goals()
    month = datetime.now().strftime("%Y-%m")
    avail = unallocated(month)
    carried = carried_over(month)
    lines: list[str] = []
    for name in names:
        bal = balances.get(name, 0)
        goal = goals.get(name)
        if goal and goal > 0:
            lines.append(f"🎯 {name:<10} {euros(bal)}\n   {format_progress_bar(bal, goal)}")
        else:
            lines.append(f"🏦 {name:<10} {euros(bal)}")

    text = (
        "\n".join(lines)
        + f"\n\nTotal in boxes: {euros(sum(balances.values()))}"
        + f"\nStill to allocate in {month}: {euros(avail)}"
        + (f"  (includes {euros(carried)} carried over)" if carried else "")
    )
    if avail > 0:
        text += "\n\nTap a box below to put leftover money into it:"
        buttons = [
            [InlineKeyboardButton(f"➕ {name}", callback_data=f"boxpick:{name}")]
            for name in names
        ]
        return text, InlineKeyboardMarkup(buttons)
    return text, None


def build_box_put_keyboard(box: str, avail: int) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    preset_row: list[InlineKeyboardButton] = []
    for amount in BOX_QUICK_AMOUNTS:
        if amount <= avail:
            preset_row.append(
                InlineKeyboardButton(f"+{euros(amount)}", callback_data=f"boxput:{box}:{amount}")
            )
    if preset_row:
        rows.append(preset_row)
    if avail > 0:
        rows.append(
            [InlineKeyboardButton(f"All left ({euros(avail)})", callback_data=f"boxput:{box}:all")]
        )
    rows.append([InlineKeyboardButton("⬅️ Back to boxes", callback_data="boxhome")])
    return InlineKeyboardMarkup(rows)


def build_sweep_prompt(month: str) -> tuple[str, InlineKeyboardMarkup] | None:
    avail = unallocated(month)
    boxes = list_boxes()
    if avail <= 0 or not boxes:
        return None
    text = (
        f"🧹 End-of-Month Sweep ({month})\n"
        f"You have {euros(avail)} unallocated left.\n"
        "Pick a box to sweep a share into:"
    )
    rows = [
        [
            InlineKeyboardButton(f"25% → {b}", callback_data=f"sweep:{b}:25"),
            InlineKeyboardButton(f"50% → {b}", callback_data=f"sweep:{b}:50"),
            InlineKeyboardButton(f"100% → {b}", callback_data=f"sweep:{b}:100"),
        ]
        for b in boxes
    ]
    return text, InlineKeyboardMarkup(rows)


def build_quick_menu() -> tuple[str, InlineKeyboardMarkup]:
    month = datetime.now().strftime("%Y-%m")
    income, expense = get_totals()
    text = (
        f"🎛️ Quick-Log Menu ({month})\n"
        f"Left overall: {euros(income - expense)}\n\n"
        "Tap a view or log a quick expense:"
    )
    rows = [
        [
            InlineKeyboardButton("💶 Balance", callback_data="menu:balance"),
            InlineKeyboardButton("🎯 Daily Pace", callback_data="menu:pace"),
            InlineKeyboardButton("📅 Report", callback_data="menu:report"),
        ],
        [
            InlineKeyboardButton("🏦 Boxes", callback_data="menu:boxes"),
            InlineKeyboardButton("🥩 Grocery", callback_data="menu:grocery"),
            InlineKeyboardButton("🇮🇹 Bills", callback_data="menu:bills"),
        ],
        [
            InlineKeyboardButton("➕ €5 grocery", callback_data="qlog:500:grocery:quick_grocery"),
            InlineKeyboardButton("➕ €10 grocery", callback_data="qlog:1000:grocery:quick_grocery"),
            InlineKeyboardButton("➕ €20 grocery", callback_data="qlog:2000:grocery:quick_grocery"),
        ],
        [
            InlineKeyboardButton("🍷 €6 liquid", callback_data="qlog:600:liquid:drink"),
            InlineKeyboardButton("🍷 €12 liquid", callback_data="qlog:1200:liquid:drink"),
        ],
    ]
    return text, InlineKeyboardMarkup(rows)


# ---------- CSV Export ----------
def generate_csv_bytes(month: str | None = None) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["id", "date", "time", "kind", "category", "amount_eur", "description"])

    with get_connection() as conn:
        if month:
            rows = conn.execute(
                "SELECT id, created_at, kind, category, amount_cents, description "
                "FROM transactions WHERE created_at LIKE ? ORDER BY id ASC",
                (month + "%",),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, created_at, kind, category, amount_cents, description "
                "FROM transactions ORDER BY id ASC"
            ).fetchall()

    for tx_id, created_at, kind, category, cents, description in rows:
        dt_part = created_at[:10]
        tm_part = created_at[11:19]
        signed_eur = f"{cents / 100:.2f}" if kind == "income" else f"-{cents / 100:.2f}"
        writer.writerow([tx_id, dt_part, tm_part, kind, category, signed_eur, description])

    return buf.getvalue().encode("utf-8-sig")


# ---------- Helpers ----------
def euros(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    return f"{sign}€{abs(cents) / 100:,.2f}"


def parse_amount(text: str) -> int | None:
    try:
        amount = Decimal(text.replace(",", "."))
    except InvalidOperation:
        return None
    if amount <= 0:
        return None
    return int(amount * 100)


def is_allowed(update: Update) -> bool:
    return update.effective_user is not None and update.effective_user.id == ALLOWED_USER_ID


# ---------- Telegram handlers ----------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not is_allowed(update):
        await update.message.reply_text(
            f"Your Telegram user ID is {user_id}.\n"
            "Put it in ALLOWED_USER_ID and restart the bot to unlock it."
        )
        return
    await update.message.reply_text(
        "💶 Hi, I'm Benjies.\n\n"
        "Commands:\n"
        "  /menu  /help  /balance  /json  /sync_benjies  /last  /undo  /find  /top\n"
        "  /report  /pace  /budget  /needswant  /grocery\n"
        "  /bills  /fixed  /subscriptions  /export\n"
        "  /categories  /addcat  /tagcat  /gitem\n"
        "  /boxes  /box  /put  /take  /move  /boxreport\n"
        "  /reminder  /carry  /backup"
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        return
    topic = context.args[0].lower() if context.args else None
    if topic and topic in HELP_SECTIONS:
        await update.message.reply_text(HELP_SECTIONS[topic])
        return
    if topic:
        topics_list = ", ".join(HELP_SECTIONS.keys())
        await update.message.reply_text(
            f"Unknown help topic '{topic}'. Available topics: {topics_list}\n\n"
            + "\n\n".join(HELP_SECTIONS.values())
        )
        return
    await update.message.reply_text(
        "📖 Benjies Command Guide (use /help <topic> for one section: core, grocery, budget, bills, boxes, tools):\n\n"
        + "\n\n".join(HELP_SECTIONS.values())
    )


async def menu_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        return
    text, markup = build_quick_menu()
    await update.message.reply_text(text, reply_markup=markup)


async def balance(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        return
    income, expense = get_totals()
    await update.message.reply_text(
        f"💶 Balance\n"
        f"Income:   {euros(income)}\n"
        f"Expenses: {euros(expense)}\n"
        f"Left:     {euros(income - expense)}"
    )


def render_last_page(page: int) -> tuple[str, InlineKeyboardMarkup | None]:
    total = count_transactions()
    if total == 0:
        return "No records yet.", None
    max_page = max((total - 1) // PAGE_SIZE, 0)
    page = max(0, min(page, max_page))
    rows = get_page(page=page, page_size=PAGE_SIZE)

    lines = [f"🧾 Recent records (page {page + 1}/{max_page + 1}, {total} total):"]
    for _id, created_at, kind, cents, category, description in rows:
        sign = "+" if kind == "income" else "-"
        lines.append(f"{created_at[:10]}  {sign}{euros(cents)}  [{category}] {description}")

    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"lastpage:{page - 1}"))
    if page < max_page:
        nav.append(InlineKeyboardButton("Next ➡️", callback_data=f"lastpage:{page + 1}"))
    markup = InlineKeyboardMarkup([nav]) if nav else None
    return "\n".join(lines), markup


async def last(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        return
    page = 0
    if context.args and context.args[0].isdigit():
        page = max(int(context.args[0]) - 1, 0)
    text, markup = render_last_page(page)
    await update.message.reply_text(text, reply_markup=markup)


def render_search_page(
    query_text: str, matches: list[tuple], page: int
) -> tuple[str, InlineKeyboardMarkup | None]:
    total = len(matches)
    if total == 0:
        return f"🔍 No records matching '{query_text}'.", None
    max_page = max((total - 1) // PAGE_SIZE, 0)
    page = max(0, min(page, max_page))
    chunk = matches[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]
    sum_cents = sum(r[3] if r[2] == "income" else -r[3] for r in matches)

    lines = [
        f"🔍 Search '{query_text}' — {total} match(es), net {signed(sum_cents)} "
        f"(page {page + 1}/{max_page + 1}):"
    ]
    for _id, created_at, kind, cents, category, description in chunk:
        sign = "+" if kind == "income" else "-"
        lines.append(f"{created_at[:10]}  {sign}{euros(cents)}  [{category}] {description}")

    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"findpage:{page - 1}:{query_text}"))
    if page < max_page:
        nav.append(InlineKeyboardButton("Next ➡️", callback_data=f"findpage:{page + 1}:{query_text}"))
    markup = InlineKeyboardMarkup([nav]) if nav else None
    return "\n".join(lines), markup


async def find_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        return
    if not context.args:
        await update.message.reply_text(
            "🔍 Usage:\n"
            "  /find esselunga\n"
            "  /find cat:grocery\n"
            "  /find month:2026-11"
        )
        return
    query_text = " ".join(context.args).strip()
    matches = search_transactions(query_text)
    text, markup = render_search_page(query_text, matches, 0)
    await update.message.reply_text(text, reply_markup=markup)


async def top_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        return
    month = datetime.now().strftime("%Y-%m")
    cat_filter: str | None = None
    for arg in context.args:
        if re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", arg):
            month = arg
        else:
            cat_filter = arg.lower()
    await update.message.reply_text(build_top_leaderboard_text(month, cat_filter))


async def grocery_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        return
    month = datetime.now().strftime("%Y-%m")
    if context.args and re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", context.args[0]):
        month = context.args[0]
    await update.message.reply_text(build_grocery_breakdown_text(month))


async def gitem_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        return
    if len(context.args) != 2:
        await update.message.reply_text(
            "Usage: /gitem <word> <group>\n"
            "Example: /gitem steak meat_protein"
        )
        return
    kw = context.args[0].lower()
    grp = context.args[1].lower()
    set_grocery_item_group(kw, grp)
    await update.message.reply_text(f"🥩 Grocery keyword '{kw}' → {grp}")


async def undo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        return
    row = delete_last()
    if row is None:
        await update.message.reply_text("Nothing to undo.")
        return
    _id, kind, cents, description = row
    await update.message.reply_text(f"↩️ Deleted: {kind} {euros(cents)} {description}")


async def categories_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        return
    tags = get_category_tags()
    formatted = [f"{cat} ({tags.get(cat, 'want')})" for cat in get_categories()]
    await update.message.reply_text(
        "🏷️ Categories:\n"
        + ", ".join(formatted)
        + "\n\nAdd: /addcat name [need|want]\nTag: /tagcat name need|want"
    )


async def addcat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        return
    if len(context.args) not in (1, 2):
        await update.message.reply_text("Usage: /addcat name [need|want]")
        return
    name = context.args[0].lower()
    kind_tag = context.args[1].lower() if len(context.args) == 2 else "want"
    if kind_tag not in ("need", "want"):
        await update.message.reply_text("Tag must be 'need' or 'want'.")
        return
    if add_category(name, kind_tag):
        await update.message.reply_text(f"✅ Added category: {name} [{kind_tag}]")
    else:
        await update.message.reply_text(f"{name} already exists.")


async def tagcat_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        return
    if len(context.args) != 2 or context.args[1].lower() not in ("need", "want"):
        await update.message.reply_text("Usage: /tagcat grocery need   or   /tagcat fun want")
        return
    cat = context.args[0].lower()
    tag = context.args[1].lower()
    if set_category_tag(cat, tag):
        await update.message.reply_text(f"⚖️ Updated {cat} → {tag}")
    else:
        await update.message.reply_text(f"Unknown category: {cat}")


async def needswant_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        return
    month = datetime.now().strftime("%Y-%m")
    if context.args and re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", context.args[0]):
        month = context.args[0]
    await update.message.reply_text(build_needs_wants_text(month))


async def bills_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        return
    if context.args and context.args[0].lower() == "presets":
        for name, cents, day in ITALY_BILL_PRESETS:
            set_fixed_cost(name, cents, day)
        await update.message.reply_text(
            "🇮🇹 Loaded default Italian bill presets (luce, gas, acqua, fibra, mobile, atm_trenord, ai_tools).\n"
            "Adjust any amount or day with: /fixed add <name> <euro> <day>"
        )
        return
    await update.message.reply_text(build_bills_text())


async def subscriptions_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        return
    text, markup = build_subscriptions_view()
    await update.message.reply_text(text, reply_markup=markup)


async def fixed(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        return
    args = context.args
    usage = (
        "Usage:\n"
        "  /fixed                      (list)\n"
        "  /fixed add rent 450 1       (name, amount, day of month)\n"
        "  /fixed remove rent\n"
        "  /bills presets              (load common Italy bills)"
    )

    if not args:
        rows = list_fixed_costs()
        if not rows:
            await update.message.reply_text("No fixed costs yet.\n\n" + usage)
            return
        lines = [f"day {day:>2}  {euros(cents)}  {name}" for name, cents, day in rows]
        total = sum(cents for _, cents, _ in rows)
        await update.message.reply_text("\n".join(lines) + f"\n\nTotal per month: {euros(total)}")
        return

    action = args[0].lower()

    if action == "add" and len(args) in (3, 4):
        name = args[1].lower()
        cents = parse_amount(args[2])
        day = int(args[3]) if len(args) == 4 and args[3].isdigit() else 1
        if cents is None or not 1 <= day <= 31:
            await update.message.reply_text("Amount or day is not valid.\n\n" + usage)
            return
        set_fixed_cost(name, cents, day)
        await update.message.reply_text(f"✅ Saved fixed cost: {name} {euros(cents)} on day {day}")
        return

    if action == "remove" and len(args) == 2:
        if remove_fixed_cost(args[1].lower()):
            await update.message.reply_text(f"🗑️ Removed: {args[1].lower()}")
        else:
            await update.message.reply_text("I don't have a fixed cost with that name.")
        return

    await update.message.reply_text(usage)


async def pace_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        return
    await update.message.reply_text(build_pace_text())


async def budget(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        return
    args = context.args
    month = datetime.now().strftime("%Y-%m")
    usage = (
        "Usage:\n"
        "  /budget                     (show budgets and how much is used)\n"
        "  /budget set grocery 300     (monthly limit for a category)\n"
        "  /budget remove grocery\n"
        "  /budget suggest             (limits based on your last 3 months)\n"
        "  /budget apply               (save the suggested limits)"
    )

    if not args:
        budgets = list_budgets()
        if not budgets:
            await update.message.reply_text("No budgets yet.\n\n" + usage)
            return
        lines = []
        for category, limit in sorted(budgets.items()):
            spent = category_spent(category, month)
            pct = spent / limit * 100
            icon = "🚨" if pct >= 100 else ("⚠️" if pct >= 80 else "✅")
            lines.append(f"{icon} {category:<10} {euros(spent)} / {euros(limit)}  ({pct:.0f}%)")
        await update.message.reply_text(f"📊 Budgets for {month}\n" + "\n".join(lines))
        return

    action = args[0].lower()

    if action == "set" and len(args) == 3:
        category = args[1].lower()
        cents = parse_amount(args[2])
        if category not in get_categories():
            await update.message.reply_text(
                f"Unknown category: {category}. See /categories or add it with /addcat."
            )
            return
        if cents is None:
            await update.message.reply_text("That amount doesn't look right.")
            return
        set_budget(category, cents)
        await update.message.reply_text(f"✅ Budget for {category}: {euros(cents)} per month")
        return

    if action == "remove" and len(args) == 2:
        if remove_budget(args[1].lower()):
            await update.message.reply_text(f"🗑️ Removed budget: {args[1].lower()}")
        else:
            await update.message.reply_text("I don't have a budget for that category.")
        return

    if action in ("suggest", "apply") and len(args) == 1:
        suggestions, months_used = suggest_budgets(month)
        if not suggestions:
            await update.message.reply_text(
                "Not enough history yet. I need at least one full past month of expenses."
            )
            return
        if action == "apply":
            for category, cents in suggestions.items():
                set_budget(category, cents)
            await update.message.reply_text(f"✅ Saved {len(suggestions)} budgets. See /budget")
            return
        lines = [
            f"  {category:<10} {euros(cents)}"
            for category, cents in sorted(suggestions.items(), key=lambda item: -item[1])
        ]
        await update.message.reply_text(
            f"📈 Suggested monthly limits (average of {months_used} past month(s) + 10%):\n"
            + "\n".join(lines)
            + "\n\nSave them with /budget apply, or choose your own with /budget set."
        )
        return

    await update.message.reply_text(usage)


def build_report(month: str) -> str:
    now = month_numbers(month)
    left = now["income"] - now["fixed"] - now["variable"]
    lines = [
        f"📅 Monthly Report — {month}",
        f"Income:         {euros(now['income'])}",
        f"Fixed costs:    {euros(now['fixed'])}  (monthly total)",
        f"Variable spent: {euros(now['variable'])}",
        f"Left:           {euros(left)}",
    ]

    if now["variable"] > 0:
        need_c, want_c = needs_wants_for_month(month)
        lines.append(
            f"Needs / Wants:  {euros(need_c)} ({need_c / now['variable'] * 100:.0f}%) / "
            f"{euros(want_c)} ({want_c / now['variable'] * 100:.0f}%)"
        )

    carried = carried_over(month)
    puts = month_puts(month)
    if carried or puts:
        if carried:
            lines.append(f"Carried over:   {euros(carried)}  (from earlier months)")
        if puts:
            lines.append(f"Put in boxes:   {euros(puts)}")
        lines.append(f"Unallocated:    {euros(carried + left - puts)}")

    if now["by_category"]:
        lines.append("")
        lines.append("By category:")
        budgets = list_budgets()
        for category, cents in now["by_category"]:
            share = cents / now["variable"] * 100
            text = f"  {category:<10} {euros(cents)}  ({share:.0f}%)"
            if category in budgets:
                text += f"  of {euros(budgets[category])} budget"
            lines.append(text)

    before = month_numbers(previous_month(month))
    if before["variable"] > 0:
        change = (now["variable"] - before["variable"]) / before["variable"] * 100
        lines.append("")
        lines.append(
            f"Variable spending vs {previous_month(month)}: "
            f"{euros(before['variable'])} -> {euros(now['variable'])} ({change:+.0f}%)"
        )
    return "\n".join(lines)


async def report(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        return
    month = datetime.now().strftime("%Y-%m")
    if context.args:
        if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", context.args[0]):
            await update.message.reply_text("Use a month like: /report 2026-10")
            return
        month = context.args[0]
    await update.message.reply_text(build_report(month))


async def export_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        return
    month: str | None = None
    if context.args:
        if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", context.args[0]):
            await update.message.reply_text("Use: /export   or   /export 2026-11")
            return
        month = context.args[0]

    data = generate_csv_bytes(month)
    filename = f"benjies_{month}.csv" if month else "benjies_all.csv"
    bio = io.BytesIO(data)
    bio.name = filename
    await update.message.reply_document(
        document=bio,
        filename=filename,
        caption=f"📊 CSV export ({month or 'all transactions'})",
    )


async def box_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        return
    args = context.args
    usage = (
        "Usage:\n"
        "  /box add emergency\n"
        "  /box goal emergency 1000   (set target; 0 clears goal)\n"
        "  /box remove emergency      (only when empty)"
    )
    if len(args) < 2:
        await update.message.reply_text(usage)
        return

    action = args[0].lower()
    name = args[1].lower()

    if action == "add" and len(args) == 2:
        if not BOX_NAME_PATTERN.fullmatch(name):
            await update.message.reply_text("Invalid name.\n\n" + usage)
        elif add_box(name):
            await update.message.reply_text(f"✅ Created box: {name}")
        else:
            await update.message.reply_text(f"The box {name} already exists.")
        return

    if action == "goal" and len(args) == 3:
        if name not in list_boxes():
            await update.message.reply_text("No box with that name. See /boxes")
            return
        if args[2].strip() == "0":
            set_box_goal(name, None)
            await update.message.reply_text(f"🎯 Cleared target for {name}.")
            return
        goal_cents = parse_amount(args[2])
        if goal_cents is None:
            await update.message.reply_text("Goal amount doesn't look right.")
            return
        set_box_goal(name, goal_cents)
        bal = box_balances().get(name, 0)
        await update.message.reply_text(
            f"🎯 Target for {name}: {euros(goal_cents)}\n{format_progress_bar(bal, goal_cents)}"
        )
        return

    if action == "remove" and len(args) == 2:
        if name not in list_boxes():
            await update.message.reply_text("No box with that name. See /boxes")
            return
        balance_now = box_balances().get(name, 0)
        if balance_now != 0:
            await update.message.reply_text(
                f"{name} still holds {euros(balance_now)}. "
                "Empty it first with /move or /take, then remove it."
            )
            return
        remove_box(name)
        await update.message.reply_text(f"🗑️ Removed box: {name}")
        return

    await update.message.reply_text(usage)


async def boxes_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        return
    text, markup = build_boxes_overview_text()
    await update.message.reply_text(text, reply_markup=markup)


async def put(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        return
    args = context.args
    if len(args) < 2:
        await update.message.reply_text("Usage: /put emergency 100 optional note")
        return
    box, cents, note = args[0].lower(), parse_amount(args[1]), " ".join(args[2:])
    if box not in list_boxes():
        await update.message.reply_text(f"No box called {box}. See /boxes")
        return
    if cents is None:
        await update.message.reply_text("That amount doesn't look right.")
        return

    month = datetime.now().strftime("%Y-%m")
    available = unallocated(month)
    add_box_move("put", box, None, cents, note)
    new_bal = box_balances()[box]
    goal = get_box_goals().get(box)
    message = f"✅ Put {euros(cents)} into {box}. It now holds {euros(new_bal)}."
    if goal and goal > 0:
        message += f"\n🎯 {format_progress_bar(new_bal, goal)}"
    if cents > available:
        message += (
            f"\n\n⚠️ Note: that is more than the {euros(max(available, 0))} "
            f"you had left to allocate in {month}."
        )
    await update.message.reply_text(message)


async def take(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        return
    args = context.args
    if len(args) < 2:
        await update.message.reply_text("Usage: /take emergency 50 optional note")
        return
    box, cents, note = args[0].lower(), parse_amount(args[1]), " ".join(args[2:])
    if box not in list_boxes():
        await update.message.reply_text(f"No box called {box}. See /boxes")
        return
    if cents is None:
        await update.message.reply_text("That amount doesn't look right.")
        return
    if cents > box_balances()[box]:
        await update.message.reply_text(f"{box} only holds {euros(box_balances()[box])}.")
        return
    add_box_move("take", box, None, cents, note)
    await update.message.reply_text(
        f"📤 Took {euros(cents)} out of {box}. It now holds {euros(box_balances()[box])}."
    )


async def move(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        return
    args = context.args
    if len(args) < 3:
        await update.message.reply_text("Usage: /move emergency travel 30 optional note")
        return
    source, target = args[0].lower(), args[1].lower()
    cents, note = parse_amount(args[2]), " ".join(args[3:])
    boxes = list_boxes()
    if source not in boxes or target not in boxes:
        await update.message.reply_text("One of those boxes does not exist. See /boxes")
        return
    if source == target:
        await update.message.reply_text("Choose two different boxes.")
        return
    if cents is None:
        await update.message.reply_text("That amount doesn't look right.")
        return
    if cents > box_balances()[source]:
        await update.message.reply_text(f"{source} only holds {euros(box_balances()[source])}.")
        return
    add_box_move("move", source, target, cents, note)
    balances = box_balances()
    await update.message.reply_text(
        f"🔄 Moved {euros(cents)} from {source} to {target}.\n"
        f"{source}: {euros(balances[source])}   {target}: {euros(balances[target])}"
    )


def build_boxreport(month: str) -> str | None:
    start = box_balances(before=f"{month}-01")
    flows = box_month_flows(month)
    goals = get_box_goals()
    listed = list_boxes()
    names = sorted(set(listed) | set(start) | set(flows))

    lines = [f"🏦 Boxes report for {month}", ""]
    total_start = total_end = 0
    for name in names:
        before = start.get(name, 0)
        flow = flows.get(name, {"put": 0, "take": 0, "move": 0})
        after = before + flow["put"] + flow["take"] + flow["move"]
        if name not in listed and before == 0 and not any(flow.values()):
            continue
        total_start += before
        total_end += after

        growth = f" ({(after - before) / before * 100:+.0f}%)" if before > 0 else ""
        lines.append(f"{name}: {euros(before)} -> {euros(after)}{growth}")
        goal = goals.get(name)
        if goal and goal > 0:
            lines.append(f"   🎯 {format_progress_bar(after, goal)}")
        parts = []
        if flow["put"]:
            parts.append(f"put {signed(flow['put'])}")
        if flow["take"]:
            parts.append(f"taken {signed(flow['take'])}")
        if flow["move"]:
            parts.append(f"moved {signed(flow['move'])}")
        lines.append("   " + (" | ".join(parts) if parts else "no activity"))

    if len(lines) == 2:
        return None

    growth = (
        f" ({(total_end - total_start) / total_start * 100:+.0f}%)" if total_start > 0 else ""
    )
    lines.append("")
    lines.append(f"All boxes: {euros(total_start)} -> {euros(total_end)}{growth}")
    puts_now, puts_before = month_puts(month), month_puts(previous_month(month))
    lines.append(f"Put in boxes: {euros(puts_now)}  (previous month: {euros(puts_before)})")
    return "\n".join(lines)


async def boxreport(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        return
    month = datetime.now().strftime("%Y-%m")
    if context.args:
        if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", context.args[0]):
            await update.message.reply_text("Use a month like: /boxreport 2026-10")
            return
        month = context.args[0]
    text = build_boxreport(month)
    if text is None:
        await update.message.reply_text("No boxes yet. Create one with /box add emergency")
        return
    await update.message.reply_text(text)


async def boxlog(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        return
    rows = last_box_moves()
    if not rows:
        await update.message.reply_text("No box actions yet.")
        return
    await update.message.reply_text(
        "\n".join(
            f"{created_at[:10]}  {describe_move(kind, box, to_box, cents, note)}"
            for created_at, kind, box, to_box, cents, note in rows
        )
    )


async def undobox(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        return
    row = delete_last_box_move()
    if row is None:
        await update.message.reply_text("Nothing to undo.")
        return
    _id, kind, box, to_box, cents, note = row
    await update.message.reply_text("↩️ Deleted: " + describe_move(kind, box, to_box, cents, note))


# ---------- Receipt Photo / OCR Handler ----------
def extract_receipt_amount_cents(image_bytes: bytes) -> int | None:
    try:
        from PIL import Image
        import pytesseract
    except ImportError:
        return None

    try:
        img = Image.open(io.BytesIO(image_bytes))
        raw_text = pytesseract.image_to_string(img)
    except Exception:
        return None

    candidates: list[int] = []
    for match in AMOUNT_TOKEN_PATTERN.finditer(raw_text):
        cents = parse_amount(match.group(1))
        if cents is not None and 50 <= cents <= 200000:
            candidates.append(cents)
    return max(candidates) if candidates else None


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update) or not update.message or not update.message.photo:
        return

    photo = update.message.photo[-1]
    tg_file = await photo.get_file()
    raw_bytes = await tg_file.download_as_bytearray()
    detected_cents = extract_receipt_amount_cents(bytes(raw_bytes))
    note = (update.message.caption or "receipt").strip()

    if detected_cents is not None:
        category, description, matched_known = split_category(note)
        tx_id = add_transaction("expense", detected_cents, category, description)
        income, expense = get_totals()
        msg = (
            f"🧾 Receipt logged: {euros(detected_cents)} [{category}] {description}\n"
            f"Left: {euros(income - expense)}"
        )
        warn = budget_warning(category, detected_cents)
        if warn:
            msg += "\n\n" + warn
        if not matched_known:
            msg += "\n\nTap a category to file & learn:"
            await update.message.reply_text(msg, reply_markup=build_category_keyboard(tx_id, category))
        else:
            await update.message.reply_text(msg)
        return

    safe_note = note[:24].replace(":", " ")
    buttons = [
        [
            InlineKeyboardButton(euros(amt), callback_data=f"rcpt:{amt}:{safe_note}")
            for amt in RECEIPT_QUICK_AMOUNTS[:3]
        ],
        [
            InlineKeyboardButton(euros(amt), callback_data=f"rcpt:{amt}:{safe_note}")
            for amt in RECEIPT_QUICK_AMOUNTS[3:]
        ],
    ]
    await update.message.reply_text(
        f"🧾 Receipt received ({safe_note}). Tap an amount to log or type e.g. `18,40 grocery esselunga`:",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


# ---------- Callback handlers (inline buttons) ----------
async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update) or not update.callback_query:
        return
    query = update.callback_query
    data = query.data or ""
    await query.answer()

    if data.startswith("menu:"):
        section = data.split(":", 1)[1]
        month = datetime.now().strftime("%Y-%m")
        if section == "balance":
            income, expense = get_totals()
            await query.message.reply_text(
                f"💶 Balance\nIncome:   {euros(income)}\nExpenses: {euros(expense)}\nLeft:     {euros(income - expense)}"
            )
        elif section == "pace":
            await query.message.reply_text(build_pace_text())
        elif section == "report":
            await query.message.reply_text(build_report(month))
        elif section == "boxes":
            text, markup = build_boxes_overview_text()
            await query.message.reply_text(text, reply_markup=markup)
        elif section == "grocery":
            await query.message.reply_text(build_grocery_breakdown_text(month))
        elif section == "bills":
            await query.message.reply_text(build_bills_text())
        return

    if data.startswith("qlog:"):
        parts = data.split(":", 3)
        if len(parts) != 4 or not parts[1].isdigit():
            return
        cents = int(parts[1])
        cat = parts[2]
        desc = parts[3]
        if cat not in get_categories():
            return
        add_transaction("expense", cents, cat, desc)
        income, expense = get_totals()
        msg = f"✅ Quick-logged: {euros(cents)} [{cat}] {desc}\nLeft: {euros(income - expense)}"
        warn = budget_warning(cat, cents)
        if warn:
            msg += "\n\n" + warn
        await query.message.reply_text(msg)
        return

    if data.startswith("setcat:"):
        parts = data.split(":", 2)
        if len(parts) != 3 or not parts[1].isdigit():
            return
        tx_id = int(parts[1])
        new_cat = parts[2]
        if new_cat not in get_categories():
            return
        tx = get_transaction(tx_id)
        if not tx:
            await query.edit_message_reply_markup(reply_markup=None)
            return
        _id, created_at, kind, cents, _old_cat, description = tx
        update_transaction_category(tx_id, new_cat)
        for word in description.split():
            cleaned = word.strip(".,!?()").lower()
            if cleaned and cleaned != "(no description)" and len(cleaned) >= 2:
                learn_keyword(cleaned, new_cat)

        income, expense = get_totals()
        text = (
            f"Saved {kind}: {euros(cents)} [{new_cat}] {description}\n"
            f"Left: {euros(income - expense)}"
        )
        warning = budget_warning(new_cat, 0)
        if warning:
            text += "\n\n" + warning
        await query.edit_message_text(
            text=text,
            reply_markup=build_category_keyboard(tx_id, new_cat),
        )
        return

    if data.startswith("subadd:"):
        parts = data.split(":", 3)
        if len(parts) != 4 or not parts[2].isdigit() or not parts[3].isdigit():
            return
        slug = parts[1]
        cents = int(parts[2])
        due_day = int(parts[3])
        set_fixed_cost(slug, cents, due_day)
        new_text, new_markup = build_subscriptions_view()
        await query.edit_message_text(
            text=f"✅ Added {slug} ({euros(cents)}, day {due_day}) to fixed bills.\n\n{new_text}",
            reply_markup=new_markup,
        )
        return

    if data.startswith("lastpage:"):
        raw_page = data.split(":", 1)[1]
        if not raw_page.isdigit():
            return
        text, markup = render_last_page(int(raw_page))
        await query.edit_message_text(text=text, reply_markup=markup)
        return

    if data.startswith("findpage:"):
        parts = data.split(":", 2)
        if len(parts) != 3 or not parts[1].isdigit():
            return
        page_num = int(parts[1])
        q_text = parts[2]
        matches = search_transactions(q_text)
        text, markup = render_search_page(q_text, matches, page_num)
        await query.edit_message_text(text=text, reply_markup=markup)
        return

    if data.startswith("rcpt:"):
        parts = data.split(":", 2)
        if len(parts) != 3 or not parts[1].isdigit():
            return
        cents = int(parts[1])
        desc = parts[2] or "receipt"
        category, description, _ = split_category(desc)
        tx_id = add_transaction("expense", cents, category, description)
        income, expense = get_totals()
        text = (
            f"🧾 Saved expense: {euros(cents)} [{category}] {description}\n"
            f"Left: {euros(income - expense)}"
        )
        warning = budget_warning(category, cents)
        if warning:
            text += "\n\n" + warning
        await query.edit_message_text(
            text=text,
            reply_markup=build_category_keyboard(tx_id, category),
        )
        return

    if data.startswith("sweep:"):
        parts = data.split(":", 2)
        if len(parts) != 3 or not parts[2].isdigit():
            return
        box = parts[1]
        pct = int(parts[2])
        if box not in list_boxes() or pct not in (25, 50, 100):
            return
        month = datetime.now().strftime("%Y-%m")
        avail = unallocated(month)
        if avail <= 0:
            await query.edit_message_text("No unallocated funds left to sweep.")
            return
        sweep_cents = avail if pct == 100 else (avail * pct) // 100
        if sweep_cents <= 0:
            await query.edit_message_text("Amount too small to sweep.")
            return
        add_box_move("put", box, None, sweep_cents, f"eom sweep {pct}%")
        await query.edit_message_text(
            f"🧹 Swept {euros(sweep_cents)} ({pct}%) into {box}. "
            f"New balance: {euros(box_balances()[box])}."
        )
        return

    if data == "boxhome":
        text, markup = build_boxes_overview_text()
        await query.edit_message_text(text=text, reply_markup=markup)
        return

    if data.startswith("boxpick:"):
        box = data.split(":", 1)[1]
        if box not in list_boxes():
            return
        month = datetime.now().strftime("%Y-%m")
        avail = unallocated(month)
        bal = box_balances().get(box, 0)
        goal = get_box_goals().get(box)
        goal_line = f"\n🎯 {format_progress_bar(bal, goal)}" if goal and goal > 0 else ""
        await query.edit_message_text(
            text=(
                f"Box: {box} (current balance: {euros(bal)}){goal_line}\n"
                f"Unallocated in {month}: {euros(avail)}\n\n"
                "Choose how much to put in:"
            ),
            reply_markup=build_box_put_keyboard(box, avail),
        )
        return

    if data.startswith("boxput:"):
        parts = data.split(":", 2)
        if len(parts) != 3:
            return
        box, raw_amt = parts[1], parts[2]
        if box not in list_boxes():
            return
        month = datetime.now().strftime("%Y-%m")
        avail = unallocated(month)
        if raw_amt == "all":
            if avail <= 0:
                await query.edit_message_text("No unallocated money left to put in.")
                return
            cents = avail
        else:
            if not raw_amt.isdigit():
                return
            cents = int(raw_amt)
        add_box_move("put", box, None, cents, "button split")
        text, markup = build_boxes_overview_text()
        await query.edit_message_text(
            text=f"✅ Put {euros(cents)} into {box}.\n\n" + text,
            reply_markup=markup,
        )


# ---------- Backups ----------
BACKUP_DIR = os.environ.get("BENJIES_BACKUP_DIR", "backups")
KEEP_BACKUPS = 30


def make_backup() -> str:
    backup_dir = os.path.abspath(BACKUP_DIR)
    os.makedirs(backup_dir, exist_ok=True)
    path = os.path.join(backup_dir, f"benjies_{datetime.now():%Y-%m-%d}.db")
    source = get_connection()
    target = sqlite3.connect(path)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()
    old_files = sorted(
        name for name in os.listdir(backup_dir)
        if name.startswith("benjies_") and name.endswith(".db")
    )
    keep = max(KEEP_BACKUPS, 0)
    trim_files = old_files[:-keep] if keep > 0 else old_files
    for name in trim_files:
        os.remove(os.path.join(backup_dir, name))
    return path


# ---------- Scheduled Jobs ----------
def period_totals(first_day: date, last_day: date) -> tuple[int, int, list[tuple]]:
    low = first_day.isoformat()
    high = (last_day + timedelta(days=1)).isoformat()
    with get_connection() as conn:
        income = conn.execute(
            "SELECT COALESCE(SUM(amount_cents), 0) FROM transactions "
            "WHERE kind = 'income' AND created_at >= ? AND created_at < ?",
            (low, high),
        ).fetchone()[0]
        by_category = conn.execute(
            "SELECT category, SUM(amount_cents) FROM transactions "
            "WHERE kind = 'expense' AND created_at >= ? AND created_at < ? "
            "GROUP BY category ORDER BY 2 DESC",
            (low, high),
        ).fetchall()
    return income, sum(cents for _, cents in by_category), by_category


def build_weekly_report(last_day: date) -> str:
    first_day = last_day - timedelta(days=6)
    income, spent, by_category = period_totals(first_day, last_day)
    _, spent_before, _ = period_totals(first_day - timedelta(days=7), first_day - timedelta(days=1))

    lines = [
        f"📅 Weekly report: {first_day} to {last_day}",
        f"Spent:  {euros(spent)}",
        f"Income: {euros(income)}",
    ]
    if spent_before > 0:
        change = (spent - spent_before) / spent_before * 100
        lines.append(f"Previous 7 days: {euros(spent_before)} ({change:+.0f}%)")
    if by_category:
        lines.append("")
        lines.append("By category:")
        for category, cents in by_category:
            lines.append(f"  {category:<10} {euros(cents)}")

    month = last_day.strftime("%Y-%m")
    budgets = list_budgets()
    if budgets:
        lines.append("")
        lines.append(f"Budgets so far in {month}:")
        for category, limit in sorted(budgets.items()):
            used = category_spent(category, month)
            lines.append(f"  {category:<10} {euros(used)} / {euros(limit)}  ({used / limit * 100:.0f}%)")

    if list_boxes():
        lines.append("")
        lines.append(f"🏦 Total in boxes: {euros(sum(box_balances().values()))}")
    return "\n".join(lines)


def build_due_soon_alerts(ref_date: date | None = None) -> str | None:
    today = ref_date or date.today()
    due_items: list[str] = []
    for name, cents, day in list_fixed_costs():
        eta = days_until_due(day, today)
        if eta == 0:
            due_items.append(f"  • {name}: {euros(cents)} — due TODAY")
        elif eta in (1, 2):
            due_items.append(f"  • {name}: {euros(cents)} — due in {eta} day(s) (day {day})")
    if not due_items:
        return None
    return "🔔 Upcoming Bill Alert:\n" + "\n".join(due_items)


async def due_alert_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    alert_text = build_due_soon_alerts()
    if alert_text:
        await context.bot.send_message(chat_id=ALLOWED_USER_ID, text=alert_text)


async def reminder_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    if get_setting("reminder", "on") != "on":
        return
    today = datetime.now().strftime("%Y-%m-%d")
    with get_connection() as conn:
        logged = conn.execute(
            "SELECT COUNT(*) FROM transactions WHERE created_at LIKE ?", (today + "%",)
        ).fetchone()[0]
    if logged:
        return
    await context.bot.send_message(
        chat_id=ALLOWED_USER_ID,
        text=(
            "🌙 It's 23:00 and I have nothing logged for today.\n"
            "Did you spend or earn anything? Send it now, for example: 12 grocery lunch\n"
            "(Turn this reminder off with /reminder off)"
        ),
    )


async def weekly_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    await context.bot.send_message(
        chat_id=ALLOWED_USER_ID, text=build_weekly_report(date.today())
    )


async def monthly_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    month = previous_month(datetime.now().strftime("%Y-%m"))
    await context.bot.send_message(chat_id=ALLOWED_USER_ID, text=build_report(month))
    boxes_text = build_boxreport(month)
    if boxes_text:
        await context.bot.send_message(chat_id=ALLOWED_USER_ID, text=boxes_text)


async def eom_sweep_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    today = date.today()
    last_day = calendar.monthrange(today.year, today.month)[1]
    if today.day != last_day:
        return
    prompt = build_sweep_prompt(today.strftime("%Y-%m"))
    if prompt:
        text, markup = prompt
        await context.bot.send_message(chat_id=ALLOWED_USER_ID, text=text, reply_markup=markup)


async def backup_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    path = make_backup()
    ok, detail = sync_benjies_github_status("sync: scheduled backup")
    print("Backup saved:", path, "| GitHub:", ok, detail)


def get_timezone():
    name = os.environ.get("BENJIES_TZ")
    try:
        if name:
            from zoneinfo import ZoneInfo

            return ZoneInfo(name)
        from tzlocal import get_localzone

        return get_localzone()
    except Exception as error:
        print(f"Could not find the timezone ({error}). Using UTC.")
        from datetime import timezone

        return timezone.utc


def schedule_jobs(app: Application) -> None:
    if app.job_queue is None:
        print(
            "Reminders and automatic reports are OFF. Install the extras with:\n"
            '  pip install "python-telegram-bot[job-queue]" tzdata'
        )
        return
    if not ALLOWED_USER_ID:
        print("Set ALLOWED_USER_ID to turn on reminders and automatic reports.")
        return
    tz = get_timezone()
    queue = app.job_queue
    queue.run_daily(due_alert_job, time(8, 30, tzinfo=tz), name="due_alert")
    queue.run_daily(reminder_job, time(23, 0, tzinfo=tz), name="reminder")
    queue.run_daily(weekly_job, time(20, 0, tzinfo=tz), days=(0,), name="weekly")
    queue.run_monthly(monthly_job, time(9, 0, tzinfo=tz), day=1, name="monthly")
    queue.run_daily(eom_sweep_job, time(21, 0, tzinfo=tz), name="eom_sweep")
    queue.run_daily(backup_job, time(23, 30, tzinfo=tz), name="backup")
    print(f"Scheduled: due alert 08:30, reminder 23:00, weekly Sun 20:00, monthly 1st 09:00, sweep 21:00, backup 23:30 ({tz})")


async def post_init(app: Application) -> None:
    await app.bot.set_my_commands(BOT_COMMANDS)


async def reminder_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        return
    if context.args and context.args[0].lower() in ("on", "off"):
        set_setting("reminder", context.args[0].lower())
    status = get_setting("reminder", "on")
    await update.message.reply_text(
        f"🌙 The 23:00 reminder is {status}. Change it with /reminder on or /reminder off."
    )


async def carry_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        return
    if context.args:
        if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", context.args[0]):
            await update.message.reply_text("Use a month like: /carry 2026-12")
            return
        set_setting("carry_start", context.args[0])
    start = carry_start()
    if start is None:
        await update.message.reply_text("Carry-over starts after your first record.")
        return
    await update.message.reply_text(
        f"Leftover money is carried forward starting from {start}.\n"
        "Change it with /carry YYYY-MM  (the first month you recorded completely)."
    )


async def backup_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        return
    path = make_backup()
    ok, detail = await asyncio.to_thread(
        sync_benjies_github_status, "sync: manual backup"
    )
    with open(path, "rb") as file:
        await update.message.reply_document(
            document=file,
            filename=os.path.basename(path),
            caption=f"GitHub: {'✅' if ok else '❌'} {detail}",
        )


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        return
    match = MESSAGE_PATTERN.match(update.message.text)
    if not match:
        await update.message.reply_text("I didn't understand. Try: 45 pizza  or  +2000 salary")
        return

    sign, amount_text, rest = match.groups()
    cents = parse_amount(amount_text)
    if cents is None:
        await update.message.reply_text("That amount doesn't look right.")
        return

    rest = rest.strip()
    matched_known = False
    if sign == "+":
        kind, category, description = "income", "income", rest or "(no description)"
    else:
        kind = "expense"
        category, description, matched_known = split_category(rest)

    tx_id = add_transaction(kind, cents, category, description)
    income, expense = get_totals()
    message = (
        f"Saved {kind}: {euros(cents)} [{category}] {description}\n"
        f"Left: {euros(income - expense)}"
    )
    markup = None
    if kind == "expense":
        warning = budget_warning(category, cents)
        if warning:
            message += "\n\n" + warning
        if not matched_known:
            message += "\n\nTap a category to file & learn:"
            markup = build_category_keyboard(tx_id, category)
    await update.message.reply_text(message, reply_markup=markup)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    print("Error:", context.error)


# ---------- Main ----------
def main() -> None:
    init_db()
    tok, rep, br, path = get_github_benjies_config()
    logger.info(
        "Benjies GitHub config: repo=%r branch=%r path=%r token_set=%s",
        rep,
        br,
        path,
        bool(tok),
    )

    app = (
        Application.builder()
        .token(TOKEN)
        .post_init(post_init)
        .connect_timeout(30)
        .read_timeout(30)
        .write_timeout(30)
        .pool_timeout(30)
        .get_updates_connect_timeout(30)
        .get_updates_read_timeout(30)
        .build()
    )
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("menu", menu_command))
    app.add_handler(CommandHandler("balance", balance))
    app.add_handler(CommandHandler("last", last))
    app.add_handler(CommandHandler("find", find_command))
    app.add_handler(CommandHandler("top", top_command))
    app.add_handler(CommandHandler("grocery", grocery_command))
    app.add_handler(CommandHandler("json", json_command))
    app.add_handler(CommandHandler("sync_benjies", sync_benjies_command))
    app.add_handler(CommandHandler("gitem", gitem_command))
    app.add_handler(CommandHandler("undo", undo))
    app.add_handler(CommandHandler("categories", categories_command))
    app.add_handler(CommandHandler("addcat", addcat))
    app.add_handler(CommandHandler("tagcat", tagcat_command))
    app.add_handler(CommandHandler("needswant", needswant_command))
    app.add_handler(CommandHandler("bills", bills_command))
    app.add_handler(CommandHandler("subscriptions", subscriptions_command))
    app.add_handler(CommandHandler("fixed", fixed))
    app.add_handler(CommandHandler("pace", pace_command))
    app.add_handler(CommandHandler("report", report))
    app.add_handler(CommandHandler("export", export_command))
    app.add_handler(CommandHandler("budget", budget))
    app.add_handler(CommandHandler("box", box_command))
    app.add_handler(CommandHandler("boxes", boxes_command))
    app.add_handler(CommandHandler("put", put))
    app.add_handler(CommandHandler("take", take))
    app.add_handler(CommandHandler("move", move))
    app.add_handler(CommandHandler("boxreport", boxreport))
    app.add_handler(CommandHandler("boxlog", boxlog))
    app.add_handler(CommandHandler("undobox", undobox))
    app.add_handler(CommandHandler("reminder", reminder_command))
    app.add_handler(CommandHandler("carry", carry_command))
    app.add_handler(CommandHandler("backup", backup_command))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_error_handler(on_error)
    schedule_jobs(app)
    print("Backup saved:", make_backup())
    ok, detail = sync_benjies_github_status("sync: startup benjies_sync.json")
    print(f"GitHub sync: ok={ok} ({detail})")
    print("Benjies is running. Press Ctrl+C to stop.")
    app.run_polling()


if __name__ == "__main__":
    main()
