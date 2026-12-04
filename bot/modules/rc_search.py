"""Rclone library search and management.

A global cached ``rclone lsjson`` index of
``RCLONE_REMOTE`` with size/type/date filters, pagination, ``rclone about``
storage info and sudo-confirmed deletion. Blocking rclone calls run in the
bot thread pool so the event loop never freezes.
"""

import json
import re
import subprocess
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from html import escape
from pathlib import Path
from threading import Lock
from urllib.parse import quote, urljoin
from uuid import uuid4

from rapidfuzz import fuzz

from .. import LOGGER, sudo_users
from ..core.config_manager import BinConfig, Config
from ..helper.ext_utils.bot_utils import new_task, sync_to_async
from ..helper.telegram_helper.button_build import ButtonMaker
from ..helper.telegram_helper.filters import CustomFilters
from ..helper.telegram_helper.message_utils import (
    delete_message,
    edit_message,
    send_message,
)

RESULTS_PER_PAGE = 4
INDEX_TTL = 600  # Refresh every 10 minutes
SEARCH_CACHE_LIMIT = 50

# Store search results temporarily
search_cache = {}
# Store last 10 searches per user
search_history = {}
# Store pending deletions (key -> request)
pending_deletions = {}

# ---------------- Auto Index Refresh Cache ---------------- #
global_file_index = []
global_index_timestamp = None
_index_lock = Lock()
_storage_cache = {"value": None, "time": None}


# ---------------- Helper Functions ---------------- #
def _remote():
    return Config.RCLONE_REMOTE or ""


def _base_path():
    return (Config.REMOTE_BASE_PATH or "").strip("/")


def run_rclone_command(cmd, description="rclone command"):
    """Run rclone command with logging and error handling (blocking)."""
    LOGGER.info(f"Running: {' '.join(cmd)}")
    try:
        result = subprocess.check_output(cmd, stderr=subprocess.STDOUT).decode()
        LOGGER.info(f"{description} succeeded.")
        return result
    except subprocess.CalledProcessError as e:
        LOGGER.error(
            f"{description} failed with code {e.returncode}: {e.output.decode(errors='ignore')}"
        )
    except Exception as e:
        LOGGER.error(f"{description} unexpected error: {e}")
    return None


def refresh_global_index(force=False):
    """Return the cached remote index, refreshing it after INDEX_TTL or when forced."""
    global global_file_index, global_index_timestamp

    with _index_lock:
        now = datetime.now()
        if (
            not force
            and global_index_timestamp
            and (now - global_index_timestamp).total_seconds() < INDEX_TTL
        ):
            return global_file_index

        result = run_rclone_command(
            [
                BinConfig.RCLONE_NAME,
                "--config",
                "rclone.conf",
                "lsjson",
                _remote(),
                "--fast-list",
                "--recursive",
            ],
            description="Refreshing global index",
        )
        if result:
            try:
                global_file_index = json.loads(result)
                global_index_timestamp = now
                get_folder_size.cache_clear()
                LOGGER.info(
                    f"Global index refreshed with {len(global_file_index)} files."
                )
                return global_file_index
            except Exception as e:
                LOGGER.error(f"Failed to parse global index JSON: {e}")

        return global_file_index or None


def search_files():
    """Return file list from global cache. Auto refreshes every INDEX_TTL seconds."""
    return refresh_global_index()


def parse_size(size_str):
    """Convert size string like '1GB', '500MB' to bytes."""
    size_str = size_str.upper().strip()
    units = {"B": 1, "KB": 1024, "MB": 1024**2, "GB": 1024**3, "TB": 1024**4}
    match = re.match(r"^([\d.]+)\s*(B|KB|MB|GB|TB)$", size_str)
    if not match:
        return None
    try:
        return int(float(match.group(1)) * units[match.group(2)])
    except ValueError:
        return None


def format_size(size_bytes):
    """Convert size to human-readable format."""
    if size_bytes <= 0:
        return "-1.00B"
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if size_bytes < 1024:
            return f"{size_bytes:.2f}{unit}"
        size_bytes /= 1024
    return f"{size_bytes:.2f}PB"


def normalize(text):
    """Normalize filenames and queries."""
    return re.sub(r"[._-]", " ", text).lower()


def highlight_match(text, query):
    """HTML-escape text and bold the words that match the query."""
    words = [re.escape(w) for w in normalize(query).split() if len(w) >= 2]
    if not words:
        return escape(text)
    pattern = re.compile("|".join(words), re.IGNORECASE)
    out, last = [], 0
    for m in pattern.finditer(text):
        out.append(escape(text[last : m.start()]))
        out.append(f"<b>{escape(m.group(0))}</b>")
        last = m.end()
    out.append(escape(text[last:]))
    return "".join(out)


def match_file(query, filename, threshold=85):
    """
    Strict matching:
    1. Substring match (full query in filename)
    2. OR strong fuzzy match using token_sort_ratio for every query word
    Prevents partial word false matches (e.g., "forza" won't match "formant").
    """
    query_norm = normalize(query)
    filename_norm = normalize(filename)
    if query_norm in filename_norm:
        return True
    for word in query_norm.split():
        if fuzz.token_sort_ratio(word, filename_norm) < threshold:
            return False
    return True


def parse_date_filter(date_str):
    """Parse date string like '7d', '2w', '3m', '1y' and return an aware datetime."""
    match = re.match(r"^(\d+)(d|w|m|y)$", date_str.lower().strip())
    if not match:
        return None
    value = int(match.group(1))
    days = {"d": 1, "w": 7, "m": 30, "y": 365}[match.group(2)]  # m/y approximate
    # Aware so it compares with rclone's UTC ModTime instead of raising.
    return datetime.now(UTC) - timedelta(days=value * days)


def parse_search_args(args):
    """
    Parse search arguments and extract filters.
    Returns: (query, file_type, min_size, max_size, date_filter)

    Examples:
        movie --type mkv --min 1GB --max 10GB
        document --date 7d
    """
    query_parts = []
    file_type = min_size = max_size = date_filter = None
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--type" and i + 1 < len(args):
            file_type = args[i + 1].lower().lstrip(".")
            i += 2
        elif arg == "--min" and i + 1 < len(args):
            min_size = parse_size(args[i + 1])
            i += 2
        elif arg == "--max" and i + 1 < len(args):
            max_size = parse_size(args[i + 1])
            i += 2
        elif arg == "--date" and i + 1 < len(args):
            date_filter = parse_date_filter(args[i + 1])
            i += 2
        else:
            query_parts.append(arg)
            i += 1
    return " ".join(query_parts), file_type, min_size, max_size, date_filter


def _mod_time(f):
    try:
        mod_time = datetime.fromisoformat(f.get("ModTime", "").replace("Z", "+00:00"))
    except Exception:
        return None
    return mod_time if mod_time.tzinfo else mod_time.replace(tzinfo=UTC)


def apply_filters(
    files, query, file_type=None, min_size=None, max_size=None, date_filter=None
):
    """Apply all filters to file list."""
    matched_files = []
    for f in files:
        is_dir = f.get("IsDir", False)
        if query and not match_file(query, f["Name"]):
            continue
        if file_type:
            # When a type filter is used, ignore directories
            if is_dir:
                continue
            if Path(f["Name"]).suffix.lower().lstrip(".") != file_type:
                continue
        if not is_dir:
            file_size = f.get("Size", 0)
            if min_size is not None and file_size < min_size:
                continue
            if max_size is not None and file_size > max_size:
                continue
        if date_filter:
            mod_time = _mod_time(f)
            if mod_time and mod_time < date_filter:
                continue
        matched_files.append(f)
    return matched_files


def is_valid_query(query):
    """Validate the search query."""
    query = query.strip()
    if not query or not any(c.isalnum() for c in query):
        return False
    return query not in ["*", "?", ".", ".."]


@lru_cache(maxsize=500)
def get_folder_size(path):
    """
    Returns (bytes, file_count) for a folder.
    Calculated from the cached index first, falls back to `rclone size` (blocking).
    """
    norm_path = path.strip("/").lower()
    if global_file_index:
        total_bytes = file_count = 0
        prefix = f"{norm_path}/"
        for item in global_file_index:
            item_path = item.get("Path", "").strip("/").lower()
            if item_path.startswith(prefix) and not item.get("IsDir", False):
                total_bytes += item.get("Size", 0)
                file_count += 1
        if file_count:
            return total_bytes, file_count

    try:
        remote = _remote().split(":", 1)[0] + ":"
        parts = [p.strip("/") for p in [_base_path(), path] if p and p.strip("/")]
        result = run_rclone_command(
            [
                BinConfig.RCLONE_NAME,
                "--config",
                "rclone.conf",
                "size",
                f"{remote}{'/'.join(parts)}",
                "--json",
            ],
            description=f"Getting folder size for {path}",
        )
        if result:
            data = json.loads(result)
            return data.get("bytes", 0), data.get("count", 0)
    except Exception as e:
        LOGGER.error(f"Error parsing folder size for {path}: {e}")
    return 0, 0


def _strip_base(path):
    base = _base_path()
    if base and path.startswith(f"{base}/"):
        return path[len(base) + 1 :]
    return path


def page_bounds(total_results, page):
    """Return (start, end, total_pages) for a 0-based page."""
    total_pages = max(1, (total_results + RESULTS_PER_PAGE - 1) // RESULTS_PER_PAGE)
    page = max(0, min(page, total_pages - 1))
    start = page * RESULTS_PER_PAGE
    return start, min(start + RESULTS_PER_PAGE, total_results), total_pages


def create_result_text(matched_files, page, query, filters_applied, highlight=True):
    """Create text for a specific page of results (may call rclone, blocking)."""
    total_results = len(matched_files)
    start_idx, end_idx, total_pages = page_bounds(total_results, page)

    reply = (
        "<b>✦ RCLONE SEARCH</b>\n"
        f"<b>Query</b> : <code>{escape(query)}</code>\n"
    )
    if filters_applied:
        reply += f"<b>Filters</b> : {escape(', '.join(filters_applied))}\n"
    reply += (
        f"<b>Total</b> : {total_results} | "
        f"<b>Page</b> : {start_idx // RESULTS_PER_PAGE + 1}/{total_pages}\n\n"
    )

    serve_url = Config.RCLONE_SERVE_URL
    for i in range(start_idx, end_idx):
        f = matched_files[i]
        name = highlight_match(f["Name"], query if highlight else "")
        path = _strip_base(f["Path"])
        if f.get("IsDir", False):
            bytes_size, file_count = get_folder_size(path)
            size = f"{file_count} files | {format_size(bytes_size)}"
        else:
            size = format_size(f.get("Size", -1))
        icon = "📁" if f.get("IsDir", False) else "📄"
        reply += f"<b>{i + 1}.</b> {icon} {name}\n<b>Size</b> : {size}\n"
        if serve_url:
            public_link = urljoin(
                serve_url + "/", quote(f"{_base_path()}/{path}".lstrip("/"))
            )
            reply += f'<a href="{escape(public_link)}">🔗 Open Link</a>\n'
        reply += "\n"
    return reply, total_pages


def get_rclone_storage():
    """Returns (used, free, total) in bytes using `rclone about` (blocking, cached)."""
    cached, stamp = _storage_cache["value"], _storage_cache["time"]
    if cached and stamp and (datetime.now() - stamp).total_seconds() < INDEX_TTL:
        return cached
    try:
        result = run_rclone_command(
            [
                BinConfig.RCLONE_NAME,
                "--config",
                "rclone.conf",
                "about",
                _remote(),
                "--json",
            ],
            description="Getting rclone storage",
        )
        if not result:
            return None
        data = json.loads(result)
        value = (data.get("used", 0), data.get("free", 0), data.get("total", 0))
        _storage_cache.update(value=value, time=datetime.now())
        return value
    except Exception as e:
        LOGGER.error(f"rclone storage error: {e}")
        return None


def create_pagination_buttons(page, total_pages, user_id, cache_key):
    buttons = ButtonMaker()
    if page > 0:
        buttons.data_button("Previous", f"rcpage {user_id} {page - 1} {cache_key}")
    if page < total_pages - 1:
        buttons.data_button("Next", f"rcpage {user_id} {page + 1} {cache_key}")
    buttons.data_button("Close", f"rcpage {user_id} close {cache_key}", "footer")
    return buttons.build_menu(2)


def _cache_results(key, entry):
    search_cache.pop(key, None)
    search_cache[key] = entry
    while len(search_cache) > SEARCH_CACHE_LIMIT:
        search_cache.pop(next(iter(search_cache)))


async def _remote_missing(message, status_msg=None):
    if _remote():
        return False
    text = (
        "<b>✦ RCLONE LIBRARY</b>\n"
        "<i>RCLONE_REMOTE is not configured. Set it in bot settings first.</i>"
    )
    if status_msg:
        await edit_message(status_msg, text)
    else:
        await send_message(message, text)
    return True


async def run_rclone_search(status_msg, args, user_id, cmd_message=None):
    """Search the cached index and render the first page into ``status_msg``."""
    if await _remote_missing(None, status_msg):
        return
    query, file_type, min_size, max_size, date_filter = parse_search_args(args)
    usage = "Usage: <code>/list &lt;query&gt; [--type mkv] [--min 1GB] [--max 10GB] [--date 7d]</code>"

    if query and not is_valid_query(query):
        await edit_message(
            status_msg,
            "<b>✦ INVALID COMMAND</b>\n"
            f"{usage}\n\n"
            "<i>Please provide a valid search query with alphanumeric characters.</i>",
        )
        return
    if not any((query, file_type, min_size, max_size, date_filter)):
        await edit_message(
            status_msg,
            "<b>✦ INVALID COMMAND</b>\n"
            f"{usage}\n\n"
            "<i>Please provide at least a search query or filter.</i>",
        )
        return

    filters_applied = []
    if file_type:
        filters_applied.append(f"Type: {file_type}")
    if min_size:
        filters_applied.append(f"Min: {format_size(min_size)}")
    if max_size:
        filters_applied.append(f"Max: {format_size(max_size)}")
    if date_filter:
        filters_applied.append(f"Modified after: {date_filter.strftime('%Y-%m-%d')}")

    search_text = f"<b>Searching for</b> : <code>{escape(query or 'all files')}</code>"
    if filters_applied:
        search_text += f"\n<b>Filters</b> : {escape(', '.join(filters_applied))}"
    await edit_message(status_msg, search_text + " ...")

    files = await sync_to_async(search_files)
    matched_files = (
        apply_filters(files, query, file_type, min_size, max_size, date_filter)
        if files
        else []
    )
    if not matched_files:
        await edit_message(
            status_msg,
            "<b>✦ NO RESULTS FOUND</b>\n"
            f"<i>Query</i> : <code>{escape(query or 'your search')}</code>\n\n"
            "<i>Try adjusting your filters or search query.</i>",
        )
        return

    if query:
        old = search_history.get(user_id, [])
        search_history[user_id] = ([query] + [q for q in old if q != query])[:10]

    cache_key = uuid4().hex[:8]
    _cache_results(
        cache_key,
        {
            "files": matched_files,
            "query": query or "all files",
            "filters": filters_applied,
            "cmd": cmd_message,
            "highlight": True,
        },
    )
    reply, total_pages = await sync_to_async(
        create_result_text, matched_files, 0, query or "all files", filters_applied
    )
    await edit_message(
        status_msg,
        reply,
        create_pagination_buttons(0, total_pages, user_id, cache_key),
    )


@new_task
async def rcrefreshindex_command(_, message):
    if await _remote_missing(message):
        return
    status = await send_message(message, "<i>Forcing global index refresh...</i>")
    files = await sync_to_async(refresh_global_index, True)
    if not files:
        await edit_message(status, "<b>✦ INDEX REFRESH FAILED</b>")
        return
    await edit_message(
        status,
        "<b>✦ INDEX REFRESHED</b>\n"
        f"<b>Total files indexed</b> : <code>{len(files)}</code>",
    )


@new_task
async def recent_searches(_, message):
    history = search_history.get(message.from_user.id, [])
    if not history:
        await send_message(
            message,
            "<b>✦ NO RECENT SEARCHES</b>\n"
            "<i>Start searching using</i> <code>/list &lt;keyword&gt;</code>.",
        )
        return
    formatted = "\n".join(
        f"<b>{i + 1}.</b> <code>{escape(q)}</code>" for i, q in enumerate(history)
    )
    await send_message(
        message,
        f"<b>✦ RECENT SEARCHES</b>\n<i>Last {len(history)}</i>\n\n{formatted}",
    )


@new_task
async def latest_uploads(_, message):
    """Show latest uploaded/modified files with pagination."""
    if await _remote_missing(message):
        return
    user_id = message.from_user.id
    fetching_msg = await send_message(message, "<i>Fetching latest uploads...</i>")

    files = await sync_to_async(search_files)
    if not files:
        await edit_message(fetching_msg, "<b>✦ UNABLE TO FETCH FILES FROM REMOTE</b>")
        return

    oldest = datetime.min.replace(tzinfo=UTC)
    file_list = sorted(
        (f for f in files if not f.get("IsDir", False)),
        key=lambda f: _mod_time(f) or oldest,
        reverse=True,
    )
    if not file_list:
        await edit_message(fetching_msg, "<b>✦ NO FILES FOUND IN REMOTE</b>")
        return

    cache_key = f"latest{user_id}"
    _cache_results(
        cache_key,
        {
            "files": file_list,
            "query": "Latest Uploads",
            "filters": [],
            "cmd": message,
            "highlight": False,
        },
    )
    reply, total_pages = await sync_to_async(
        create_result_text, file_list, 0, "Latest Uploads", [], False
    )
    await edit_message(
        fetching_msg,
        reply,
        create_pagination_buttons(0, total_pages, user_id, cache_key),
    )


@new_task
async def rclstorage_command(_, message):
    if await _remote_missing(message):
        return
    status_msg = await send_message(message, "<i>Fetching rclone storage info...</i>")
    storage = await sync_to_async(get_rclone_storage)
    if not storage:
        await edit_message(
            status_msg,
            "<b>✦ UNABLE TO FETCH STORAGE INFORMATION</b>\n"
            "<i>This remote may not support</i> <code>rclone about</code>.",
        )
        return

    used, free, total = storage
    percent = (used / total * 100) if total else 0
    bar_len = 12
    filled = int(bar_len * percent / 100)
    bar = "█" * filled + "░" * (bar_len - filled)
    await edit_message(
        status_msg,
        "<b>✦ RCLONE STORAGE</b>\n"
        f"<b>Used</b> : {format_size(used)}\n"
        f"<b>Free</b> : {format_size(free)}\n"
        f"<b>Total</b> : {format_size(total)}\n\n"
        f"<b>Usage</b> : <code>{bar}</code> <b>{percent:.2f}%</b>",
    )


@new_task
async def rcldelete_command(_, message):
    if await _remote_missing(message):
        return
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await send_message(
            message,
            "<b>✦ RCLONE DELETE</b>\n"
            "Usage: <code>/rcldelete &lt;name&gt;</code>\n"
            "Example: <code>/rcldelete foldername</code>",
        )
        return
    target_query = parts[1].strip()
    searching_msg = await send_message(
        message, f"<i>Searching for</i> <code>{escape(target_query)}</code> ..."
    )

    files = await sync_to_async(search_files)
    if not files:
        await edit_message(searching_msg, "<b>✦ CANNOT FETCH REMOTE INDEX</b>")
        return

    matched = [f for f in files if match_file(target_query, Path(f["Path"]).name)]
    if not matched:
        await edit_message(
            searching_msg,
            "<b>✦ NO RESULTS FOUND</b>\n"
            f"<i>No files/folders match</i> <code>{escape(target_query)}</code>.",
        )
        return

    folders = sum(1 for f in matched if f.get("IsDir", False))
    user = message.from_user
    requester = f"@{user.username}" if user.username else str(user.id)
    approvers = {Config.OWNER_ID, *sudo_users} - {0}
    mentions = " ".join(f'<a href="tg://user?id={uid}">{uid}</a>' for uid in approvers)

    key = uuid4().hex[:16]
    pending_deletions[key] = {
        "requester_id": user.id,
        "requester": requester,
        "matches": matched,
        "cmd": message,
    }
    buttons = ButtonMaker()
    buttons.data_button("✓ CONFIRM", f"rcdel confirm {key}")
    buttons.data_button("Cancel", f"rcdel cancel {key}")
    await edit_message(
        searching_msg,
        "<b>✦ RCLONE DELETE REQUEST</b>\n"
        f"<b>Requested by</b> : {escape(requester)}\n"
        f"<b>Target</b> : <code>{escape(target_query)}</code>\n"
        f"<b>Folders</b> : {folders} | <b>Files</b> : {len(matched) - folders} | "
        f"<b>Total</b> : {len(matched)}\n\n"
        "<i>Owner or sudo users, please confirm deletion below.</i>\n"
        f"{mentions}",
        buttons.build_menu(2),
    )


def _delete_matches(matches):
    """Purge folders first, then delete files not inside a purged folder (blocking)."""
    remote = _remote()
    deleted_folders = set()
    deleted_files = skipped_files = 0
    for f in matches:
        if not f.get("IsDir"):
            continue
        if (
            run_rclone_command(
                [BinConfig.RCLONE_NAME, "--config", "rclone.conf", "purge", f"{remote}{f['Path']}"],
                description="Rclone purge folder",
            )
            is not None
        ):
            deleted_folders.add(f["Path"])
    for f in matches:
        if f.get("IsDir"):
            continue
        file_path = f["Path"]
        if any(file_path.startswith(folder + "/") for folder in deleted_folders):
            skipped_files += 1
            continue
        if (
            run_rclone_command(
                [BinConfig.RCLONE_NAME, "--config", "rclone.conf", "delete", f"{remote}{file_path}"],
                description="Rclone delete file",
            )
            is not None
        ):
            deleted_files += 1
    refresh_global_index(force=True)
    return len(deleted_folders), deleted_files, skipped_files


@new_task
async def rcl_delete_callback(_, query):
    _, action, key = query.data.split(maxsplit=2)
    request = pending_deletions.get(key)
    if request is None:
        await query.answer("This delete request has expired.", show_alert=True)
        return
    is_sudo = await CustomFilters.sudo("", query)

    if action == "cancel":
        if not is_sudo and query.from_user.id != request["requester_id"]:
            await query.answer("Not Yours!", show_alert=True)
            return
        pending_deletions.pop(key, None)
        await query.answer("Canceled")
        await edit_message(query.message, "<b>✦ DELETION CANCELED</b>")
        return

    # Only owner/sudo users can confirm deletion
    if not is_sudo:
        await query.answer("Only owner or sudo users can confirm deletion.", show_alert=True)
        return
    pending_deletions.pop(key, None)
    await query.answer()
    await edit_message(query.message, "<i>Deleting... Please wait...</i>")
    await delete_message(request["cmd"])
    folders, files, skipped = await sync_to_async(_delete_matches, request["matches"])
    await edit_message(
        query.message,
        "<b>✦ DELETION COMPLETED</b>\n"
        f"<b>Deleted folders</b> : {folders}\n"
        f"<b>Deleted files</b> : {files}\n"
        f"<b>Skipped files</b> : {skipped}\n\n"
        f"<i>Requested by {escape(request['requester'])}</i>",
    )


@new_task
async def rcl_pagination_callback(_, query):
    data = query.data.split()
    if len(data) < 4:
        await query.answer("Invalid pagination request", show_alert=True)
        return
    user_id, action, cache_key = int(data[1]), data[2], data[3]
    if query.from_user.id != user_id:
        await query.answer("This is not your search!", show_alert=True)
        return

    if action == "close":
        await query.answer("Closed")
        entry = search_cache.pop(cache_key, None)
        await delete_message(query.message, entry and entry.get("cmd"))
        return

    entry = search_cache.get(cache_key)
    if entry is None:
        await query.answer("Search expired. Please search again.", show_alert=True)
        return
    page = int(action)
    reply, total_pages = await sync_to_async(
        create_result_text,
        entry["files"],
        page,
        entry["query"],
        entry["filters"],
        entry["highlight"],
    )
    await query.answer(f"Page {page + 1}/{total_pages}")
    await edit_message(
        query.message,
        reply,
        create_pagination_buttons(page, total_pages, user_id, cache_key),
    )
