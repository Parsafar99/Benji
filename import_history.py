import asyncio
import sqlite3
import aiohttp
from telethon import TelegramClient
from telethon.tl.types import DocumentAttributeAudio, InputMessagesFilterMusic

# --- CONFIGURATION ---
API_ID = 12345678
API_HASH = "your_api_hash_here"
LASTFM_API_KEY = "your_lastfm_api_key_here"
DB_PATH = "music_catalog.db"

# Put your 4 channels here ("@username" or integer ID like -1001234567890)
CHANNELS = [
    "@your_channel_1",
    "@your_channel_2",
    "@your_channel_3",
    "@your_channel_4",
]

# If one of your channels IS your Hall of Fame, put its "@username" or ID here (or leave None and forward HOF songs to the bot)
HOF_CHANNEL = "@your_hof_channel"


def init_db():
    conn = sqlite3.connect(DB_PATH)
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
    conn.commit()
    return conn


def build_bot_api_channel_id(entity_id: int) -> int:
    s = str(entity_id)
    return int(f"-100{s}") if not s.startswith("-100") else entity_id


async def fetch_genre(session: aiohttp.ClientSession, artist: str, title: str) -> str:
    if not LASTFM_API_KEY or LASTFM_API_KEY == "your_lastfm_api_key_here":
        return "Unknown"
    url = "https://ws.audioscrobbler.com/2.0/"
    params = {
        "method": "track.getTopTags",
        "artist": artist,
        "track": title,
        "api_key": LASTFM_API_KEY,
        "format": "json",
        "autocorrect": 1,
    }
    try:
        async with session.get(url, params=params, timeout=8) as resp:
            data = await resp.json()
            tags = data.get("toptags", {}).get("tag", [])
            if tags:
                return tags[0]["name"].title()
        # Fallback to artist tags if track tags are empty
        params["method"] = "artist.getTopTags"
        params.pop("track", None)
        async with session.get(url, params=params, timeout=8) as resp:
            data = await resp.json()
            tags = data.get("toptags", {}).get("tag", [])
            if tags:
                return tags[0]["name"].title()
    except Exception:
        pass
    return "Unknown"


async def scan_channels():
    conn = init_db()
    client = TelegramClient("history_scanner_session", API_ID, API_HASH)
    await client.start()

    hof_bot_id = None
    if HOF_CHANNEL:
        try:
            hof_ent = await client.get_entity(HOF_CHANNEL)
            hof_bot_id = build_bot_api_channel_id(hof_ent.id)
        except Exception as e:
            print(f"Could not resolve HOF_CHANNEL: {e}")

    async with aiohttp.ClientSession(headers={"User-Agent": "MusicCatalogBot/1.0"}) as http:
        total_added = 0
        for ch in CHANNELS:
            entity = await client.get_entity(ch)
            bot_chat_id = build_bot_api_channel_id(entity.id)
            channel_title = getattr(entity, "title", str(ch))
            channel_username = getattr(entity, "username", None)
            is_hof = 1 if (hof_bot_id and bot_chat_id == hof_bot_id) else 0

            print(f"Scanning: {channel_title} (HOF={bool(is_hof)})...")
            count = 0

            async for msg in client.iter_messages(entity, filter=InputMessagesFilterMusic, reverse=True):
                if not msg.document:
                    continue

                title, performer, duration = None, None, 0
                for attr in msg.document.attributes:
                    if isinstance(attr, DocumentAttributeAudio):
                        title = attr.title
                        performer = attr.performer
                        duration = attr.duration
                        break

                title = (title or msg.file.name or f"Track #{msg.id}").strip()
                performer = (performer or "Unknown Artist").strip()
                genre = await fetch_genre(http, performer, title)

                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO tracks
                    (channel_id, channel_title, channel_username, message_id, title, performer, duration, genre, is_hof, date)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        bot_chat_id,
                        channel_title,
                        channel_username,
                        msg.id,
                        title,
                        performer,
                        duration,
                        genre,
                        is_hof,
                        msg.date.isoformat() if msg.date else "",
                    ),
                )
                if cur.rowcount > 0:
                    count += 1
                    total_added += 1
                await asyncio.sleep(0.25)  # Respect Last.fm rate limit

            conn.commit()
            print(f"  -> Imported {count} tracks from {channel_title}")

    await client.disconnect()
    conn.close()
    print(f"\nDone! Total imported: {total_added}")


if __name__ == "__main__":
    asyncio.run(scan_channels())