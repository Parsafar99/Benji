import asyncio
import csv
import io
import os
import random
import re
import sqlite3
import aiohttp
from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    BotCommand,
)
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

# --- CONFIGURATION (GitHub + Railway Env Vars with Local Fallback) ---
BOT_TOKEN = os.environ.get("BOT_TOKEN", "9196679452:AAEdy3X6cvnOIxSBK4A6CIKNazdR8UhPzhk")
ADMIN_USER_ID = int(os.environ.get("ADMIN_USER_ID", "395992605"))
DB_PATH = os.environ.get("DB_PATH", "music_catalog.db")
PAGE_SIZE = 10

DEEZER_BASE = "https://api.deezer.com"
ITUNES_BASE = "https://itunes.apple.com"
MUSICBRAINZ_BASE = "https://musicbrainz.org/ws/2"
HTTP_HEADERS = {"User-Agent": "PersonalMusicCatalogBot/1.0 (railway-bot)"}

# Optional: username of an authorized inline music bot you use (without @), or leave ""
INLINE_MUSIC_BOT = os.environ.get("INLINE_MUSIC_BOT", "")

ALBUM_GENRE_CACHE = {}


def get_db():
    db_dir = os.path.dirname(DB_PATH)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("""
        CREATE TABLE IF NOT EXISTS tracks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_id INTEGER NOT NULL,
            channel_title TEXT,
            channel_username TEXT,
            message_id INTEGER NOT NULL,
            title TEXT,
            performer TEXT,
            duration INTEGER,
            genre TEXT DEFAULT 'Unknown',
            is_hof INTEGER DEFAULT 0,
            date TEXT,
            UNIQUE(channel_id, message_id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS seen_recommendations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            artist TEXT NOT NULL,
            title TEXT NOT NULL,
            UNIQUE(artist, title)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS collections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS collection_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            collection_id INTEGER NOT NULL,
            track_id INTEGER NOT NULL,
            position INTEGER NOT NULL,
            UNIQUE(collection_id, track_id),
            FOREIGN KEY (collection_id) REFERENCES collections(id) ON DELETE CASCADE,
            FOREIGN KEY (track_id) REFERENCES tracks(id) ON DELETE CASCADE
        )
    """)
    conn.commit()
    return conn


def escape_html(text: str) -> str:
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def make_post_link(channel_id: int, channel_username: str | None, message_id: int) -> str:
    if channel_username:
        return f"https://t.me/{channel_username}/{message_id}"
    clean_id = str(channel_id).removeprefix("-100")
    return f"https://t.me/c/{clean_id}/{message_id}"


def clean_artist_name(artist: str) -> str:
    s = (artist or "").strip()
    s = re.split(r"\s+(?:feat\.?|ft\.?|featuring|with|x|&)\s+", s, maxsplit=1, flags=re.IGNORECASE)[0]
    s = re.sub(r"[\(\[\{].*?[\)\]\}]", "", s).strip()
    return s or (artist or "").strip()


# --- NETWORK DIAGNOSTICS + MULTI-API CLIENTS ---
async def http_get_json(url: str, params: dict | None = None, headers: dict | None = None) -> tuple[dict, str | None]:
    """Returns (json_data, error_reason). Prints clear diagnostics on network/HTTP errors."""
    req_headers = {**HTTP_HEADERS, **(headers or {})}
    try:
        timeout = aiohttp.ClientTimeout(total=12)
        async with aiohttp.ClientSession(headers=req_headers, timeout=timeout) as session:
            async with session.get(url, params=params) as resp:
                raw_text = await resp.text()
                if resp.status != 200:
                    err = f"HTTP {resp.status} from {url}"
                    print(f"[API ERROR] {err}: {raw_text[:200]}")
                    return {}, err
                try:
                    data = await resp.json(content_type=None)
                except Exception as parse_err:
                    err = f"Invalid JSON from {url}: {parse_err}"
                    print(f"[API ERROR] {err} | body={raw_text[:200]}")
                    return {}, err
                if isinstance(data, dict) and data.get("error"):
                    api_err = data["error"]
                    msg = api_err.get("message", str(api_err)) if isinstance(api_err, dict) else str(api_err)
                    err = f"API error ({msg})"
                    print(f"[API ERROR] {url} -> {err}")
                    return data, err
                return data if isinstance(data, dict) else {}, None
    except asyncio.TimeoutError:
        err = f"Timeout connecting to {url}"
        print(f"[NETWORK ERROR] {err}")
        return {}, err
    except aiohttp.ClientConnectorError as conn_err:
        err = f"Connection failed to {url}: {conn_err}"
        print(f"[NETWORK ERROR] {err}")
        return {}, err
    except Exception as exc:
        err = f"Network/client error on {url}: {type(exc).__name__}: {exc}"
        print(f"[NETWORK ERROR] {err}")
        return {}, err


async def deezer_get(path: str, params: dict | None = None) -> tuple[dict, str | None]:
    return await http_get_json(f"{DEEZER_BASE}{path}", params=params)


async def itunes_search(term: str, entity: str = "song", limit: int = 10) -> tuple[list[dict], str | None]:
    data, err = await http_get_json(
        f"{ITUNES_BASE}/search",
        params={"term": term, "media": "music", "entity": entity, "limit": limit},
    )
    if err:
        return [], err
    return data.get("results", []), None


async def musicbrainz_search_artist(artist: str) -> tuple[list[dict], str | None]:
    data, err = await http_get_json(
        f"{MUSICBRAINZ_BASE}/artist/",
        params={"query": f'artist:"{artist}"', "fmt": "json", "limit": 5},
    )
    if err:
        return [], err
    return data.get("artists", []), None


async def get_genre_by_album_id(album_id: int | None) -> str:
    if not album_id:
        return "Unknown"
    if album_id in ALBUM_GENRE_CACHE:
        return ALBUM_GENRE_CACHE[album_id]
    data, _ = await deezer_get(f"/album/{album_id}")
    genres = data.get("genres", {}).get("data", [])
    genre_name = genres[0]["name"] if genres else "Unknown"
    ALBUM_GENRE_CACHE[album_id] = genre_name
    return genre_name


async def detect_genre(artist: str, title: str) -> str:
    cleaned_artist = clean_artist_name(artist)
    data, err = await deezer_get("/search", {"q": f'artist:"{cleaned_artist}" track:"{title}"', "limit": 1})
    if not err:
        items = data.get("data", [])
        if items:
            g = await get_genre_by_album_id(items[0].get("album", {}).get("id"))
            if g != "Unknown":
                return g

    # Fallback to iTunes genre if Deezer has no genre tag
    results, it_err = await itunes_search(f"{cleaned_artist} {title}", entity="song", limit=1)
    if not it_err and results:
        g = (results[0].get("primaryGenreName") or "").strip()
        if g:
            return g
    return "Unknown"


# --- 1. AUTO-INDEX NEW CHANNEL POSTS ---
async def handle_new_channel_post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    post = update.channel_post
    if not post or not post.audio:
        return

    audio = post.audio
    chat = post.chat
    title = (audio.title or audio.file_name or f"Track #{post.message_id}").strip()
    performer = (audio.performer or "Unknown Artist").strip()
    genre = await detect_genre(performer, title)

    conn = get_db()
    conn.execute(
        """
        INSERT OR IGNORE INTO tracks
        (channel_id, channel_title, channel_username, message_id, title, performer, duration, genre, is_hof, date)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
        """,
        (
            chat.id,
            chat.title or "Channel",
            chat.username,
            post.message_id,
            title,
            performer,
            audio.duration or 0,
            genre,
            post.date.isoformat() if post.date else "",
        ),
    )
    conn.commit()
    conn.close()


# --- 2. FORWARD AUDIO TO BOT -> ADD TO HALL OF FAME ---
async def handle_forwarded_hof(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_USER_ID:
        return
    msg = update.message
    if not msg or not msg.audio:
        return

    title = (msg.audio.title or msg.audio.file_name or "").strip()
    performer = (msg.audio.performer or "Unknown Artist").strip()

    conn = get_db()
    cur = conn.execute(
        """
        UPDATE tracks SET is_hof = 1
        WHERE LOWER(title) = LOWER(?) AND LOWER(performer) = LOWER(?)
        """,
        (title, performer),
    )
    if cur.rowcount == 0:
        genre = await detect_genre(performer, title)
        conn.execute(
            """
            INSERT OR IGNORE INTO tracks
            (channel_id, channel_title, channel_username, message_id, title, performer, duration, genre, is_hof, date)
            VALUES (?, 'Hall of Fame', NULL, ?, ?, ?, ?, ?, 1, ?)
            """,
            (
                msg.chat.id,
                msg.message_id,
                title or f"Track #{msg.message_id}",
                performer,
                msg.audio.duration or 0,
                genre,
                msg.date.isoformat() if msg.date else "",
            ),
        )
    conn.commit()
    conn.close()
    await msg.reply_text(
        f"⭐ Added to Hall of Fame: <b>{escape_html(performer)} - {escape_html(title)}</b>",
        parse_mode="HTML",
    )


# --- 3. LIST & HOF BROWSING ---
def build_track_page(page: int = 0, hof_only: bool = False):
    conn = get_db()
    where = "WHERE is_hof = 1" if hof_only else ""
    total = conn.execute(f"SELECT COUNT(*) FROM tracks {where}").fetchone()[0]
    rows = conn.execute(
        f"SELECT * FROM tracks {where} ORDER BY id DESC LIMIT ? OFFSET ?",
        (PAGE_SIZE, page * PAGE_SIZE),
    ).fetchall()
    conn.close()

    if total == 0:
        return (
            "Hall of Fame is empty. Forward your favorite songs to me!"
            if hof_only
            else "No tracks indexed yet. Upload a song to your channels or forward favorites!"
        ), None

    total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    header = "<b>⭐ Hall of Fame</b>" if hof_only else "<b>All Channels Music List</b>"
    lines = [f"{header} ({total} tracks) — Page {page + 1}/{total_pages}\n"]

    for r in rows:
        link = make_post_link(r["channel_id"], r["channel_username"], r["message_id"])
        star = "⭐ " if r["is_hof"] else ""
        lines.append(
            f'<code>#{r["id"]}</code> {star}<a href="{link}">{escape_html(r["performer"])} - {escape_html(r["title"])}</a> '
            f'<i>[{escape_html(r["genre"])}]</i>'
        )

    mode = "hof" if hof_only else "all"
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀ Prev", callback_data=f"list:{mode}:{page - 1}"))
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton("Next ▶", callback_data=f"list:{mode}:{page + 1}"))
    return "\n".join(lines), (InlineKeyboardMarkup([nav]) if nav else None)


async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text, markup = build_track_page(0, hof_only=False)
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=markup, disable_web_page_preview=True)


async def cmd_hof(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text, markup = build_track_page(0, hof_only=True)
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=markup, disable_web_page_preview=True)


# --- 4. MULTI-API RECOMMENDATIONS (DEEZER -> ITUNES -> MUSICBRAINZ) ---
async def resolve_artist_and_tracks(seed_artist: str) -> tuple[list[dict], list[str]]:
    """Tries Deezer related/top tracks first, then falls back to iTunes & MusicBrainz."""
    diagnostics = []
    cleaned = clean_artist_name(seed_artist)
    queries = [cleaned] if cleaned == seed_artist else [cleaned, seed_artist]

    # 1. Try Deezer
    for q in queries:
        art_data, err = await deezer_get("/search/artist", {"q": q, "limit": 3})
        if err:
            diagnostics.append(f"Deezer artist search: {err}")
            continue
        artists_found = art_data.get("data", [])
        if not artists_found:
            # Fallback to general Deezer /search
            s_data, s_err = await deezer_get("/search", {"q": q, "limit": 5})
            if s_err:
                diagnostics.append(f"Deezer /search: {s_err}")
            else:
                for item in s_data.get("data", []):
                    ar = item.get("artist", {})
                    if ar.get("id"):
                        artists_found = [ar]
                        break

        if artists_found:
            seed_id = artists_found[0]["id"]
            seed_canonical = artists_found[0].get("name", q)
            rel_data, rel_err = await deezer_get(f"/artist/{seed_id}/related", {"limit": 15})
            related = rel_data.get("data", []) if not rel_err else []
            if rel_err:
                diagnostics.append(f"Deezer related: {rel_err}")

            random.shuffle(related)
            candidates = []
            for rel in related[:5]:
                top_data, top_err = await deezer_get(f"/artist/{rel['id']}/top", {"limit": 20})
                if top_err:
                    diagnostics.append(f"Deezer top tracks: {top_err}")
                    continue
                for t in top_data.get("data", []):
                    candidates.append({
                        "artist": (t.get("artist", {}).get("name") or rel.get("name") or "").strip(),
                        "title": (t.get("title") or "").strip(),
                        "genre": (t.get("album", {}).get("title") and await get_genre_by_album_id(t.get("album", {}).get("id"))) or "Unknown",
                        "preview_url": t.get("preview", ""),
                        "link": t.get("link", ""),
                        "source": "Deezer",
                        "reason": f"Related to HOF artist {seed_canonical}",
                    })
            if candidates:
                return candidates, diagnostics

    # 2. Fallback to iTunes Search API (searches similar/same-artist/related tracks)
    for q in queries:
        songs, it_err = await itunes_search(q, entity="song", limit=20)
        if it_err:
            diagnostics.append(f"iTunes: {it_err}")
            continue
        if songs:
            candidates = []
            for s in songs:
                candidates.append({
                    "artist": (s.get("artistName") or q).strip(),
                    "title": (s.get("trackName") or "").strip(),
                    "genre": (s.get("primaryGenreName") or "Unknown").strip(),
                    "preview_url": s.get("previewUrl", ""),
                    "link": s.get("trackViewUrl", ""),
                    "source": "iTunes",
                    "reason": f"Discovery match for HOF artist {seed_artist}",
                })
            return candidates, diagnostics

    # 3. Fallback to MusicBrainz artist lookup + iTunes track lookup for matched artists
    for q in queries:
        mb_artists, mb_err = await musicbrainz_search_artist(q)
        if mb_err:
            diagnostics.append(f"MusicBrainz: {mb_err}")
            continue
        for mb_a in mb_artists[:3]:
            mb_name = (mb_a.get("name") or "").strip()
            if mb_name and mb_name.lower() != q.lower():
                songs, _ = await itunes_search(mb_name, entity="song", limit=10)
                if songs:
                    return [
                        {
                            "artist": (s.get("artistName") or mb_name).strip(),
                            "title": (s.get("trackName") or "").strip(),
                            "genre": (s.get("primaryGenreName") or "Unknown").strip(),
                            "preview_url": s.get("previewUrl", ""),
                            "link": s.get("trackViewUrl", ""),
                            "source": "MusicBrainz + iTunes",
                            "reason": f"Artist match via MusicBrainz for {seed_artist}",
                        }
                        for s in songs
                    ], diagnostics

    return [], diagnostics


async def get_unheard_recommendation():
    conn = get_db()
    hof_rows = conn.execute(
        "SELECT DISTINCT performer FROM tracks WHERE is_hof = 1 AND performer != 'Unknown Artist'"
    ).fetchall()
    if not hof_rows:
        hof_rows = conn.execute(
            "SELECT DISTINCT performer FROM tracks WHERE performer != 'Unknown Artist'"
        ).fetchall()
    if not hof_rows:
        conn.close()
        return None, "Your database has no artist names yet. Forward some Hall of Fame tracks to me first!"

    sample_artists = [r["performer"] for r in hof_rows]
    random.shuffle(sample_artists)
    all_diag = []

    for seed_artist in sample_artists[:4]:
        candidates, diag = await resolve_artist_and_tracks(seed_artist)
        all_diag.extend(diag)
        random.shuffle(candidates)

        for item in candidates:
            artist = item["artist"]
            title = item["title"]
            if not artist or not title:
                continue

            in_db = conn.execute(
                "SELECT 1 FROM tracks WHERE LOWER(performer) = LOWER(?) AND LOWER(title) = LOWER(?)",
                (artist, title),
            ).fetchone()
            seen = conn.execute(
                "SELECT 1 FROM seen_recommendations WHERE LOWER(artist) = LOWER(?) AND LOWER(title) = LOWER(?)",
                (artist, title),
            ).fetchone()

            if not in_db and not seen:
                conn.execute(
                    "INSERT OR IGNORE INTO seen_recommendations (artist, title) VALUES (?, ?)",
                    (artist, title),
                )
                conn.commit()
                conn.close()
                return item, None

    conn.close()
    diag_text = "\n".join(f"• {d}" for d in dict.fromkeys(all_diag)) if all_diag else "• No tracks returned for sampled HOF artists."
    return None, f"Could not find a fresh track right now.\n<b>Diagnostics:</b>\n{escape_html(diag_text)}"


async def send_recommendation_message(chat_id: int, context: ContextTypes.DEFAULT_TYPE):
    rec, err = await get_unheard_recommendation()
    if err:
        await context.bot.send_message(
            chat_id=chat_id,
            text=err,
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⏭ Try Another", callback_data="rec:next")]]),
        )
        return

    query_str = f"{rec['artist']} - {rec['title']}"
    caption = (
        f"<b>Recommended For You (Unheard)</b>\n"
        f"🎵 <b>{escape_html(rec['artist'])} - {escape_html(rec['title'])}</b>\n"
        f"🏷 Genre: <i>{escape_html(rec['genre'])}</i>\n"
        f"💡 {escape_html(rec['reason'])} <i>({escape_html(rec['source'])})</i>"
    )

    inline_q = f"@{INLINE_MUSIC_BOT} {query_str}".strip() if INLINE_MUSIC_BOT else query_str
    buttons = [
        [InlineKeyboardButton("🎧 Search Full Song Inline", switch_inline_query_current_chat=inline_q)],
        [InlineKeyboardButton("⏭ Next Recommendation", callback_data="rec:next")],
    ]
    if rec.get("link"):
        buttons[0].append(InlineKeyboardButton(f"🔗 {rec['source']}", url=rec["link"]))
    markup = InlineKeyboardMarkup(buttons)

    if rec.get("preview_url"):
        try:
            await context.bot.send_audio(
                chat_id=chat_id,
                audio=rec["preview_url"],
                title=f"{rec['title']} (Preview)",
                performer=rec["artist"],
                caption=caption,
                parse_mode="HTML",
                reply_markup=markup,
            )
            return
        except Exception as audio_err:
            print(f"[AUDIO PREVIEW WARN] Could not send preview audio: {audio_err}")

    await context.bot.send_message(
        chat_id=chat_id,
        text=caption,
        parse_mode="HTML",
        reply_markup=markup,
        disable_web_page_preview=True,
    )


async def cmd_recommend(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send_recommendation_message(update.effective_chat.id, context)


# --- 5. SEARCH NEW MUSIC (DEEZER + ITUNES FALLBACK + LOCAL CHECK) ---
async def cmd_find(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = " ".join(context.args).strip()
    if not query:
        await update.message.reply_text("Usage: <code>/find artist or song name</code>", parse_mode="HTML")
        return

    results = []
    source_used = "Deezer"
    data, err = await deezer_get("/search", {"q": query, "limit": 5})
    if not err and data.get("data"):
        for m in data["data"]:
            results.append({
                "artist": m.get("artist", {}).get("name", "Unknown"),
                "title": m.get("title", "Unknown"),
            })
    else:
        source_used = "iTunes"
        it_items, it_err = await itunes_search(query, entity="song", limit=5)
        if it_err:
            await update.message.reply_text(
                f"Search failed across APIs.\n• Deezer: <code>{escape_html(err or 'empty')}</code>\n• iTunes: <code>{escape_html(it_err)}</code>",
                parse_mode="HTML",
            )
            return
        for s in it_items:
            results.append({
                "artist": s.get("artistName", "Unknown"),
                "title": s.get("trackName", "Unknown"),
            })

    if not results:
        await update.message.reply_text("No matches found.")
        return

    conn = get_db()
    lines = [f"<b>New Music Search ({escape_html(source_used)}): \"{escape_html(query)}\"</b>\n"]
    buttons = []

    for idx, m in enumerate(results, start=1):
        artist = m["artist"]
        title = m["title"]
        exists = conn.execute(
            "SELECT channel_title FROM tracks WHERE LOWER(performer) = LOWER(?) AND LOWER(title) = LOWER(?)",
            (artist, title),
        ).fetchone()
        status = f"✅ In <i>{escape_html(exists['channel_title'])}</i>" if exists else "🆕 Not in your channels"
        lines.append(f"{idx}. <b>{escape_html(artist)} - {escape_html(title)}</b> — {status}")
        if not exists and len(buttons) < 3:
            q = f"@{INLINE_MUSIC_BOT} {artist} - {title}".strip() if INLINE_MUSIC_BOT else f"{artist} - {title}"
            buttons.append([InlineKeyboardButton(f"🎧 Get: {artist} - {title}"[:40], switch_inline_query_current_chat=q)])

    conn.close()
    await update.message.reply_text(
        "\n".join(lines),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(buttons) if buttons else None,
    )


# --- 6. CUSTOM COLLECTIONS & ORDERED PLAYLIST PLAYBACK ---
async def cmd_collections(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Usage:
      /collections               -> List all collections
      /collections create Driving -> Create a collection (e.g., Workouts, Sad feeling, Vibe, Driving, 02:00 AM, 04:20)
    """
    args = context.args or []
    if args and args[0].lower() == "create":
        if update.effective_user.id != ADMIN_USER_ID:
            return
        col_name = " ".join(args[1:]).strip()
        if not col_name:
            await update.message.reply_text("Usage: <code>/collections create Driving</code>", parse_mode="HTML")
            return
        conn = get_db()
        try:
            conn.execute("INSERT INTO collections (name) VALUES (?)", (col_name,))
            conn.commit()
            await update.message.reply_text(f"✅ Created collection <b>{escape_html(col_name)}</b>.", parse_mode="HTML")
        except sqlite3.IntegrityError:
            await update.message.reply_text(f"Collection <b>{escape_html(col_name)}</b> already exists.", parse_mode="HTML")
        finally:
            conn.close()
        return

    conn = get_db()
    cols = conn.execute("""
        SELECT c.id, c.name, COUNT(ci.id) as cnt
        FROM collections c
        LEFT JOIN collection_items ci ON c.id = ci.collection_id
        GROUP BY c.id
        ORDER BY c.name ASC
    """).fetchall()
    conn.close()

    if not cols:
        await update.message.reply_text(
            "No collections yet.\nCreate one with: <code>/collections create Driving</code>\n"
            "Examples: <code>Workouts</code>, <code>Sad feeling</code>, <code>Vibe</code>, <code>02:00 AM</code>, <code>04:20</code>",
            parse_mode="HTML",
        )
        return

    lines = ["<b>🎧 Your Collections</b>\n"]
    buttons = []
    for c in cols:
        lines.append(f"• <b>{escape_html(c['name'])}</b> ({c['cnt']} tracks) — play via <code>/play {escape_html(c['name'])}</code>")
        buttons.append([InlineKeyboardButton(f"▶ Play: {c['name']} ({c['cnt']})", callback_data=f"colplay:{c['id']}:0")])

    await update.message.reply_text(
        "\n".join(lines),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


async def cmd_addtocol(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Usage:
      /addtocol Driving | 12, 15, 20
      /addtocol 02:00 AM | Night Drive Song
    """
    if update.effective_user.id != ADMIN_USER_ID:
        return
    raw = " ".join(context.args).strip()
    if "|" not in raw:
        await update.message.reply_text(
            "Usage: <code>/addtocol Collection Name | track_id1, track_id2</code>\n"
            "Or search by name: <code>/addtocol Driving | Song Title</code>",
            parse_mode="HTML",
        )
        return

    col_name, items_part = [p.strip() for p in raw.split("|", 1)]
    if not col_name or not items_part:
        await update.message.reply_text("Provide both a collection name and track IDs or song names.")
        return

    conn = get_db()
    conn.execute("INSERT OR IGNORE INTO collections (name) VALUES (?)", (col_name,))
    col_row = conn.execute("SELECT id FROM collections WHERE LOWER(name) = LOWER(?)", (col_name,)).fetchone()
    col_id = col_row["id"]

    max_pos = conn.execute(
        "SELECT COALESCE(MAX(position), 0) FROM collection_items WHERE collection_id = ?", (col_id,)
    ).fetchone()[0]

    tokens = [t.strip() for t in items_part.split(",") if t.strip()]
    added = []
    missing = []

    for tok in tokens:
        track = None
        if tok.isdigit():
            track = conn.execute("SELECT id, performer, title FROM tracks WHERE id = ?", (int(tok),)).fetchone()
        if not track:
            like = f"%{tok}%"
            track = conn.execute(
                "SELECT id, performer, title FROM tracks WHERE title LIKE ? OR performer LIKE ? LIMIT 1",
                (like, like),
            ).fetchone()

        if not track:
            missing.append(tok)
            continue

        max_pos += 1
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO collection_items (collection_id, track_id, position)
            VALUES (?, ?, ?)
            """,
            (col_id, track["id"], max_pos),
        )
        if cur.rowcount > 0:
            added.append(f"{max_pos}. {track['performer']} - {track['title']}")

    conn.commit()
    conn.close()

    msg_lines = [f"<b>Collection: {escape_html(col_name)}</b>"]
    if added:
        msg_lines.append("✅ Added in order:\n" + "\n".join(escape_html(x) for x in added))
    if missing:
        msg_lines.append("⚠️ Not found in catalog: " + escape_html(", ".join(missing)))
    await update.message.reply_text("\n\n".join(msg_lines), parse_mode="HTML")


async def send_collection_track(chat_id: int, context: ContextTypes.DEFAULT_TYPE, col_id: int, index: int = 0, edit_msg=None):
    conn = get_db()
    col = conn.execute("SELECT id, name FROM collections WHERE id = ?", (col_id,)).fetchone()
    if not col:
        conn.close()
        await context.bot.send_message(chat_id=chat_id, text="Collection not found.")
        return

    items = conn.execute(
        """
        SELECT ci.position, t.id as track_id, t.channel_id, t.channel_username, t.message_id, t.performer, t.title
        FROM collection_items ci
        JOIN tracks t ON ci.track_id = t.id
        WHERE ci.collection_id = ?
        ORDER BY ci.position ASC, ci.id ASC
        """,
        (col_id,),
    ).fetchall()
    conn.close()

    if not items:
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"Collection <b>{escape_html(col['name'])}</b> is empty. Add songs with <code>/addtocol {escape_html(col['name'])} | &lt;track_id&gt;</code>",
            parse_mode="HTML",
        )
        return

    index = max(0, min(index, len(items) - 1))
    curr = items[index]
    link = make_post_link(curr["channel_id"], curr["channel_username"], curr["message_id"])

    # Build ordered playlist overview + current song
    playlist_lines = [f"<b>🎧 {escape_html(col['name'])}</b> — Track {index + 1}/{len(items)}\n"]
    for i, it in enumerate(items):
        marker = "▶ " if i == index else f"{i + 1}. "
        item_link = make_post_link(it["channel_id"], it["channel_username"], it["message_id"])
        line = f'{marker}<a href="{item_link}">{escape_html(it["performer"])} - {escape_html(it["title"])}</a>'
        if i == index:
            line = f"<b>{line}</b>"
        playlist_lines.append(line)

    nav_row = []
    if index > 0:
        nav_row.append(InlineKeyboardButton("⏮ Prev", callback_data=f"colplay:{col_id}:{index - 1}"))
    if index < len(items) - 1:
        nav_row.append(InlineKeyboardButton("Next Track ▶", callback_data=f"colplay:{col_id}:{index + 1}"))

    rows = []
    if nav_row:
        rows.append(nav_row)
    rows.append([InlineKeyboardButton("🎵 Open Current Song in Channel", url=link)])
    markup = InlineKeyboardMarkup(rows)

    text_out = "\n".join(playlist_lines)[:4000]
    if edit_msg:
        try:
            await edit_msg.edit_text(text_out, parse_mode="HTML", reply_markup=markup, disable_web_page_preview=True)
        except Exception:
            await context.bot.send_message(
                chat_id=chat_id, text=text_out, parse_mode="HTML", reply_markup=markup, disable_web_page_preview=True
            )
    else:
        await context.bot.send_message(
            chat_id=chat_id, text=text_out, parse_mode="HTML", reply_markup=markup, disable_web_page_preview=True
        )

    # Also forward/copy the actual audio message from your channel so it plays right in chat
    try:
        await context.bot.copy_message(
            chat_id=chat_id,
            from_chat_id=curr["channel_id"],
            message_id=curr["message_id"],
        )
    except Exception as copy_err:
        print(f"[COLLECTION AUDIO WARN] Could not copy audio message: {copy_err}")


async def cmd_play(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Usage: /play Driving  (or /play 02:00 AM)"""
    col_name = " ".join(context.args).strip()
    if not col_name:
        await cmd_collections(update, context)
        return

    conn = get_db()
    col = conn.execute("SELECT id FROM collections WHERE LOWER(name) = LOWER(?)", (col_name,)).fetchone()
    conn.close()

    if not col:
        await update.message.reply_text(f"No collection named <b>{escape_html(col_name)}</b>.", parse_mode="HTML")
        return

    await send_collection_track(update.effective_chat.id, context, col["id"], index=0)


# --- 7. DUPLICATE FINDER & DELETE ---
async def cmd_duplicates(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_USER_ID:
        return

    conn = get_db()
    dups = conn.execute("""
        SELECT LOWER(performer) as lp, LOWER(title) as lt, COUNT(*) as cnt
        FROM tracks
        GROUP BY lp, lt
        HAVING cnt > 1
        ORDER BY cnt DESC
        LIMIT 10
    """).fetchall()

    if not dups:
        conn.close()
        await update.message.reply_text("No duplicate songs found across your channels!")
        return

    lines = ["<b>Duplicate Tracks Found (up to 10 groups):</b>\n"]
    buttons = []

    for d in dups:
        items = conn.execute(
            """
            SELECT id, channel_id, channel_title, channel_username, message_id, performer, title, is_hof
            FROM tracks
            WHERE LOWER(performer) = ? AND LOWER(title) = ?
            ORDER BY is_hof DESC, id ASC
            """,
            (d["lp"], d["lt"]),
        ).fetchall()

        lines.append(f"• <b>{escape_html(items[0]['performer'])} - {escape_html(items[0]['title'])}</b> ({len(items)} copies)")
        for extra in items[1:]:
            link = make_post_link(extra["channel_id"], extra["channel_username"], extra["message_id"])
            lines.append(f'   └ Copy <code>#{extra["id"]}</code> in <a href="{link}">{escape_html(extra["channel_title"])}</a>')
            buttons.append([
                InlineKeyboardButton(
                    f"🗑 Delete #{extra['id']} ({extra['channel_title'][:18]})",
                    callback_data=f"del:{extra['id']}",
                )
            ])

    conn.close()
    await update.message.reply_text(
        "\n".join(lines),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(buttons),
        disable_web_page_preview=True,
    )


async def cmd_delete(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_USER_ID:
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("Usage: <code>/delete &lt;track_id&gt;</code>", parse_mode="HTML")
        return

    track_id = int(context.args[0])
    conn = get_db()
    row = conn.execute("SELECT * FROM tracks WHERE id = ?", (track_id,)).fetchone()
    if not row:
        conn.close()
        await update.message.reply_text("Track ID not found.")
        return

    conn.execute("DELETE FROM tracks WHERE id = ?", (track_id,))
    conn.commit()
    conn.close()

    channel_deleted = False
    try:
        await context.bot.delete_message(chat_id=row["channel_id"], message_id=row["message_id"])
        channel_deleted = True
    except Exception:
        pass

    note = "and removed from the channel." if channel_deleted else "(removed from database)."
    await update.message.reply_text(
        f"Deleted <b>{escape_html(row['performer'])} - {escape_html(row['title'])}</b> {note}",
        parse_mode="HTML",
    )


# --- 8. CATALOG & GENRE STATS ---
async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    conn = get_db()
    total = conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]
    hof_total = conn.execute("SELECT COUNT(*) FROM tracks WHERE is_hof = 1").fetchone()[0]
    col_total = conn.execute("SELECT COUNT(*) FROM collections").fetchone()[0]
    by_channel = conn.execute(
        "SELECT channel_title, COUNT(*) as cnt FROM tracks GROUP BY channel_id ORDER BY cnt DESC"
    ).fetchall()
    top_artists = conn.execute(
        "SELECT performer, COUNT(*) as cnt FROM tracks GROUP BY LOWER(performer) ORDER BY cnt DESC LIMIT 7"
    ).fetchall()
    top_genres = conn.execute(
        "SELECT genre, COUNT(*) as cnt FROM tracks WHERE genre != 'Unknown' GROUP BY LOWER(genre) ORDER BY cnt DESC LIMIT 8"
    ).fetchall()
    conn.close()

    ch_text = "\n".join(f"• {escape_html(c['channel_title'])}: <b>{c['cnt']}</b>" for c in by_channel) or "None"
    art_text = "\n".join(f"{i}. {escape_html(a['performer'])} (<b>{a['cnt']}</b>)" for i, a in enumerate(top_artists, 1)) or "None"
    gen_text = "\n".join(f"{i}. {escape_html(g['genre'])} (<b>{g['cnt']}</b>)" for i, g in enumerate(top_genres, 1)) or "No genre tags yet"

    text = (
        f"<b>📊 Music Library Statistics</b>\n\n"
        f"Total Tracks: <b>{total}</b>\n"
        f"Hall of Fame: <b>{hof_total}</b>\n"
        f"Collections: <b>{col_total}</b>\n\n"
        f"<b>By Channel:</b>\n{ch_text}\n\n"
        f"<b>Top Singers:</b>\n{art_text}\n\n"
        f"<b>Top Genres:</b>\n{gen_text}"
    )
    await update.message.reply_text(text, parse_mode="HTML")


# --- 9. EXPORT CSV ---
async def cmd_export(update: Update, context: ContextTypes.DEFAULT_TYPE):
    conn = get_db()
    rows = conn.execute("SELECT * FROM tracks ORDER BY id ASC").fetchall()
    conn.close()
    if not rows:
        await update.message.reply_text("Database is empty.")
        return

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["ID", "Channel", "Artist", "Title", "Genre", "HOF", "Link"])
    for r in rows:
        link = make_post_link(r["channel_id"], r["channel_username"], r["message_id"])
        writer.writerow([r["id"], r["channel_title"], r["performer"], r["title"], r["genre"], r["is_hof"], link])

    data = io.BytesIO(output.getvalue().encode("utf-8-sig"))
    data.name = "music_catalog.csv"
    await update.message.reply_document(document=data, caption=f"Exported {len(rows)} tracks.")


# --- 10. PLAIN TEXT COLLECTION PLAYBACK + CALLBACK ROUTER ---
async def handle_plain_text_collection(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Lets you type a collection name directly (e.g., 'Driving' or '02:00 AM') to play it in order."""
    text = (update.message.text or "").strip()
    if not text:
        return

    conn = get_db()
    col = conn.execute("SELECT id FROM collections WHERE LOWER(name) = LOWER(?)", (text,)).fetchone()
    conn.close()

    if col:
        await send_collection_track(update.effective_chat.id, context, col["id"], index=0)


async def handle_callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data

    if data.startswith("list:"):
        _, mode, page_str = data.split(":")
        text, markup = build_track_page(int(page_str), hof_only=(mode == "hof"))
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup, disable_web_page_preview=True)

    elif data == "rec:next":
        await send_recommendation_message(query.message.chat.id, context)

    elif data.startswith("colplay:"):
        _, col_id_str, idx_str = data.split(":")
        await send_collection_track(
            query.message.chat.id, context, int(col_id_str), index=int(idx_str), edit_msg=query.message
        )

    elif data.startswith("del:"):
        if query.from_user.id != ADMIN_USER_ID:
            return
        track_id = int(data.split(":")[1])
        conn = get_db()
        row = conn.execute("SELECT * FROM tracks WHERE id = ?", (track_id,)).fetchone()
        if row:
            conn.execute("DELETE FROM tracks WHERE id = ?", (track_id,))
            conn.commit()
            try:
                await context.bot.delete_message(chat_id=row["channel_id"], message_id=row["message_id"])
            except Exception:
                pass
        conn.close()
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text(f"🗑 Deleted track <code>#{track_id}</code>.", parse_mode="HTML")


async def post_init(app: Application):
    await app.bot.set_my_commands([
        BotCommand("recommend", "Recommend unheard music from HOF"),
        BotCommand("find", "Search new music & check if owned"),
        BotCommand("collections", "List or create collections"),
        BotCommand("addtocol", "Add tracks in order to a collection"),
        BotCommand("play", "Play a collection in order"),
        BotCommand("hof", "Browse Hall of Fame tracks"),
        BotCommand("list", "Browse all indexed tracks"),
        BotCommand("stats", "Library, singer & genre stats"),
        BotCommand("duplicates", "Find and delete duplicates"),
        BotCommand("delete", "Delete a song by ID"),
        BotCommand("export", "Download full catalog CSV"),
    ])


def main():
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()

    app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POST & filters.AUDIO, handle_new_channel_post))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.AUDIO, handle_forwarded_hof))
    app.add_handler(CommandHandler(["start", "help", "stats"], cmd_stats))
    app.add_handler(CommandHandler("list", cmd_list))
    app.add_handler(CommandHandler("hof", cmd_hof))
    app.add_handler(CommandHandler("recommend", cmd_recommend))
    app.add_handler(CommandHandler("find", cmd_find))
    app.add_handler(CommandHandler("collections", cmd_collections))
    app.add_handler(CommandHandler("addtocol", cmd_addtocol))
    app.add_handler(CommandHandler("play", cmd_play))
    app.add_handler(CommandHandler("duplicates", cmd_duplicates))
    app.add_handler(CommandHandler("delete", cmd_delete))
    app.add_handler(CommandHandler("export", cmd_export))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND, handle_plain_text_collection))
    app.add_handler(CallbackQueryHandler(handle_callbacks))

    print("Music Catalog & Discovery Bot running...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()