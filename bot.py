import asyncio
import csv
import io
import os
import random
import re
import sqlite3
import tempfile
import zipfile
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
BOT_TOKEN = os.environ.get("BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")
ADMIN_USER_ID = int(os.environ.get("ADMIN_USER_ID", "395992605"))
DB_PATH = os.environ.get("DB_PATH", "music_catalog.db")
PAGE_SIZE = 10

DEEZER_BASE = "https://api.deezer.com"
ITUNES_BASE = "https://itunes.apple.com"
MUSICBRAINZ_BASE = "https://musicbrainz.org/ws/2"
HTTP_HEADERS = {"User-Agent": "PersonalMusicCatalogBot/2.0 (railway-bot)"}

# Optional: username of an authorized inline music bot you use (without @), e.g., "music"
INLINE_MUSIC_BOT = os.environ.get("INLINE_MUSIC_BOT", "")
# Optional: free AudD API token (audd.io) for recognizing voice notes / Instagram video clips
AUDD_API_TOKEN = os.environ.get("AUDD_API_TOKEN", "")

ALBUM_GENRE_CACHE = {}
FIND_CACHE: dict[int, list[dict]] = {}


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
        CREATE TABLE IF NOT EXISTS disliked_tracks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            artist TEXT NOT NULL,
            title TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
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


def make_post_link(channel_id: int, channel_username: str | None, message_id: int) -> str | None:
    """Returns a valid Telegram post URL only when channel_id is an actual channel/supergroup (-100...)."""
    if channel_username:
        return f"https://t.me/{channel_username}/{message_id}"
    cid_str = str(channel_id)
    if cid_str.startswith("-100"):
        return f"https://t.me/c/{cid_str.removeprefix('-100')}/{message_id}"
    return None


def clean_artist_name(artist: str) -> str:
    s = (artist or "").strip()
    s = re.split(r"\s+(?:feat\.?|ft\.?|featuring|with|x|&)\s+", s, maxsplit=1, flags=re.IGNORECASE)[0]
    s = re.sub(r"[\(\[\{].*?[\)\]\}]", "", s).strip()
    return s or (artist or "").strip()


def normalize_track_key(artist: str, title: str) -> tuple[str, str]:
    a = clean_artist_name(artist).lower().strip()
    t = re.sub(r"[\(\[\{].*?[\)\]\}]", "", (title or "")).lower().strip()
    return a, t


def is_track_owned_or_blocked(conn: sqlite3.Connection, artist: str, title: str) -> bool:
    ca, ct = normalize_track_key(artist, title)
    # 1. Exact or normalized match in your indexed library
    in_db = conn.execute(
        """
        SELECT 1 FROM tracks
        WHERE (LOWER(performer) = LOWER(?) AND LOWER(title) = LOWER(?))
           OR (LOWER(performer) LIKE ? AND LOWER(title) = ?)
        """,
        (artist, title, f"{ca}%", ct),
    ).fetchone()
    if in_db:
        return True

    # 2. Permanent user blacklist ("Never show this music")
    disliked = conn.execute(
        "SELECT 1 FROM disliked_tracks WHERE LOWER(artist) = ? AND LOWER(title) = ?",
        (ca, ct),
    ).fetchone()
    if disliked:
        return True

    # 3. Already recommended in this session/history
    seen = conn.execute(
        "SELECT 1 FROM seen_recommendations WHERE LOWER(artist) = ? AND LOWER(title) = ?",
        (ca, ct),
    ).fetchone()
    return bool(seen)


# --- NETWORK DIAGNOSTICS + MULTI-API CLIENTS ---
async def http_get_json(url: str, params: dict | None = None, headers: dict | None = None) -> tuple[dict, str | None]:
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
                    print(f"[API ERROR] {err}")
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
        err = f"Network error on {url}: {type(exc).__name__}: {exc}"
        print(f"[NETWORK ERROR] {err}")
        return {}, err


async def deezer_get(path: str, params: dict | None = None) -> tuple[dict, str | None]:
    return await http_get_json(f"{DEEZER_BASE}{path}", params=params)


async def itunes_search(term: str, entity: str = "song", limit: int = 15) -> tuple[list[dict], str | None]:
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
    if not err and data.get("data"):
        g = await get_genre_by_album_id(data["data"][0].get("album", {}).get("id"))
        if g != "Unknown":
            return g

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


# --- 2. FORWARD AUDIO TO BOT -> ADD TO HALL OF FAME (FIXED CHANNEL LINKING) ---
async def handle_forwarded_hof(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_USER_ID:
        return
    msg = update.message
    if not msg or not msg.audio:
        return

    title = (msg.audio.title or msg.audio.file_name or "").strip()
    performer = (msg.audio.performer or "Unknown Artist").strip()

    # Check if forwarded from an actual channel so we store the real channel_id & message_id
    fwd_chat = getattr(msg, "forward_from_chat", None)
    fwd_msg_id = getattr(msg, "forward_from_message_id", None)
    if not fwd_chat and getattr(msg, "forward_origin", None):
        origin = msg.forward_origin
        fwd_chat = getattr(origin, "chat", None)
        fwd_msg_id = getattr(origin, "message_id", None)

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
        target_chat_id = fwd_chat.id if fwd_chat else msg.chat.id
        target_chat_title = (fwd_chat.title if fwd_chat else "Hall of Fame") or "Hall of Fame"
        target_chat_user = getattr(fwd_chat, "username", None) if fwd_chat else None
        target_msg_id = fwd_msg_id if fwd_msg_id else msg.message_id

        conn.execute(
            """
            INSERT OR IGNORE INTO tracks
            (channel_id, channel_title, channel_username, message_id, title, performer, duration, genre, is_hof, date)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
            """,
            (
                target_chat_id,
                target_chat_title,
                target_chat_user,
                target_msg_id,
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


# --- 3. LIST & HOF BROWSING (WITH DIRECT IN-CHAT PLAY BUTTONS) ---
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
    buttons = []

    for r in rows:
        link = make_post_link(r["channel_id"], r["channel_username"], r["message_id"])
        star = "⭐ " if r["is_hof"] else ""
        label = f"{escape_html(r['performer'])} - {escape_html(r['title'])}"
        if link:
            lines.append(f'<code>#{r["id"]}</code> {star}<a href="{link}">{label}</a> <i>[{escape_html(r["genre"])}]</i>')
        else:
            lines.append(f'<code>#{r["id"]}</code> {star}<b>{label}</b> <i>[{escape_html(r["genre"])}]</i>')
        # Direct play button so you never hit "not a member of chat" errors
        buttons.append([
            InlineKeyboardButton(f"▶ {r['performer']} - {r['title']}"[:42], callback_data=f"playtrack:{r['id']}")
        ])

    mode = "hof" if hof_only else "all"
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀ Prev", callback_data=f"list:{mode}:{page - 1}"))
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton("Next ▶", callback_data=f"list:{mode}:{page + 1}"))
    if nav:
        buttons.append(nav)
    return "\n".join(lines), InlineKeyboardMarkup(buttons)


async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text, markup = build_track_page(0, hof_only=False)
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=markup, disable_web_page_preview=True)


async def cmd_hof(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text, markup = build_track_page(0, hof_only=True)
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=markup, disable_web_page_preview=True)


# --- 4. PRECISE SINGER-FIRST RECOMMENDATIONS + UNHEARD ALBUMS + NEVER SHOW AGAIN ---
async def fetch_unheard_by_singer(singer_name: str) -> tuple[list[dict], list[str], list[str]]:
    """
    Finds unheard tracks and albums BY the exact favorite singer first,
    then falls back to related artists only if needed.
    Returns (track_candidates, unheard_albums, diagnostics).
    """
    diagnostics = []
    unheard_albums = []
    track_candidates = []
    cleaned = clean_artist_name(singer_name)

    conn = get_db()
    owned_titles = {
        r["title"].lower().strip()
        for r in conn.execute(
            "SELECT title FROM tracks WHERE LOWER(performer) LIKE ?",
            (f"%{cleaned.lower()}%",),
        ).fetchall()
    }
    conn.close()

    # 1. Deezer exact artist catalog (Top tracks + Albums)
    art_data, err = await deezer_get("/search/artist", {"q": cleaned, "limit": 3})
    if err:
        diagnostics.append(f"Deezer artist: {err}")
    artists = art_data.get("data", []) if not err else []

    if artists:
        artist_id = artists[0]["id"]
        canonical = artists[0].get("name", cleaned)

        # Fetch artist's albums to recommend unheard albums
        alb_data, alb_err = await deezer_get(f"/artist/{artist_id}/albums", {"limit": 15})
        if not alb_err:
            for alb in alb_data.get("data", []):
                alb_title = (alb.get("title") or "").strip()
                if alb_title and alb_title.lower() not in owned_titles:
                    unheard_albums.append(f"{alb_title} ({alb.get('release_date', '')[:4]})".strip())

        # Fetch artist's own top tracks (up to 40) so we recommend unheard songs BY this singer first
        top_data, top_err = await deezer_get(f"/artist/{artist_id}/top", {"limit": 40})
        if top_err:
            diagnostics.append(f"Deezer top tracks: {top_err}")
        else:
            for t in top_data.get("data", []):
                t_title = (t.get("title") or "").strip()
                t_artist = (t.get("artist", {}).get("name") or canonical).strip()
                alb_title = (t.get("album", {}).get("title") or "").strip()
                track_candidates.append({
                    "artist": t_artist,
                    "title": t_title,
                    "album": alb_title,
                    "genre": await get_genre_by_album_id(t.get("album", {}).get("id")),
                    "preview_url": t.get("preview", ""),
                    "link": t.get("link", ""),
                    "source": "Deezer",
                    "reason": f"Unheard track by your favorite singer {canonical}" + (f" (Album: {alb_title})" if alb_title else ""),
                })

    # 2. iTunes artist catalog fallback/supplement
    if len(track_candidates) < 5:
        songs, it_err = await itunes_search(cleaned, entity="song", limit=25)
        if it_err:
            diagnostics.append(f"iTunes: {it_err}")
        else:
            for s in songs:
                s_artist = (s.get("artistName") or "").strip()
                if cleaned.lower() not in s_artist.lower():
                    continue
                alb_title = (s.get("collectionName") or "").strip()
                if alb_title and alb_title not in unheard_albums:
                    unheard_albums.append(alb_title)
                track_candidates.append({
                    "artist": s_artist,
                    "title": (s.get("trackName") or "").strip(),
                    "album": alb_title,
                    "genre": (s.get("primaryGenreName") or "Unknown").strip(),
                    "preview_url": s.get("previewUrl", ""),
                    "link": s.get("trackViewUrl", ""),
                    "source": "iTunes",
                    "reason": f"Unheard track by your favorite singer {s_artist}" + (f" (Album: {alb_title})" if alb_title else ""),
                })

    return track_candidates, list(dict.fromkeys(unheard_albums))[:6], diagnostics


async def get_unheard_recommendation(forced_singer: str | None = None):
    conn = get_db()
    if forced_singer:
        weighted_singers = [forced_singer]
    else:
        # Weight singers by how many Hall of Fame songs you have by them
        hof_rows = conn.execute(
            """
            SELECT performer, COUNT(*) as weight
            FROM tracks
            WHERE is_hof = 1 AND performer != 'Unknown Artist'
            GROUP BY LOWER(performer)
            ORDER BY weight DESC
            """
        ).fetchall()
        if not hof_rows:
            hof_rows = conn.execute(
                """
                SELECT performer, COUNT(*) as weight
                FROM tracks
                WHERE performer != 'Unknown Artist'
                GROUP BY LOWER(performer)
                ORDER BY weight DESC
                """
            ).fetchall()
        if not hof_rows:
            conn.close()
            return None, "Your database has no artist names yet. Forward some Hall of Fame tracks first!"

        weighted_singers = []
        for r in hof_rows:
            weighted_singers.extend([r["performer"]] * min(r["weight"], 5))
        random.shuffle(weighted_singers)

    tried = []
    all_diag = []

    for singer in weighted_singers:
        if singer.lower() in tried:
            continue
        tried.append(singer.lower())
        if len(tried) > 5 and not forced_singer:
            break

        candidates, unheard_albums, diag = await fetch_unheard_by_singer(singer)
        all_diag.extend(diag)
        random.shuffle(candidates)

        for item in candidates:
            if not item["artist"] or not item["title"]:
                continue
            if not is_track_owned_or_blocked(conn, item["artist"], item["title"]):
                ca, ct = normalize_track_key(item["artist"], item["title"])
                conn.execute(
                    "INSERT OR IGNORE INTO seen_recommendations (artist, title) VALUES (?, ?)",
                    (ca, ct),
                )
                conn.commit()
                conn.close()
                item["unheard_albums"] = unheard_albums
                return item, None

    conn.close()
    diag_text = "\n".join(f"• {d}" for d in dict.fromkeys(all_diag)) if all_diag else "• No new unheard tracks left for those singers."
    return None, f"Could not find a fresh track right now.\n<b>Details:</b>\n{escape_html(diag_text)}"


async def send_recommendation_message(chat_id: int, context: ContextTypes.DEFAULT_TYPE, forced_singer: str | None = None):
    rec, err = await get_unheard_recommendation(forced_singer=forced_singer)
    if err:
        await context.bot.send_message(
            chat_id=chat_id,
            text=err,
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⏭ Try Another Singer", callback_data="rec:next")]]),
        )
        return

    query_str = f"{rec['artist']} - {rec['title']}"
    albums_line = ""
    if rec.get("unheard_albums"):
        albums_line = f"\n💿 <b>Albums to explore:</b> <i>{escape_html(', '.join(rec['unheard_albums'][:3]))}</i>"

    caption = (
        f"<b>Recommended For You (Unheard)</b>\n"
        f"🎵 <b>{escape_html(rec['artist'])} - {escape_html(rec['title'])}</b>\n"
        f"🏷 Genre: <i>{escape_html(rec['genre'])}</i>\n"
        f"💡 {escape_html(rec['reason'])}{albums_line}"
    )

    # Store track pair in bot_data under a short token for the "Never show this music" button
    dislike_key = f"dl_{random.randint(100000, 999999)}"
    context.bot_data[dislike_key] = (rec["artist"], rec["title"])

    inline_q = f"@{INLINE_MUSIC_BOT} {query_str}".strip() if INLINE_MUSIC_BOT else query_str
    next_cb = f"rec:singer:{rec['artist'][:35]}" if forced_singer else "rec:next"

    buttons = [
        [InlineKeyboardButton("🎧 Search Full Song Inline", switch_inline_query_current_chat=inline_q)],
        [
            InlineKeyboardButton("⏭ Next", callback_data=next_cb),
            InlineKeyboardButton("👎 Never Show This Music", callback_data=f"dislike:{dislike_key}"),
        ],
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
            print(f"[AUDIO PREVIEW WARN] {audio_err}")

    await context.bot.send_message(
        chat_id=chat_id,
        text=caption,
        parse_mode="HTML",
        reply_markup=markup,
        disable_web_page_preview=True,
    )


async def cmd_recommend(update: Update, context: ContextTypes.DEFAULT_TYPE):
    singer = " ".join(context.args).strip() or None
    await send_recommendation_message(update.effective_chat.id, context, forced_singer=singer)


# --- 5. "DID YOU MEAN THIS?" MUSIC SEARCH + VOICE/VIDEO RECOGNITION ---
async def search_music_candidates(query: str, limit: int = 5) -> list[dict]:
    results = []
    data, err = await deezer_get("/search", {"q": query, "limit": limit})
    if not err and data.get("data"):
        for m in data["data"]:
            results.append({
                "artist": m.get("artist", {}).get("name", "Unknown"),
                "title": m.get("title", "Unknown"),
                "album": m.get("album", {}).get("title", ""),
                "preview_url": m.get("preview", ""),
                "link": m.get("link", ""),
                "source": "Deezer",
            })
    if not results:
        it_items, it_err = await itunes_search(query, entity="song", limit=limit)
        if not it_err:
            for s in it_items:
                results.append({
                    "artist": s.get("artistName", "Unknown"),
                    "title": s.get("trackName", "Unknown"),
                    "album": s.get("collectionName", ""),
                    "preview_url": s.get("previewUrl", ""),
                    "link": s.get("trackViewUrl", ""),
                    "source": "iTunes",
                })
    return results


async def present_did_you_mean(target_msg, user_id: int, query_label: str, candidates: list[dict]):
    if not candidates:
        await target_msg.reply_text(f"No matches found for <b>{escape_html(query_label)}</b>.", parse_mode="HTML")
        return

    FIND_CACHE[user_id] = candidates
    conn = get_db()
    lines = [f"🤔 <b>Did you mean one of these?</b> (<i>{escape_html(query_label)}</i>)\n"]
    buttons = []

    for idx, c in enumerate(candidates):
        exists = conn.execute(
            "SELECT channel_title FROM tracks WHERE LOWER(performer) = LOWER(?) AND LOWER(title) = LOWER(?)",
            (c["artist"], c["title"]),
        ).fetchone()
        badge = f"✅ In {exists['channel_title']}" if exists else "🆕 New"
        lines.append(f"{idx + 1}. <b>{escape_html(c['artist'])} - {escape_html(c['title'])}</b> ({badge})")
        buttons.append([
            InlineKeyboardButton(f"🎵 {c['artist']} - {c['title']}"[:42], callback_data=f"pickfind:{idx}")
        ])

    conn.close()
    await target_msg.reply_text(
        "\n".join(lines),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


async def cmd_find(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = " ".join(context.args).strip()
    if not query:
        await update.message.reply_text("Usage: <code>/find artist or song name</code>", parse_mode="HTML")
        return
    candidates = await search_music_candidates(query, limit=5)
    await present_did_you_mean(update.message, update.effective_user.id, query, candidates)


async def handle_audio_clip_recognition(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Recognizes voice notes or short video clips (e.g. Instagram clips) and asks 'Did you mean this?'."""
    msg = update.message
    media = msg.voice or msg.video or msg.video_note
    if not media:
        return

    if not AUDD_API_TOKEN:
        await msg.reply_text(
            "🎙 <b>Audio/Video Recognition Setup Needed:</b>\n"
            "Set <code>AUDD_API_TOKEN</code> (free tier at audd.io) in your Railway Variables to identify songs from voice notes or Instagram video clips!",
            parse_mode="HTML",
        )
        return

    status = await msg.reply_text("🎧 Listening to clip to identify the song...")
    tg_file = await media.get_file()
    raw_bytes = bytes(await tg_file.download_as_bytearray())

    form = aiohttp.FormData()
    form.add_field("api_token", AUDD_API_TOKEN)
    form.add_field("return", "deezer,apple_music")
    form.add_field("file", raw_bytes, filename="clip.ogg", content_type="application/octet-stream")

    try:
        async with aiohttp.ClientSession() as session:
            async with session.post("https://api.audd.io/", data=form, timeout=20) as resp:
                data = await resp.json()
    except Exception as e:
        await status.edit_text(f"⚠️ Recognition network error: <code>{escape_html(str(e))}</code>", parse_mode="HTML")
        return

    result = data.get("result")
    if not result:
        await status.edit_text("Could not recognize a song from that clip. Try a clearer 5–10 second audio sample.")
        return

    artist = result.get("artist", "Unknown")
    title = result.get("title", "Unknown")
    await status.delete()
    candidates = await search_music_candidates(f"{artist} {title}", limit=3)
    if not candidates:
        candidates = [{"artist": artist, "title": title, "album": result.get("album", ""), "preview_url": "", "link": "", "source": "AudD"}]
    await present_did_you_mean(msg, update.effective_user.id, f"{artist} - {title}", candidates)


# --- 6. COLLECTIONS: PLAY ALL IN ORDER + ADD + REMOVE ---
async def cmd_collections(update: Update, context: ContextTypes.DEFAULT_TYPE):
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

    lines = ["<b>🎧 Your Collections</b> (tap a collection to open & play all in order):\n"]
    buttons = []
    for c in cols:
        lines.append(f"• <b>{escape_html(c['name'])}</b> ({c['cnt']} tracks)")
        buttons.append([InlineKeyboardButton(f"📂 {c['name']} ({c['cnt']} songs)", callback_data=f"colopen:{c['id']}")])

    await update.message.reply_text(
        "\n".join(lines),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


async def show_collection_detail(target_msg, col_id: int, edit: bool = False):
    conn = get_db()
    col = conn.execute("SELECT id, name FROM collections WHERE id = ?", (col_id,)).fetchone()
    if not col:
        conn.close()
        await target_msg.reply_text("Collection not found.")
        return

    items = conn.execute(
        """
        SELECT ci.id as item_id, ci.position, t.id as track_id, t.performer, t.title
        FROM collection_items ci
        JOIN tracks t ON ci.track_id = t.id
        WHERE ci.collection_id = ?
        ORDER BY ci.position ASC, ci.id ASC
        """,
        (col_id,),
    ).fetchall()
    conn.close()

    if not items:
        text = (
            f"<b>🎧 {escape_html(col['name'])}</b> (0 tracks)\n\n"
            f"Add tracks with:\n<code>/addtocol {escape_html(col['name'])} | track_id1, track_id2</code>"
        )
        if edit:
            await target_msg.edit_text(text, parse_mode="HTML")
        else:
            await target_msg.reply_text(text, parse_mode="HTML")
        return

    lines = [f"<b>🎧 {escape_html(col['name'])}</b> — {len(items)} songs in order:\n"]
    for idx, it in enumerate(items, start=1):
        lines.append(f"{idx}. <code>#{it['track_id']}</code> {escape_html(it['performer'])} - {escape_html(it['title'])}")

    buttons = [
        [InlineKeyboardButton(f"▶ Play All ({len(items)} Songs in Order)", callback_data=f"colplayall:{col_id}")],
        [
            InlineKeyboardButton("🗑 Remove a Song", callback_data=f"colremmenu:{col_id}"),
            InlineKeyboardButton("📦 Export ZIP", callback_data=f"zipcol:{col_id}"),
        ],
    ]
    text = "\n".join(lines)[:4000]
    markup = InlineKeyboardMarkup(buttons)
    if edit:
        await target_msg.edit_text(text, parse_mode="HTML", reply_markup=markup)
    else:
        await target_msg.reply_text(text, parse_mode="HTML", reply_markup=markup)


async def play_entire_collection(chat_id: int, context: ContextTypes.DEFAULT_TYPE, col_id: int):
    """Sends all songs in the collection sequentially so Telegram's audio player queues and plays them in order."""
    conn = get_db()
    col = conn.execute("SELECT id, name FROM collections WHERE id = ?", (col_id,)).fetchone()
    if not col:
        conn.close()
        await context.bot.send_message(chat_id=chat_id, text="Collection not found.")
        return

    items = conn.execute(
        """
        SELECT t.id as track_id, t.channel_id, t.message_id, t.performer, t.title
        FROM collection_items ci
        JOIN tracks t ON ci.track_id = t.id
        WHERE ci.collection_id = ?
        ORDER BY ci.position ASC, ci.id ASC
        """,
        (col_id,),
    ).fetchall()
    conn.close()

    if not items:
        await context.bot.send_message(chat_id=chat_id, text="This collection is empty.")
        return

    await context.bot.send_message(
        chat_id=chat_id,
        text=f"▶ Playing <b>{escape_html(col['name'])}</b> ({len(items)} tracks in order)...",
        parse_mode="HTML",
    )

    sent_count = 0
    for idx, it in enumerate(items, start=1):
        try:
            await context.bot.copy_message(
                chat_id=chat_id,
                from_chat_id=it["channel_id"],
                message_id=it["message_id"],
                caption=f"{idx}/{len(items)} • {it['performer']} - {it['title']}",
            )
            sent_count += 1
            await asyncio.sleep(1.1)  # Pacing to preserve exact order and avoid Telegram flood limits
        except Exception as e:
            print(f"[PLAY ALL WARN] Track #{it['track_id']} failed: {e}")

    await context.bot.send_message(
        chat_id=chat_id,
        text=f"✅ Queued {sent_count}/{len(items)} tracks from <b>{escape_html(col['name'])}</b>.",
        parse_mode="HTML",
    )


async def cmd_addtocol(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_USER_ID:
        return
    raw = " ".join(context.args).strip()
    if "|" not in raw:
        await update.message.reply_text(
            "Usage: <code>/addtocol Collection Name | track_id1, track_id2</code>\n"
            "Or by song name: <code>/addtocol Driving | Song Title</code>",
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
            "INSERT OR IGNORE INTO collection_items (collection_id, track_id, position) VALUES (?, ?, ?)",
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


async def cmd_removecol(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Usage: /removecol Driving | 14   (or /removecol Driving | Song Title)"""
    if update.effective_user.id != ADMIN_USER_ID:
        return
    raw = " ".join(context.args).strip()
    if "|" not in raw:
        await update.message.reply_text(
            "Usage: <code>/removecol Collection Name | track_id_or_title</code>",
            parse_mode="HTML",
        )
        return

    col_name, target_tok = [p.strip() for p in raw.split("|", 1)]
    conn = get_db()
    col = conn.execute("SELECT id, name FROM collections WHERE LOWER(name) = LOWER(?)", (col_name,)).fetchone()
    if not col:
        conn.close()
        await update.message.reply_text(f"Collection <b>{escape_html(col_name)}</b> not found.", parse_mode="HTML")
        return

    if target_tok.isdigit():
        row = conn.execute(
            """
            SELECT ci.id as item_id, t.performer, t.title
            FROM collection_items ci JOIN tracks t ON ci.track_id = t.id
            WHERE ci.collection_id = ? AND t.id = ?
            """,
            (col["id"], int(target_tok)),
        ).fetchone()
    else:
        like = f"%{target_tok}%"
        row = conn.execute(
            """
            SELECT ci.id as item_id, t.performer, t.title
            FROM collection_items ci JOIN tracks t ON ci.track_id = t.id
            WHERE ci.collection_id = ? AND (t.title LIKE ? OR t.performer LIKE ?)
            LIMIT 1
            """,
            (col["id"], like, like),
        ).fetchone()

    if not row:
        conn.close()
        await update.message.reply_text("Song not found in that collection.")
        return

    conn.execute("DELETE FROM collection_items WHERE id = ?", (row["item_id"],))
    conn.commit()
    conn.close()
    await update.message.reply_text(
        f"🗑 Removed <b>{escape_html(row['performer'])} - {escape_html(row['title'])}</b> from <b>{escape_html(col['name'])}</b>.",
        parse_mode="HTML",
    )


async def cmd_play(update: Update, context: ContextTypes.DEFAULT_TYPE):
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
    await play_entire_collection(update.effective_chat.id, context, col["id"])


# --- 7. STATS WITH CLICKABLE TOP SINGERS & ARTIST DISCOVERY ---
async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    conn = get_db()
    total = conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]
    hof_total = conn.execute("SELECT COUNT(*) FROM tracks WHERE is_hof = 1").fetchone()[0]
    col_total = conn.execute("SELECT COUNT(*) FROM collections").fetchone()[0]
    by_channel = conn.execute(
        "SELECT channel_title, COUNT(*) as cnt FROM tracks GROUP BY channel_id ORDER BY cnt DESC"
    ).fetchall()
    top_artists = conn.execute(
        "SELECT performer, COUNT(*) as cnt FROM tracks WHERE performer != 'Unknown Artist' GROUP BY LOWER(performer) ORDER BY cnt DESC LIMIT 7"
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
        f"<b>Top Singers (tap below to inspect & discover unheard albums):</b>\n{art_text}\n\n"
        f"<b>Top Genres:</b>\n{gen_text}"
    )

    buttons = []
    for a in top_artists:
        singer_label = a["performer"]
        buttons.append([
            InlineKeyboardButton(f"🎤 {singer_label} ({a['cnt']})", callback_data=f"singer:{singer_label[:35]}")
        ])

    await update.message.reply_text(
        text,
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(buttons) if buttons else None,
    )


async def show_singer_detail(target_msg, singer_name: str):
    conn = get_db()
    rows = conn.execute(
        "SELECT id, title, genre, is_hof FROM tracks WHERE LOWER(performer) = LOWER(?) ORDER BY is_hof DESC, id DESC",
        (singer_name,),
    ).fetchall()
    conn.close()

    if not rows:
        await target_msg.reply_text(f"No tracks found for <b>{escape_html(singer_name)}</b>.", parse_mode="HTML")
        return

    lines = [f"<b>🎤 {escape_html(singer_name)}</b> ({len(rows)} songs in your library)\n"]
    buttons = [
        [
            InlineKeyboardButton(
                f"💿 Recommend Unheard Albums & Songs by {singer_name[:22]}",
                callback_data=f"rec:singer:{singer_name[:35]}",
            )
        ]
    ]
    for r in rows[:15]:
        star = "⭐ " if r["is_hof"] else ""
        lines.append(f"• <code>#{r['id']}</code> {star}{escape_html(r['title'])} <i>[{escape_html(r['genre'])}]</i>")
        buttons.append([InlineKeyboardButton(f"▶ {r['title']}"[:40], callback_data=f"playtrack:{r['id']}")])

    await target_msg.reply_text(
        "\n".join(lines)[:4000],
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


# --- 8. ZIP ARCHIVE MAKER (HOF OR COLLECTION) ---
async def create_and_send_zip(chat_id: int, context: ContextTypes.DEFAULT_TYPE, zip_title: str, rows: list[sqlite3.Row]):
    if not rows:
        await context.bot.send_message(chat_id=chat_id, text="No tracks found to archive.")
        return

    status = await context.bot.send_message(
        chat_id=chat_id,
        text=f"📦 Building ZIP archive for <b>{escape_html(zip_title)}</b> ({len(rows)} tracks)...",
        parse_mode="HTML",
    )

    safe_name = re.sub(r"[^A-Za-z0-9_\-]+", "_", zip_title).strip("_") or "music_archive"
    with tempfile.TemporaryDirectory() as tmpdir:
        zip_path = os.path.join(tmpdir, f"{safe_name}.zip")
        packed = 0

        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for idx, r in enumerate(rows, start=1):
                try:
                    # Forward briefly to get file_id, then delete forwarded helper message
                    fwd = await context.bot.forward_message(
                        chat_id=chat_id,
                        from_chat_id=r["channel_id"],
                        message_id=r["message_id"],
                    )
                    if fwd.audio:
                        tg_file = await fwd.audio.get_file()
                        raw_audio = bytes(await tg_file.download_as_bytearray())
                        fname = re.sub(r'[\\/*?:"<>|]', "", f"{idx:03d} - {r['performer']} - {r['title']}.mp3")
                        zf.writestr(fname, raw_audio)
                        packed += 1
                    try:
                        await fwd.delete()
                    except Exception:
                        pass
                except Exception as e:
                    print(f"[ZIP SKIP] Track #{r['id']}: {e}")

        if packed == 0:
            await status.edit_text("⚠️ Could not download audio files (files over 20 MB cannot be downloaded via standard Bot API).")
            return

        with open(zip_path, "rb") as f:
            await context.bot.send_document(
                chat_id=chat_id,
                document=f,
                filename=f"{safe_name}.zip",
                caption=f"📦 <b>{escape_html(zip_title)}</b> — {packed}/{len(rows)} tracks archived.",
                parse_mode="HTML",
            )
    await status.delete()


async def cmd_zip(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Usage: /zip hof   OR   /zip Driving"""
    if update.effective_user.id != ADMIN_USER_ID:
        return
    target = " ".join(context.args).strip()
    if not target:
        await update.message.reply_text(
            "Usage:\n• <code>/zip hof</code> — ZIP all Hall of Fame songs\n• <code>/zip Collection Name</code> — ZIP a collection",
            parse_mode="HTML",
        )
        return

    conn = get_db()
    if target.lower() == "hof":
        rows = conn.execute("SELECT * FROM tracks WHERE is_hof = 1 ORDER BY id ASC").fetchall()
        conn.close()
        await create_and_send_zip(update.effective_chat.id, context, "Hall_of_Fame", rows)
        return

    col = conn.execute("SELECT id, name FROM collections WHERE LOWER(name) = LOWER(?)", (target,)).fetchone()
    if not col:
        conn.close()
        await update.message.reply_text(f"Collection <b>{escape_html(target)}</b> not found.", parse_mode="HTML")
        return

    rows = conn.execute(
        """
        SELECT t.*
        FROM collection_items ci JOIN tracks t ON ci.track_id = t.id
        WHERE ci.collection_id = ?
        ORDER BY ci.position ASC
        """,
        (col["id"],),
    ).fetchall()
    conn.close()
    await create_and_send_zip(update.effective_chat.id, context, col["name"], rows)


# --- 9. BACKUP EXPORT & BULK CSV IMPORT (MATCHING FORMAT) ---
async def cmd_export(update: Update, context: ContextTypes.DEFAULT_TYPE):
    conn = get_db()
    rows = conn.execute("SELECT * FROM tracks ORDER BY id ASC").fetchall()
    col_map: dict[int, list[str]] = {}
    for c in conn.execute(
        """
        SELECT ci.track_id, c.name
        FROM collection_items ci JOIN collections c ON ci.collection_id = c.id
        ORDER BY ci.position ASC
        """
    ).fetchall():
        col_map.setdefault(c["track_id"], []).append(c["name"])
    conn.close()

    if not rows:
        await update.message.reply_text("Database is empty.")
        return

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["ID", "Channel", "ChannelID", "MessageID", "Artist", "Title", "Genre", "HOF", "Collections", "Link"])
    for r in rows:
        link = make_post_link(r["channel_id"], r["channel_username"], r["message_id"]) or ""
        cols_str = "; ".join(col_map.get(r["id"], []))
        writer.writerow([
            r["id"],
            r["channel_title"],
            r["channel_id"],
            r["message_id"],
            r["performer"],
            r["title"],
            r["genre"],
            r["is_hof"],
            cols_str,
            link,
        ])

    data = io.BytesIO(output.getvalue().encode("utf-8-sig"))
    data.name = "music_catalog_backup.csv"
    await update.message.reply_document(
        document=data,
        caption=f"Exported {len(rows)} tracks. Reply to this CSV with <code>/import</code> anytime to restore/bulk-import.",
        parse_mode="HTML",
    )


async def cmd_import(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Reply to an exported CSV file with /import (or send CSV with caption /import)."""
    if update.effective_user.id != ADMIN_USER_ID:
        return
    msg = update.message
    doc = msg.document or (msg.reply_to_message.document if msg.reply_to_message else None)
    if not doc or not (doc.file_name or "").lower().endswith(".csv"):
        await msg.reply_text(
            "Send your backup <code>.csv</code> file with caption <code>/import</code> (or reply <code>/import</code> to the CSV).",
            parse_mode="HTML",
        )
        return

    tg_file = await doc.get_file()
    raw = bytes(await tg_file.download_as_bytearray()).decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(raw))

    conn = get_db()
    imported = 0
    for row in reader:
        artist = (row.get("Artist") or "Unknown Artist").strip()
        title = (row.get("Title") or "").strip()
        if not title:
            continue
        channel_title = (row.get("Channel") or "Imported").strip()
        channel_id = int(row["ChannelID"]) if str(row.get("ChannelID", "")).lstrip("-").isdigit() else 0
        message_id = int(row["MessageID"]) if str(row.get("MessageID", "")).isdigit() else random.randint(1000000, 9999999)
        genre = (row.get("Genre") or "Unknown").strip()
        is_hof = 1 if str(row.get("HOF", "0")).strip() in ("1", "True", "true", "YES", "yes") else 0

        cur = conn.execute(
            """
            INSERT OR IGNORE INTO tracks
            (channel_id, channel_title, channel_username, message_id, title, performer, duration, genre, is_hof, date)
            VALUES (?, ?, NULL, ?, ?, ?, 0, ?, ?, '')
            """,
            (channel_id, channel_title, message_id, title, artist, genre, is_hof),
        )
        if cur.rowcount > 0:
            imported += 1

        # Restore HOF and collection memberships if present
        track_row = conn.execute(
            "SELECT id FROM tracks WHERE LOWER(performer) = LOWER(?) AND LOWER(title) = LOWER(?)",
            (artist, title),
        ).fetchone()
        if track_row:
            if is_hof:
                conn.execute("UPDATE tracks SET is_hof = 1 WHERE id = ?", (track_row["id"],))
            for col_name in [c.strip() for c in (row.get("Collections") or "").split(";") if c.strip()]:
                conn.execute("INSERT OR IGNORE INTO collections (name) VALUES (?)", (col_name,))
                c_row = conn.execute("SELECT id FROM collections WHERE LOWER(name) = LOWER(?)", (col_name,)).fetchone()
                if c_row:
                    pos = conn.execute(
                        "SELECT COALESCE(MAX(position), 0) + 1 FROM collection_items WHERE collection_id = ?",
                        (c_row["id"],),
                    ).fetchone()[0]
                    conn.execute(
                        "INSERT OR IGNORE INTO collection_items (collection_id, track_id, position) VALUES (?, ?, ?)",
                        (c_row["id"], track_row["id"], pos),
                    )

    conn.commit()
    conn.close()
    await msg.reply_text(f"✅ Bulk import complete: <b>{imported}</b> new tracks added (existing tracks & collections synced).", parse_mode="HTML")


# --- 10. DUPLICATE FINDER & DELETE ---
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
            lines.append(f'   └ Copy <code>#{extra["id"]}</code> in <i>{escape_html(extra["channel_title"])}</i>')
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

    try:
        await context.bot.delete_message(chat_id=row["channel_id"], message_id=row["message_id"])
    except Exception:
        pass

    await update.message.reply_text(
        f"Deleted <b>{escape_html(row['performer'])} - {escape_html(row['title'])}</b>.",
        parse_mode="HTML",
    )


# --- 11. PLAIN TEXT COLLECTION TRIGGER & CALLBACK ROUTER ---
async def handle_plain_text_collection(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (update.message.text or "").strip()
    if not text:
        return
    conn = get_db()
    col = conn.execute("SELECT id FROM collections WHERE LOWER(name) = LOWER(?)", (text,)).fetchone()
    conn.close()
    if col:
        await play_entire_collection(update.effective_chat.id, context, col["id"])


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

    elif data.startswith("rec:singer:"):
        singer = data.split(":", 2)[2]
        await send_recommendation_message(query.message.chat.id, context, forced_singer=singer)

    elif data.startswith("dislike:"):
        key = data.split(":", 1)[1]
        pair = context.bot_data.pop(key, None)
        if pair:
            ca, ct = normalize_track_key(pair[0], pair[1])
            conn = get_db()
            conn.execute("INSERT OR IGNORE INTO disliked_tracks (artist, title) VALUES (?, ?)", (ca, ct))
            conn.commit()
            conn.close()
            await query.message.reply_text(
                f"🚫 Blacklisted <b>{escape_html(pair[0])} - {escape_html(pair[1])}</b> — I will never show it again.",
                parse_mode="HTML",
            )
            await send_recommendation_message(query.message.chat.id, context)

    elif data.startswith("singer:"):
        singer = data.split(":", 1)[1]
        await show_singer_detail(query.message, singer)

    elif data.startswith("playtrack:"):
        tid = int(data.split(":")[1])
        conn = get_db()
        row = conn.execute("SELECT * FROM tracks WHERE id = ?", (tid,)).fetchone()
        conn.close()
        if not row:
            await query.message.reply_text("Track not found.")
            return
        try:
            await context.bot.copy_message(
                chat_id=query.message.chat.id,
                from_chat_id=row["channel_id"],
                message_id=row["message_id"],
            )
        except Exception as e:
            await query.message.reply_text(
                f"Could not forward audio directly ({escape_html(str(e))}). Ensure the bot is an admin in <b>{escape_html(row['channel_title'])}</b>.",
                parse_mode="HTML",
            )

    elif data.startswith("pickfind:"):
        idx = int(data.split(":")[1])
        cands = FIND_CACHE.get(query.from_user.id, [])
        if idx >= len(cands):
            await query.message.reply_text("Search expired—run /find again.")
            return
        c = cands[idx]
        q_str = f"{c['artist']} - {c['title']}"
        inline_q = f"@{INLINE_MUSIC_BOT} {q_str}".strip() if INLINE_MUSIC_BOT else q_str
        caption = (
            f"🎵 <b>{escape_html(c['artist'])} - {escape_html(c['title'])}</b>\n"
            + (f"💿 Album: <i>{escape_html(c['album'])}</i>\n" if c.get("album") else "")
        )
        btns = [[InlineKeyboardButton("🎧 Get Full Song Inline", switch_inline_query_current_chat=inline_q)]]
        if c.get("link"):
            btns[0].append(InlineKeyboardButton(f"🔗 {c['source']}", url=c["link"]))
        markup = InlineKeyboardMarkup(btns)

        if c.get("preview_url"):
            try:
                await context.bot.send_audio(
                    chat_id=query.message.chat.id,
                    audio=c["preview_url"],
                    title=f"{c['title']} (Preview)",
                    performer=c["artist"],
                    caption=caption,
                    parse_mode="HTML",
                    reply_markup=markup,
                )
                return
            except Exception:
                pass
        await query.message.reply_text(caption, parse_mode="HTML", reply_markup=markup)

    elif data.startswith("colopen:"):
        col_id = int(data.split(":")[1])
        await show_collection_detail(query.message, col_id, edit=True)

    elif data.startswith("colplayall:"):
        col_id = int(data.split(":")[1])
        await play_entire_collection(query.message.chat.id, context, col_id)

    elif data.startswith("colremmenu:"):
        col_id = int(data.split(":")[1])
        conn = get_db()
        items = conn.execute(
            """
            SELECT ci.id as item_id, t.performer, t.title
            FROM collection_items ci JOIN tracks t ON ci.track_id = t.id
            WHERE ci.collection_id = ?
            ORDER BY ci.position ASC
            """,
            (col_id,),
        ).fetchall()
        conn.close()
        btns = [
            [InlineKeyboardButton(f"❌ {it['performer']} - {it['title']}"[:40], callback_data=f"colrem:{col_id}:{it['item_id']}")]
            for it in items
        ]
        btns.append([InlineKeyboardButton("◀ Back", callback_data=f"colopen:{col_id}")])
        await query.edit_message_text("Tap a song to remove it from this collection:", reply_markup=InlineKeyboardMarkup(btns))

    elif data.startswith("colrem:"):
        _, col_id_s, item_id_s = data.split(":")
        conn = get_db()
        conn.execute("DELETE FROM collection_items WHERE id = ?", (int(item_id_s),))
        conn.commit()
        conn.close()
        await show_collection_detail(query.message, int(col_id_s), edit=True)

    elif data.startswith("zipcol:"):
        col_id = int(data.split(":")[1])
        conn = get_db()
        col = conn.execute("SELECT name FROM collections WHERE id = ?", (col_id,)).fetchone()
        rows = conn.execute(
            "SELECT t.* FROM collection_items ci JOIN tracks t ON ci.track_id = t.id WHERE ci.collection_id = ? ORDER BY ci.position ASC",
            (col_id,),
        ).fetchall()
        conn.close()
        if col:
            await create_and_send_zip(query.message.chat.id, context, col["name"], rows)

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
        BotCommand("recommend", "Recommend unheard tracks & albums from HOF"),
        BotCommand("find", "Search music with 'Did you mean' check"),
        BotCommand("collections", "Open & play collections in order"),
        BotCommand("addtocol", "Add tracks to a collection"),
        BotCommand("removecol", "Remove a track from a collection"),
        BotCommand("play", "Play an entire collection in order"),
        BotCommand("hof", "Browse & play Hall of Fame tracks"),
        BotCommand("list", "Browse & play all indexed tracks"),
        BotCommand("stats", "Library stats & clickable top singers"),
        BotCommand("zip", "Download ZIP archive of HOF or collection"),
        BotCommand("duplicates", "Find and delete duplicate songs"),
        BotCommand("export", "Export backup CSV"),
        BotCommand("import", "Bulk import/restore from backup CSV"),
    ])


def main():
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()

    app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POST & filters.AUDIO, handle_new_channel_post))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.AUDIO, handle_forwarded_hof))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & (filters.VOICE | filters.VIDEO | filters.VIDEO_NOTE), handle_audio_clip_recognition))
    app.add_handler(CommandHandler(["start", "help", "stats"], cmd_stats))
    app.add_handler(CommandHandler("list", cmd_list))
    app.add_handler(CommandHandler("hof", cmd_hof))
    app.add_handler(CommandHandler("recommend", cmd_recommend))
    app.add_handler(CommandHandler("find", cmd_find))
    app.add_handler(CommandHandler("collections", cmd_collections))
    app.add_handler(CommandHandler("addtocol", cmd_addtocol))
    app.add_handler(CommandHandler("removecol", cmd_removecol))
    app.add_handler(CommandHandler("play", cmd_play))
    app.add_handler(CommandHandler("zip", cmd_zip))
    app.add_handler(CommandHandler("duplicates", cmd_duplicates))
    app.add_handler(CommandHandler("delete", cmd_delete))
    app.add_handler(CommandHandler("export", cmd_export))
    app.add_handler(CommandHandler("import", cmd_import))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND, handle_plain_text_collection))
    app.add_handler(CallbackQueryHandler(handle_callbacks))

    print("Music Catalog & Discovery Bot v2 running...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
