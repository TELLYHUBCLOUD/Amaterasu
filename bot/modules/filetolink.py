from asyncio import sleep
from contextlib import suppress
from datetime import datetime
from html import escape
from json import loads as json_loads
from math import isfinite
from os import environ
from pathlib import Path
from secrets import token_urlsafe
from time import time
from urllib.parse import quote

from pyrogram import ContinuePropagation
from pyrogram.enums import ButtonStyle
from pyrogram.errors import FloodWait
from pyrogram.types import ReplyParameters

from bot import LOGGER
from bot.core.config_manager import Config
from bot.helper.ext_utils.bot_utils import arg_parser, get_web_secret
from bot.helper.ext_utils.db_handler import database
from bot.helper.ext_utils.status_utils import (
    get_progress_bar_string,
    get_readable_file_size,
    get_readable_time,
)
from bot.helper.ext_utils.shortener_utils import short_url
from bot.helper.telegram_helper.button_build import ButtonMaker
from bot.helper.telegram_helper.compat import get_user_mention
from bot.helper.ext_utils.links_utils import is_telegram_link
from bot.helper.ext_utils.split_parts import split_trims
from bot.helper.ext_utils.stream_links import (
    merge_blocker,
    merge_title,
    order_parts,
    parse_stream_args,
    timeline,
    token_of,
    uses_extras,
)
from bot.helper.telegram_helper.filters import CustomFilters
from bot.helper.telegram_helper.message_utils import (
    delete_links,
    edit_message,
    get_tg_link_message,
    send_message,
)
from web.security import make_route_token, verify_route_token
# Phase 2.12 — import canonical media helpers from tg_utils (deduplication)
from bot.helper.telegram_helper.tg_utils import (
    MEDIA_TYPES,
    get_media,
    get_media_type,
)


def get_filename(message, media=None):
    media = media or get_media(message)
    filename = getattr(media, "file_name", None) if media else None
    if filename:
        return filename.decode("utf-8", errors="replace") if isinstance(filename, bytes) else str(filename)

    media_type = get_media_type(message)
    ext_map = {
        "photo": "jpg",
        "audio": "mp3",
        "voice": "ogg",
        "video": "mp4",
        "animation": "mp4",
        "video_note": "mp4",
        "sticker": "webp",
    }
    ext = ext_map.get(media_type, "bin")
    timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
    return f"Amaterasu FileToLink_{timestamp}.{ext}"


def quote_media_name(filename: str) -> str:
    return quote(str(filename).replace("/", "_"), safe="")


def is_streamable(filename):
    ext = filename.split('.')[-1].lower() if '.' in filename else ''
    streamable_exts = [
        'mp4', 'mkv', 'webm', 'avi', 'mov', 'flv', 'wmv', 'm4v', # Video
        'mp3', 'ogg', 'wav', 'flac', 'm4a', 'aac', # Audio
        'jpg', 'jpeg', 'png', 'gif', 'webp', 'bmp', 'svg', # Image
        'pdf', 'doc', 'docx', 'txt' # Docs
    ]
    return ext in streamable_exts


def _cache_usage():
    cache_dir = Path(environ.get("FILETOLINK_CACHE_DIR", "/tmp/amaterasu-filetolink"))
    total_size = 0
    file_count = 0
    with suppress(OSError):
        for path in cache_dir.rglob('*'):
            with suppress(OSError):
                if path.is_file() and path.suffix not in {'.part', '.json'}:
                    total_size += path.stat().st_size
                    file_count += 1
    return cache_dir, file_count, total_size


def _safe_number(value, default=0.0):
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return float(default)
    return number if isfinite(number) else float(default)


def _safe_count(value, default=0):
    return max(int(_safe_number(value, default)), 0)


def _read_filetolink_status() -> dict:
    """Read the web worker's atomic runtime snapshot."""
    status_path = Path(
        environ.get(
            "FILETOLINK_STATUS_FILE", "/tmp/amaterasu-filetolink-status.json"
        )
    )
    snapshot = {}
    with suppress(OSError, ValueError, TypeError):
        snapshot = json_loads(status_path.read_text(encoding="utf-8"))
        if not isinstance(snapshot, dict):
            snapshot = {}

    cache = snapshot.get("cache") if isinstance(snapshot.get("cache"), dict) else {}
    if "files" not in cache or "bytes" not in cache:
        _, fallback_files, fallback_bytes = _cache_usage()
        cache.setdefault("files", fallback_files)
        cache.setdefault("bytes", fallback_bytes)
    try:
        cache_total_mb = max(int(environ.get("FILETOLINK_CACHE_TOTAL_MAX_MB", "2048")), 0)
    except (TypeError, ValueError):
        cache_total_mb = 2048
    cache.setdefault("max_bytes", cache_total_mb * 1024 * 1024)
    snapshot["cache"] = cache

    updated_at = _safe_number(snapshot.get("updated_at"))
    snapshot["stale"] = not updated_at or time() - updated_at > 10
    snapshot.setdefault("workers", {"ready": 0, "total": 0})
    snapshot.setdefault("transfers", [])
    snapshot.setdefault("active_count", len(snapshot["transfers"]))
    snapshot.setdefault("aggregate_speed", 0)
    return snapshot


def _filetolink_state(snapshot: dict) -> tuple[str, str]:
    if not Config.BASE_URL:
        return "⚪", "Disabled"
    if snapshot.get("stale") or snapshot.get("state") == "stopped":
        return "🔴", "Offline"
    state = str(snapshot.get("state") or "ready").lower()
    if state == "streaming":
        return "🟢", "Streaming"
    if state == "degraded":
        return "🟠", "Degraded"
    return "🟢", "Ready"


def build_filetolink_status(
    sid: int,
    *,
    standalone: bool = False,
    page_no: int = 1,
):
    """Render FileToLink with the same task-card language as /status."""
    snapshot = _read_filetolink_status()
    transfers = snapshot.get("transfers")
    if not isinstance(transfers, list):
        transfers = []
    transfers = sorted(
        (item for item in transfers if isinstance(item, dict)),
        key=lambda item: _safe_number(item.get("started_at")),
    )

    transfer_cards = []
    for index, transfer in enumerate(transfers, start=1):
        name = str(transfer.get("name") or "Unknown file")
        if len(name) > 70:
            name = f"{name[:67]}..."
        total = _safe_count(transfer.get("total"))
        processed = _safe_count(transfer.get("bytes_sent"))
        progress = min(max(_safe_number(transfer.get("progress")), 0), 100)
        mode = "Downloading" if str(transfer.get("mode")).lower() == "download" else "Streaming"
        elapsed = get_readable_time(
            max(time() - _safe_number(transfer.get("started_at"), time()), 0)
        ) or "0s"
        transfer_cards.append(
            f"╭─ ▶ <b>TRANSFER {index:02d}</b> : <b>{escape(name)}</b>\n"
            f"├─ <b>Status</b> : <code>{mode}</code>\n"
            f"├─ <b>Progress</b> : <code>{get_progress_bar_string(progress)} {progress:.1f}%</code>\n"
            f"├─ <b>Processed</b> : <code>{get_readable_file_size(processed)} / {get_readable_file_size(total)}</code>\n"
            f"├─ <b>Speed</b> : <code>↓ {get_readable_file_size(_safe_number(transfer.get('speed')))}/s</code>\n"
            f"├─ <b>Elapsed</b> : <code>◷ {elapsed}</code>\n"
            f"╰─ <b>Source</b> : <code>{escape(str(transfer.get('source') or 'Telegram'))}</code>\n\n"
        )

    state_icon, state_label = _filetolink_state(snapshot)
    workers = snapshot.get("workers") if isinstance(snapshot.get("workers"), dict) else {}
    ready_workers = _safe_count(workers.get("ready"))
    total_workers = _safe_count(workers.get("total"))
    active_count = _safe_count(snapshot.get("active_count"), len(transfers))
    cache = snapshot["cache"]
    cache_files = _safe_count(cache.get("files"))
    cache_bytes = _safe_count(cache.get("bytes"))
    cache_max = _safe_count(cache.get("max_bytes"))
    cache_value = get_readable_file_size(cache_bytes)
    if cache_max:
        cache_value += f" / {get_readable_file_size(cache_max)}"
    cache_value += f" • {cache_files} files"

    metrics = (
        "<b>✦ SERVICE METRICS</b>\n<pre>\n"
        f"┌─ {'State':<9}: {state_icon} {state_label}\n"
        f"├─ {'Transfers':<9}: {active_count} active\n"
        f"├─ {'Workers':<9}: {ready_workers} / {total_workers} ready\n"
        f"├─ {'Speed':<9}: ↓ {get_readable_file_size(_safe_number(snapshot.get('aggregate_speed')))}/s\n"
        f"└─ {'Cache':<9}: {cache_value}\n</pre>"
    )
    totals = snapshot.get('totals') or {}
    if totals:
        metrics += (f"\n<b>Lifetime delivery</b>: {get_readable_file_size(_safe_count(totals.get('bytes')))}"
                    f" · {_safe_count(totals.get('downloads'))} files"
                    f" · {_safe_count(totals.get('zip_downloads'))} ZIPs")
        if totals.get('persistence') == 'unavailable':
            metrics += '\n<i>Totals are not saved: database unavailable.</i>'

    # /status is normally a media message, so Telegram applies its caption
    # limit. STATUS_LIMIT remains the maximum number of transfers per page;
    # the secondary budget keeps every page safely below that caption limit.
    status_limit = Config.STATUS_LIMIT if Config.STATUS_LIMIT > 0 else 10
    caption_budget = 820
    base_length = len("<b>✦ FILETOLINK STATUS</b>\n\n") + len(metrics)
    pages = []
    current_page = []
    current_length = base_length
    for card in transfer_cards:
        if current_page and (
            len(current_page) >= status_limit
            or current_length + len(card) > caption_budget
        ):
            pages.append(current_page)
            current_page = []
            current_length = base_length
        current_page.append(card)
        current_length += len(card)
    if current_page or not pages:
        pages.append(current_page)

    page_count = len(pages)
    page_no = min(max(int(page_no or 1), 1), page_count)
    text = "<b>✦ FILETOLINK STATUS</b>\n\n"
    if pages[page_no - 1]:
        text += "".join(pages[page_no - 1])
    else:
        text += "<i>No active transfers.</i>\n\n"
    text += metrics

    buttons = ButtonMaker()
    buttons.data_button(
        "↻ REFRESH",
        f"status {sid} flp {page_no}",
        position="header",
        style=ButtonStyle.PRIMARY,
    )
    if standalone:
        buttons.data_button("✕ CLOSE", f"status {sid} dismiss", position="header")
    else:
        buttons.data_button("↩ TASKS", f"status {sid} home", position="header")
    if page_count > 1:
        buttons.data_button(
            "❮ PREV",
            f"status {sid} flp {max(page_no - 1, 1)}",
            position="f_body",
        )
        buttons.data_button(
            f"{page_no:02d} / {page_count:02d}",
            f"status {sid} flp {page_no}",
            position="f_body",
        )
        buttons.data_button(
            "NEXT ❯",
            f"status {sid} flp {min(page_no + 1, page_count)}",
            position="f_body",
        )
    return text, buttons.build_menu(h_cols=2, fb_cols=3)


async def send_filetolink_status(message):
    sid = message.chat.id
    text, buttons = build_filetolink_status(sid, standalone=True)
    await send_message(message, text, buttons)


async def maybe_shorten(link: str) -> str:
    if not (Config.SHORTEN_ENABLED and Config.SHORTEN_MEDIA_LINKS):
        return link
    try:
        return await short_url(link)
    except Exception as e:
        LOGGER.warning(f"Failed to shorten FileToLink URL: {e}")
        return link


async def generate_link_markup(chat_id, message_id, filename, secure_hash=""):
    token_path = f"/{secure_hash}" if secure_hash else f"/{chat_id}/{message_id}/{quote_media_name(filename)}"
    base_url = Config.BASE_URL.rstrip("/")
    
    stream_link = await maybe_shorten(f"{base_url}/watch{token_path}")
    download_link = await maybe_shorten(f"{base_url}/dl{token_path}")
    
    buttons = ButtonMaker()
    buttons.url_button("▶️ STREAM", stream_link, style=ButtonStyle.PRIMARY)
    buttons.url_button("⬇️ DOWNLOAD", download_link, style=ButtonStyle.SUCCESS)
        
    return buttons.build_menu(2), stream_link, download_link


def _stream_token(chat_id, message_id, unique_id):
    return make_route_token(
        get_web_secret(),
        "stream",
        int(chat_id),
        int(message_id),
    )


async def create_filetolink_playlist(name, items, *, min_items=2, **extra):
    """Persist a playlist only when MongoDB is available to both processes."""
    if len(items) < min_items or not Config.BASE_URL or not Config.DATABASE_URL:
        return None
    for _ in range(6):
        token = token_urlsafe(12)
        if await database.add_filetolink_playlist(token, name, items, **extra):
            return f"{Config.BASE_URL.rstrip('/')}/playlist/{token}"
    return None


async def _fresh_link(chat_id, message_id):
    """A newly generated plain link revives its route token if it was deleted."""
    token = _stream_token(chat_id, message_id, "")
    await database.clear_filetolink_link(token)
    return token


async def copy_to_bin(message):
    bin_channel = Config.effective_bin_channel()

    async def copy_message(**kwargs):
        copied = await message.copy(
            chat_id=bin_channel,
            reply_markup=None,
            **kwargs,
        )
        with suppress(Exception):
            await copied.edit_reply_markup(reply_markup=None)
        return copied

    try:
        try:
            return await copy_message()
        except FloodWait as e:
            await sleep(e.value)
            return await copy_message()
    except Exception as e:
        if "MEDIA_CAPTION_TOO_LONG" in str(e):
            try:
                try:
                    return await copy_message(caption=None)
                except FloodWait as flood:
                    await sleep(flood.value)
                    return await copy_message(caption=None)
            except Exception as copy_error:
                LOGGER.error(f"Failed to copy FileToLink media without caption: {copy_error}")
                return None
        LOGGER.error(f"Failed to copy FileToLink media to BIN_CHANNEL: {e}")
        return None


async def prepare_stored_media(message, expires_at=None):
    from bot.helper.ext_utils.go_bridge import publish_go_metadata

    media = get_media(message)
    bin_channel = Config.effective_bin_channel()
    if bin_channel:
        copied = await copy_to_bin(message)
        if not copied:
            raise RuntimeError("Failed to store media in BIN_CHANNEL.")
        media = get_media(copied) or media
        
        user = message.from_user or message.sender_chat
        user_mention = get_user_mention(user)
            
        user_id = user.id
        file_id = getattr(media, "file_unique_id", "Unknown")
        
        reply_text = (
            f"<b>✦ FILETOLINK LOGGER</b>\n<code>"
            f"┌─ {'Requested':<10}: </code>{user_mention}<code>\n"
            f"├─ {'User ID':<10}: {user_id}\n"
            f"└─ {'File ID':<10}: {file_id}</code>"
        )
        
        try:
            await copied.reply(
                reply_text,
                reply_parameters=ReplyParameters(message_id=copied.id),
            )
        except Exception as e:
            LOGGER.error(f"Failed to reply to copied message in BIN_CHANNEL: {e}")
            
        await publish_go_metadata(
            getattr(copied, "_client", None), bin_channel, copied.id, media,
            get_filename(copied, media), expires_at=expires_at,
        )
        return bin_channel, copied.id, media
    await publish_go_metadata(
        getattr(message, "_client", None), message.chat.id, message.id, media,
        get_filename(message, media), expires_at=expires_at,
    )
    return message.chat.id, message.id, media


def build_caption(
    title, filename, readable_size, stream_link, download_link, expires_in=""
):
    title = title.replace("✦ ", "").strip()
    safe_filename = escape(str(filename))
    safe_size = escape(str(readable_size))
    safe_download_text = escape(str(download_link))
    safe_download_href = escape(str(download_link), quote=True)
    safe_stream_text = escape(str(stream_link))
    safe_stream_href = escape(str(stream_link), quote=True)
    caption = (
        f"<b>✦ {title}</b>\n"
        "<i>Your secure media links are ready.</i>\n\n"
        "╭─ <b>FILE DETAILS</b>\n"
        f"├─ <b>Name</b> : <code>{safe_filename}</code>\n"
        + (
            f"├─ <b>Size</b> : <code>{safe_size}</code>\n"
            f"╰─ <b>Expires In</b> : <code>{escape(expires_in)}</code>\n\n"
            if expires_in
            else f"╰─ <b>Size</b> : <code>{safe_size}</code>\n\n"
        )
        + f"<b>⬇️ DOWNLOAD</b>\n<a href=\"{safe_download_href}\">"
        f"{safe_download_text}</a>\n\n"
        f"<b>▶️ STREAM</b>\n<a href=\"{safe_stream_href}\">"
        f"{safe_stream_text}</a>"
    )
    return caption


def parse_link_batch_count(command_text):
    input_list = (command_text or "").split()
    args = {"-i": 0, "link": ""}
    arg_parser(input_list[1:], args)

    has_i_flag = "-i" in input_list[1:]
    raw_count = args["-i"] if has_i_flag else args["link"]
    if raw_count in ("", None) or (has_i_flag and raw_count == 0):
        return None if has_i_flag else 1

    raw_count = str(raw_count).strip()
    if not raw_count.isdigit():
        return None
    return int(raw_count)


async def process_media_message(client, message, reply_to_msg):
    media = get_media(reply_to_msg)
    if not media:
        await send_message(message, "Replied message is not a valid media file.")
        return
        
    filename = get_filename(reply_to_msg, media)
        
    file_size = getattr(media, "file_size", 0) or 0
    readable_size = get_readable_file_size(file_size)
    
    status_msg = await send_message(message, "<i>◷ Processing file... Please wait.</i>")
    
    try:
        chat_id, message_id, stored_media = await prepare_stored_media(reply_to_msg)
        secure_hash = await _fresh_link(chat_id, message_id)
            
        markup, stream_link, download_link = await generate_link_markup(chat_id, message_id, filename, secure_hash)
        
        caption = build_caption(
            "YOUR LINKS ARE READY",
            filename,
            readable_size,
            stream_link,
            download_link,
        )
        
        await edit_message(status_msg, caption, markup)
    except Exception as e:
        LOGGER.error(f"Error in FileToLink processing: {e}")
        await edit_message(
            status_msg,
            f"<b>✦ LINK GENERATION FAILED</b>\n"
            f"<i>{escape(str(e))}</i>",
        )

async def link_command_handler(client, message):
    input_list = (message.text or "").split()
    if len(input_list) > 1 and input_list[1].lower() in {"library", "index", "cancelindex"}:
        from bot.modules.filetolink_library import library_command
        await library_command(client, message, input_list)
        return
    if len(input_list) > 1 and input_list[1].lower() in {"status", "stats", "health"}:
        await send_filetolink_status(message)
        return

    if Config.DISABLE_STREAM:
        await send_message(message, STREAM_OFF)
        return

    if not Config.BASE_URL:
        await send_message(message, "BASE_URL is not configured in the bot settings.")
        return

    extras = parse_stream_args(_without_batch(input_list[1:]))
    if extras["delete"]:
        await _delete_link(message, extras)
        return
    if uses_extras(extras):
        await _extras_links(client, message, extras)
        return

    if not message.reply_to_message:
        await send_message(message, "Please reply to a media file to generate links.")
        return
        
    max_batch = max(1, int(Config.MAX_BATCH_FILES or 50))
    batch_count = parse_link_batch_count(message.text)
    if batch_count is None:
        await send_message(message, "Batch count must be a number. Example: /link -i 10")
        return
    if batch_count < 1 or batch_count > max_batch:
        await send_message(message, f"Batch count must be between 1 and {max_batch}.")
        return
        
    if batch_count > 1:
        start_msg_id = message.reply_to_message.id
        chat_id = message.chat.id
        status_msg = await send_message(message, f"<i>◷ Starting batch processing of {batch_count} files...</i>")
        
        processed = 0
        failed = 0
        playlist_items = []
        
        for msg_id in range(start_msg_id, start_msg_id + batch_count):
            try:
                msg = await client.get_messages(chat_id, msg_id)
                if not msg or msg.empty or not get_media(msg):
                    failed += 1
                    continue
                    
                media = get_media(msg)
                filename = get_filename(msg, media)
                t_chat_id, t_message_id, stored_media = await prepare_stored_media(msg)
                secure_hash = await _fresh_link(t_chat_id, t_message_id)
                playlist_items.append(
                    {"token": secure_hash, "name": filename}
                )
                    
                markup, stream_link, download_link = await generate_link_markup(t_chat_id, t_message_id, filename, secure_hash)
                
                readable_size = get_readable_file_size(getattr(media, "file_size", 0) or 0)
                caption = build_caption(
                    f"BATCH FILE {processed + 1}",
                    filename,
                    readable_size,
                    stream_link,
                    download_link,
                )
                await send_message(message, caption, markup)
                processed += 1
            except Exception as e:
                LOGGER.error(f"Failed to process batch message {msg_id}: {e}")
                failed += 1
                
        playlist_url = await create_filetolink_playlist(
            f"FileToLink batch ({processed} files)",
            playlist_items,
        )
        playlist_markup = None
        if playlist_url:
            buttons = ButtonMaker()
            buttons.url_button(
                "▶️ OPEN PLAYLIST",
                playlist_url,
                style=ButtonStyle.PRIMARY,
            )
            playlist_markup = buttons.build_menu(1)
        await edit_message(
            status_msg,
            f"<b>✦ BATCH COMPLETED</b>\n\n"
            f"<code>┌─ {'Processed':<9} : {processed}\n"
            f"└─ {'Failed':<9} : {failed}</code>",
            playlist_markup,
        )
    else:
        await process_media_message(client, message, message.reply_to_message)


STREAM_OFF = (
    "<b>✦ STREAMING IS DISABLED</b>\n"
    "<i>The bot owner turned FileToLink off in Module Settings.</i>"
)
_DB_NEEDED = (
    "<b>✦ DATABASE REQUIRED</b>\n"
    "<i>Expiring links, cover art, playlists, merged playback and link "
    "deletion need DATABASE_URL.</i>"
)


def _without_batch(parts):
    out = list(parts)
    if "-i" in out:
        at = out.index("-i")
        del out[at : at + 2]
    return out


def _batch_count(parts):
    if "-i" not in parts:
        return 1
    at = parts.index("-i")
    value = parts[at + 1] if at + 1 < len(parts) else ""
    return int(value) if value.isdigit() else None


def extras_usage():
    from bot.helper.telegram_helper.bot_commands import BotCommands

    cmd = f"/{BotCommands.FileToLinkCommand[0]}"
    return (
        "<b>✦ FILETOLINK</b>\n"
        f"╭─ <b>Reply</b> : <code>{cmd}</code> to a media file\n"
        f"├─ <b>Batch</b> : <code>{cmd} -i 10</code> in reply to the first file\n"
        f"├─ <b>Telegram Link</b> : <code>{cmd} [link]</code> or "
        f"<code>{cmd} [link]-[last id]</code>\n"
        f"├─ <b>Playlist</b> : <code>{cmd} -pl [name] [link range]</code>\n"
        f"├─ <b>Continuous Video</b> : <code>{cmd} -m [name] [link range]</code>\n"
        f"├─ <b>Cover Art</b> : <code>{cmd} -t [photo link] [link]</code>\n"
        f"├─ <b>Self Expiring</b> : <code>{cmd} -ttl 1d2h3m [link]</code>\n"
        f"╰─ <b>Delete</b> : <code>{cmd} [stream or playlist link] -d</code>\n\n"
        "<i>-m plays split parts back to back on one timeline. It is unrelated "
        "to -m in /mirror and /leech. Owner or sudo only for -d.</i>"
    )


def _card(title, note, rows):
    text = f"<b>✦ {title}</b>\n<i>{note}</i>\n\n"
    for index, (label, value) in enumerate(rows):
        edge = "╰─" if index == len(rows) - 1 else ("╭─" if index == 0 else "├─")
        text += f"{edge} <b>{label}</b> : <code>{escape(str(value))}</code>\n"
    return text.rstrip("\n")


async def _collect_sources(client, message, args, count, max_batch):
    if args["link"]:
        found, source = await get_tg_link_message(args["link"])
        if source == "user" and not Config.effective_bin_channel():
            raise ValueError(
                "Links from chats the bot cannot read need BIN_CHANNEL."
            )
        if isinstance(found, list):
            links = found[:max_batch]
            messages = []
            for link in links:
                try:
                    one, _ = await get_tg_link_message(link)
                    messages.append(one)
                except Exception as error:
                    LOGGER.warning(f"FileToLink skipped {link}: {error}")
            return messages, len(links)
        return [found], 1
    reply = message.reply_to_message
    if count == 1:
        return [reply], 1
    found = await client.get_messages(
        message.chat.id, list(range(reply.id, reply.id + count))
    )
    return list(found or []), count


async def _resolve_poster(spec):
    if not spec:
        return None
    if not is_telegram_link(spec):
        return {"url": spec}
    found, _ = await get_tg_link_message(spec)
    if isinstance(found, list) or not found or getattr(found, "empty", False):
        raise ValueError("The cover art link must point to one message.")
    if Config.effective_bin_channel():
        copied = await copy_to_bin(found)
        if copied:
            return {"chat_id": int(copied.chat.id), "message_id": int(copied.id)}
    return {"chat_id": int(found.chat.id), "message_id": int(found.id)}


async def _extras_links(client, message, args):
    if database.db is None:
        await send_message(message, _DB_NEEDED)
        return
    if not args["link"] and not message.reply_to_message:
        await send_message(message, extras_usage())
        return
    max_batch = max(1, int(Config.MAX_BATCH_FILES or 50))
    count = _batch_count((message.text or "").split()[1:])
    if count is None or not 1 <= count <= max_batch:
        await send_message(message, f"Batch count must be between 1 and {max_batch}.")
        return

    status = await send_message(message, "<i>◷ Generating links...</i>")
    try:
        sources, asked = await _collect_sources(client, message, args, count, max_batch)
        poster = await _resolve_poster(args["poster"])
    except Exception as error:
        LOGGER.error(f"FileToLink source resolution failed: {error}")
        await edit_message(
            status,
            f"<b>✦ COULD NOT READ THAT LINK</b>\n<i>{escape(str(error))}</i>",
        )
        return

    picked = [
        (msg, get_media(msg))
        for msg in sources
        if msg and not getattr(msg, "empty", False) and get_media(msg)
    ]
    if not picked:
        await edit_message(status, "<b>✦ NO MEDIA FOUND</b>\n<i>Nothing to link.</i>")
        return

    def name_of(item):
        return get_filename(item[0], item[1])

    merge = args["merge"] and len(picked) > 1
    is_split = False
    if merge:
        blocker = merge_blocker(picked, asked, lambda item: escape(name_of(item)))
        if blocker:
            await edit_message(status, blocker)
            return
        picked, is_split = order_parts(picked, name_of)

    ttl = args["ttl"]
    exp = int(time() + ttl) if ttl else None
    expires_in = get_readable_time(ttl) if ttl else ""
    minted = []
    for msg, media in picked:
        try:
            chat_id, message_id, _ = await prepare_stored_media(msg, expires_at=exp)
        except Exception as error:
            LOGGER.error(f"FileToLink failed for {getattr(msg, 'id', '?')}: {error}")
            continue
        token = _stream_token(chat_id, message_id, "")
        if exp or poster:
            if not await database.set_filetolink_link(token, exp=exp, poster=poster):
                continue
        else:
            await database.clear_filetolink_link(token)
        minted.append((token, name_of((msg, media)), media))
    if not minted:
        await edit_message(status, "<b>✦ LINK GENERATION FAILED</b>\n<i>Try again.</i>")
        return

    total = sum(getattr(media, "file_size", 0) or 0 for *_, media in minted)
    items = [{"token": token, "name": name} for token, name, _ in minted]
    buttons = ButtonMaker()
    rows = [("Size", get_readable_file_size(total)), ("Files", f"{len(minted)} of {asked}")]

    if merge and len(minted) > 1:
        durs = [int(getattr(media, "duration", 0) or 0) for *_, media in minted]
        trims = [0] * len(minted)
        if is_split:
            trims = split_trims([name for _, name, _ in minted]) or trims
        runtime = timeline(durs, trims)[1]
        title = args["name"] or merge_title(minted[0][1]) or "Merged Video"
        page = await create_filetolink_playlist(
            title, items, exp=exp, merged=True, durs=durs, trims=trims
        )
        if not page:
            await edit_message(status, "<b>✦ COULD NOT SAVE THE MERGED VIDEO</b>")
            return
        watch = page.replace("/playlist/", "/watch/", 1)
        rows = [("Name", title), *rows, ("Runtime", get_readable_time(runtime))]
        if expires_in:
            rows.append(("Expires In", expires_in))
        buttons.url_button("▶️ PLAY ALL", watch, style=ButtonStyle.PRIMARY)
        buttons.url_button("▤ PARTS", page)
        await edit_message(
            status,
            _card(
                "MERGED VIDEO READY",
                f"All {len(minted)} parts play as one continuous video.",
                rows,
            ),
            buttons.build_menu(2),
        )
        return

    if args["playlist"]:
        title = args["name"] or minted[0][1] or "Playlist"
        page = await create_filetolink_playlist(title, items, min_items=1, exp=exp)
        if not page:
            await edit_message(status, "<b>✦ COULD NOT SAVE THE PLAYLIST</b>")
            return
        rows = [("Name", title), *rows]
        if expires_in:
            rows.append(("Expires In", expires_in))
        buttons.url_button("▶️ OPEN PLAYLIST", page, style=ButtonStyle.PRIMARY)
        await edit_message(
            status,
            _card("PLAYLIST READY", "One page for every file.", rows),
            buttons.build_menu(1),
        )
        return

    for index, (token, name, media) in enumerate(minted, start=1):
        markup, stream_link, download_link = await generate_link_markup(
            0, 0, name, token
        )
        caption = build_caption(
            "YOUR LINKS ARE READY" if len(minted) == 1 else f"BATCH FILE {index}",
            name,
            get_readable_file_size(getattr(media, "file_size", 0) or 0),
            stream_link,
            download_link,
            expires_in,
        )
        if len(minted) == 1:
            await edit_message(status, caption, markup)
            return
        await send_message(message, caption, markup)
    page = await create_filetolink_playlist(
        f"FileToLink batch ({len(minted)} files)", items, exp=exp
    )
    if page:
        buttons.url_button("▶️ OPEN PLAYLIST", page, style=ButtonStyle.PRIMARY)
    if expires_in:
        rows.append(("Expires In", expires_in))
    await edit_message(
        status,
        _card("BATCH COMPLETED", "Every link is ready.", rows),
        buttons.build_menu(1) if page else None,
    )


async def _delete_link(message, args):
    if not await CustomFilters.sudo("", message):
        await send_message(
            message,
            "<b>✦ NOT ALLOWED</b>\n<i>Only the owner or a sudo user can delete links.</i>",
        )
        return
    if database.db is None:
        await send_message(message, _DB_NEEDED)
        return
    target = None
    for candidate in [*args["urls"], *args["name"].split()]:
        target = token_of(candidate)
        if target:
            break
    if not target:
        await send_message(message, extras_usage())
        return

    from bot.helper.ext_utils.go_bridge import forget_go_metadata

    listing = await database.get_filetolink_playlist(target)
    if listing and not listing.get("deleted"):
        await database.revoke_filetolink_playlist(target)
        for item in listing.get("items") or []:
            subject = verify_route_token(item.get("token"), get_web_secret(), "stream")
            if subject:
                await forget_go_metadata(*subject)
        kind = "MERGED VIDEO" if listing.get("merged") else "PLAYLIST"
        await send_message(
            message,
            _card(
                f"{kind} DELETED",
                "It and every link inside it no longer play.",
                [
                    ("Name", listing.get("name") or target),
                    ("Links Removed", len(listing.get("items") or [])),
                ],
            ),
        )
        await delete_links(message)
        return

    subject = verify_route_token(target, get_web_secret(), "stream")
    if subject is None:
        await send_message(
            message,
            _card("NOTHING FOUND", "No such link. It may already be deleted.", [("Link", target)]),
        )
        return
    await database.revoke_filetolink_link(target)
    await forget_go_metadata(*subject)
    await send_message(
        message,
        _card("LINK DELETED", "It will no longer play or download.", [("Link", target)]),
    )
    await delete_links(message)


def _is_automatic_media_candidate(message, *, require_user=False):
    """Reject media generated by Amaterasu or another bot.

    Handler filters provide the first boundary, while this check protects
    direct/internal handler calls and Telegram updates with unusual authorship.
    """
    if not message or getattr(message, "outgoing", False):
        return False

    user = getattr(message, "from_user", None)
    if require_user and user is None:
        return False
    if user and (
        getattr(user, "is_bot", False) or getattr(user, "is_self", False)
    ):
        return False
    return bool(get_media(message))


async def private_media_handler(client, message):
    from bot import user_data
    if not Config.BASE_URL or Config.DISABLE_STREAM:
        raise ContinuePropagation
    if not _is_automatic_media_candidate(message, require_user=True):
        raise ContinuePropagation

    user_id = message.from_user.id
    user_dict = user_data.get(user_id, {})
    if not user_dict.get("AUTO_FILETOLINK", False):
        raise ContinuePropagation

    await process_media_message(client, message, message)


def _blocked_channel_ids():
    blocked = set()
    for cid in str(Config.BANNED_CHANNELS or "").replace(",", " ").split():
        try:
            blocked.add(int(cid))
        except ValueError:
            continue
    return blocked


async def channel_media_handler(client, message):
    if not (
        Config.BASE_URL
        and not Config.DISABLE_STREAM
        and Config.CHANNEL
        and _is_automatic_media_candidate(message)
    ):
        raise ContinuePropagation
    bin_channel = Config.effective_bin_channel()
    if bin_channel and message.chat and message.chat.id == int(bin_channel):
        raise ContinuePropagation
    if message.chat and message.chat.id in _blocked_channel_ids():
        raise ContinuePropagation

    media = get_media(message)
    filename = get_filename(message, media)
    readable_size = get_readable_file_size(getattr(media, "file_size", 0) or 0)

    try:
        chat_id, message_id, stored_media = await prepare_stored_media(message)
        secure_hash = await _fresh_link(chat_id, message_id)
        markup, stream_link, download_link = await generate_link_markup(chat_id, message_id, filename, secure_hash)
        caption = build_caption("𝗖𝗵𝗮𝗻𝗻𝗲𝗹 𝗙𝗶𝗹𝗲 𝗥𝗲𝗮𝗱𝘆", filename, readable_size, stream_link, download_link)
        try:
            await message.edit_reply_markup(reply_markup=markup)
        except Exception:
            await send_message(message, caption, markup)
    except Exception as e:
        LOGGER.error(f"Error in channel FileToLink processing: {e}")
