from asyncio import Event, Semaphore, gather
from html import escape
from time import time
from urllib.parse import quote, urljoin

from ... import (
    LOGGER,
    bot_cache,
    non_queued_dl,
    non_queued_up,
    queue_dict_lock,
    queued_dl,
    queued_up,
    task_dict,
    user_data,
)
from ...core.config_manager import BinConfig, Config
from ..mirror_leech_utils.gdrive_utils.search import GoogleDriveSearch
from ..telegram_helper.filters import CustomFilters
from ..telegram_helper.button_build import ButtonMaker
from ..telegram_helper.tg_utils import check_botpm, forcesub, verify_token
from .bot_utils import get_telegraph_list, sync_to_async, safe_int
from .files_utils import get_base_name, check_storage_threshold
from .links_utils import is_gdrive_id, is_rclone_path
from .status_utils import get_readable_time, get_readable_file_size, get_specific_tasks

# Phase 3.5 — upload parallelism semaphore. Limits concurrent uploads
# to Config.UPLOAD_PARALLELISM (default 3). Downloads proceed at their
# own pace; the download→upload handoff acquires this semaphore.
_upload_semaphore = None


def get_upload_semaphore():
    """Return the upload semaphore, creating it lazily on first use.
    Reads Config.UPLOAD_PARALLELISM at creation time — operators who
    change this config must restart the bot for it to take effect."""
    global _upload_semaphore
    if _upload_semaphore is None:
        limit = max(1, int(getattr(Config, "UPLOAD_PARALLELISM", 3) or 3))
        _upload_semaphore = Semaphore(limit)
        LOGGER.info(f"Upload parallelism: {limit} concurrent uploads")
    return _upload_semaphore


async def stop_duplicate_check(listener):
    if getattr(listener, "skip_stop_duplicate", False):
        return False, None
    if (
        isinstance(listener.up_dest, int)
        or listener.is_leech
        or listener.select
        or not listener.stop_duplicate
        or listener.same_dir
    ):
        return False, None

    min_size = (
        listener.user_dict.get("STOP_DUPLICATE_MIN_SIZE")
        or (
            "STOP_DUPLICATE_MIN_SIZE" not in listener.user_dict
            and Config.STOP_DUPLICATE_MIN_SIZE
        )
        or 0
    )
    if min_size and getattr(listener, "size", 0):
        min_size_bytes = min_size * 1024 * 1024
        if listener.size < min_size_bytes:
            LOGGER.info(
                f"Skipping stop duplicate check for '{listener.name}' because file size ({get_readable_file_size(listener.size)}) is less than minimum limit ({min_size}MB)"
            )
            return False, None

    name = listener.name

    if listener.compress:
        name = f"{name}.zip"
    elif listener.extract:
        try:
            name = get_base_name(name)
        except Exception:
            name = None

    if not name:
        return False, None

    if is_gdrive_id(listener.up_dest):
        if listener.up_dest.startswith("mtp:"):
            return False, None
        LOGGER.info(f"Checking File/Folder if already in Drive: {name}")
        telegraph_content, contents_no = await sync_to_async(
            GoogleDriveSearch(stop_dup=True, no_multi=listener.is_clone).drive_list,
            name,
            listener.up_dest,
            listener.user_id,
        )
        if telegraph_content:
            msg = f"File/Folder is already available in Drive.\nHere are {contents_no} list results:"
            button = await get_telegraph_list(telegraph_content)
            return msg, button

    # "mega:" and hoster/YouTube dests also match the rclone path regex
    elif (
        is_rclone_path(listener.up_dest)
        and listener.up_dest != "mega:"
        and not getattr(listener, "is_uphoster", False)
        and not getattr(listener, "is_yt", False)
    ):
        LOGGER.info(f"Checking File/Folder if already in Rclone Dest: {name}")
        msg, button = await _rclone_stop_duplicate_check(name)
        if msg:
            return msg, button

    return False, None


async def _rclone_stop_duplicate_check(name):
    """Look for an exact (case-insensitive) name match in rc_search's cached
    global index of RCLONE_REMOTE and return /list-style inline results."""
    from ...modules.rc_search import _base_path, _remote, format_size, search_files
    from .bot_utils import cmd_exec

    remote = _remote()
    # rc_search indexes RCLONE_REMOTE only; without it lsjson would list the cwd
    if not remote:
        return False, None

    files = await sync_to_async(search_files)
    if not files:
        return False, None

    matched = [f for f in files if f["Name"].lower() == name.lower()]
    if not matched:
        return False, None

    msg = "File/Folder is already available in Rclone Destination.\n"
    msg += f"┠ <b>Duplicates Found:</b> {len(matched)}"

    serve_url = Config.RCLONE_SERVE_URL
    base = _base_path()
    for i, f in enumerate(matched[:10], 1):
        is_dir = f.get("IsDir", False)
        path = f["Path"]
        size = "Folder" if is_dir else format_size(f.get("Size", 0))

        msg += f"\n┠ <b>{i}.</b> {escape(f['Name'])}\n"
        msg += f"┠ <b>Size:</b> {size}"

        links = []
        if serve_url:
            url_path = path
            if base and url_path.startswith(f"{base}/"):
                url_path = url_path[len(base) + 1 :]
            url_path = quote(f"{base}/{url_path}".lstrip("/"))
            remote_name = remote.split(":", 1)[0] if ":" in remote else ""
            if Config.RCLONE_USE_REMOTE_PREFIX and remote_name:
                url_path = f"{quote(remote_name)}/{url_path}"
            public_link = urljoin(serve_url + "/", url_path)
            if is_dir:
                public_link += "/"
            links.append(f'<a href="{escape(public_link)}">Rclone Link</a>')

        # Native cloud link via `rclone link` (best effort)
        try:
            res, _, code = await cmd_exec(
                [
                    BinConfig.RCLONE_NAME,
                    "link",
                    "--config",
                    "rclone.conf",
                    f"{remote}{path}",
                ]
            )
            if code == 0 and res.strip():
                links.append(f'<a href="{escape(res.strip())}">Cloud Link</a>')
        except Exception as e:
            LOGGER.debug(f"rclone link failed for {path}: {e}")

        if links:
            msg += f"\n┠ <b>Links:</b> {' | '.join(links)}"

    if len(matched) > 10:
        msg += f"\n┠ ... and {len(matched) - 10} more."

    return msg, None


async def check_running_tasks(listener, state="dl"):
    all_limit = safe_int(Config.QUEUE_ALL)
    state_limit = (
        safe_int(Config.QUEUE_DOWNLOAD)
        if state == "dl"
        else safe_int(Config.QUEUE_UPLOAD)
    )
    event = None
    is_over_limit = False
    async with queue_dict_lock:
        # A retry or fallback (aria2 -> yt-dlp, aria2 error callback) re-enters
        # here while still holding its slot; counting it against itself would
        # queue the task behind its own slot forever.
        if (state == "dl" and listener.mid in non_queued_dl) or (
            state == "up" and listener.mid in non_queued_up
        ):
            return False, None
        if state == "up" and listener.mid in non_queued_dl:
            non_queued_dl.remove(listener.mid)
        if (
            (all_limit or state_limit)
            and not listener.force_run
            and not (listener.force_upload and state == "up")
            and not (listener.force_download and state == "dl")
        ):
            dl_count = len(non_queued_dl)
            up_count = len(non_queued_up)
            t_count = dl_count if state == "dl" else up_count
            is_over_limit = (
                all_limit
                and dl_count + up_count >= all_limit
                and (not state_limit or t_count >= state_limit)
            ) or (state_limit and t_count >= state_limit)
            if is_over_limit:
                event = Event()
                if state == "dl":
                    queued_dl[listener.mid] = event
                else:
                    queued_up[listener.mid] = event
        if not is_over_limit:
            if state == "up":
                non_queued_up.add(listener.mid)
            else:
                non_queued_dl.add(listener.mid)

    return is_over_limit, event


async def start_dl_from_queued(mid: int):
    queued_dl[mid].set()
    del queued_dl[mid]
    non_queued_dl.add(mid)


async def start_up_from_queued(mid: int):
    queued_up[mid].set()
    del queued_up[mid]
    non_queued_up.add(mid)


async def start_from_queued():
    if all_limit := safe_int(Config.QUEUE_ALL):
        dl_limit = safe_int(Config.QUEUE_DOWNLOAD)
        up_limit = safe_int(Config.QUEUE_UPLOAD)
        async with queue_dict_lock:
            dl = len(non_queued_dl)
            up = len(non_queued_up)
            all_ = dl + up
            if all_ < all_limit:
                f_tasks = all_limit - all_
                if queued_up and (not up_limit or up < up_limit):
                    for index, mid in enumerate(list(queued_up.keys()), start=1):
                        await start_up_from_queued(mid)
                        f_tasks -= 1
                        if f_tasks == 0 or (up_limit and index >= up_limit - up):
                            break
                if queued_dl and (not dl_limit or dl < dl_limit) and f_tasks != 0:
                    # Phase 3.4 — sort queued downloads by priority (DESC)
                    # then by insertion order (ASC = FIFO for same priority).
                    # task_dict[mid] holds the status object; .listener holds
                    # the TaskConfig with .priority attribute.
                    sorted_mids = _sort_queue_by_priority(queued_dl)
                    for index, mid in enumerate(sorted_mids, start=1):
                        await start_dl_from_queued(mid)
                        if (dl_limit and index >= dl_limit - dl) or index == f_tasks:
                            break
        return

    if up_limit := safe_int(Config.QUEUE_UPLOAD):
        async with queue_dict_lock:
            up = len(non_queued_up)
            if queued_up and up < up_limit:
                f_tasks = up_limit - up
                # Phase 3.4 — sort upload queue by priority too
                sorted_mids = _sort_queue_by_priority(queued_up)
                for index, mid in enumerate(sorted_mids, start=1):
                    await start_up_from_queued(mid)
                    if index == f_tasks:
                        break
    else:
        async with queue_dict_lock:
            if queued_up:
                # Phase 3.4 — sort by priority even when unlimited
                sorted_mids = _sort_queue_by_priority(queued_up)
                for mid in sorted_mids:
                    await start_up_from_queued(mid)

    if dl_limit := safe_int(Config.QUEUE_DOWNLOAD):
        async with queue_dict_lock:
            dl = len(non_queued_dl)
            if queued_dl and dl < dl_limit:
                f_tasks = dl_limit - dl
                # Phase 3.4 — sort by priority
                sorted_mids = _sort_queue_by_priority(queued_dl)
                for index, mid in enumerate(sorted_mids, start=1):
                    await start_dl_from_queued(mid)
                    if index == f_tasks:
                        break
    else:
        async with queue_dict_lock:
            if queued_dl:
                # Phase 3.4 — sort by priority even when unlimited
                sorted_mids = _sort_queue_by_priority(queued_dl)
                for mid in sorted_mids:
                    await start_dl_from_queued(mid)


def _sort_queue_by_priority(queue_dict):
    """Phase 3.4 — Sort a queue dict's keys by priority (DESC) then
    insertion order (ASC = FIFO for same priority).

    queue_dict is {mid: event} — insertion-ordered in Python 3.7+.
    We look up each mid in task_dict to get the listener.priority.
    Mids not in task_dict get priority 0 (default).
    """
    try:
        def priority_of(mid):
            status = task_dict.get(mid)
            if status is None:
                return 0
            listener = getattr(status, "listener", None)
            if listener is None:
                return 0
            return getattr(listener, "priority", 0) or 0
        # Sort by (-priority, insertion_order) — Python's sort is stable,
        # so same-priority items keep insertion order.
        return sorted(list(queue_dict.keys()), key=lambda m: -priority_of(m))
    except Exception:
        # Fallback to insertion order on any error
        return list(queue_dict.keys())


async def limit_checker(listener, yt_playlist=0):
    LOGGER.info("Checking Size Limit...")
    if await CustomFilters.sudo("", listener.message):
        LOGGER.info("SUDO User. Skipping Size Limit...")
        return

    size = listener.size

    async def recurr_limits(limits, first_match_only=False):
        # first_match_only: the source-type list picks the single limit that
        # applies to this download (DIRECT_LIMIT is the catch-all), so stop at
        # the first configured one. Other lists check every configured limit.
        limit_exceeded = ""
        for condition, attr, name in limits:
            if condition and (limit := getattr(Config, attr, 0)):
                if attr == "PLAYLIST_LIMIT":
                    if yt_playlist >= limit:
                        limit_exceeded = f"┠ <b>{name} Limit Count</b> → {limit}"
                else:
                    byte_limit = limit * 1024**3
                    if size >= byte_limit:
                        limit_exceeded = f"┠ <b>{name} Limit</b> → {get_readable_file_size(byte_limit)}"

                if limit_exceeded:
                    LOGGER.info(
                        f"{name} Limit Breached: {listener.name} & Size: {get_readable_file_size(size)}"
                    )
                    break
                if first_match_only:
                    break
        return limit_exceeded

    limits = [
        (listener.is_torrent or listener.is_qbit, "TORRENT_LIMIT", "Torrent"),
        (listener.is_mega, "MEGA_LIMIT", "Mega"),
        (getattr(listener, "is_terabox", False), "TERABOX_LIMIT", "TeraBox"),
        (listener.is_gdrive, "GD_DL_LIMIT", "GDriveDL"),
        (listener.is_clone, "CLONE_LIMIT", "Clone"),
        (listener.is_jd, "JD_LIMIT", "JDownloader"),
        (listener.is_nzb, "NZB_LIMIT", "SABnzbd"),
        (getattr(listener, "is_seedr", False), "SEEDR_LIMIT", "Seedr"),
        (listener.is_rclone, "RC_DL_LIMIT", "RCloneDL"),
        (listener.is_ytdlp, "YTDLP_LIMIT", "YT-DLP"),
        (True, "DIRECT_LIMIT", "Direct"),
    ]
    # The playlist count is independent of the size limit for the source type.
    limit_exceeded = await recurr_limits(
        [(bool(yt_playlist), "PLAYLIST_LIMIT", "Playlist")]
    )
    if not limit_exceeded:
        limit_exceeded = await recurr_limits(limits, first_match_only=True)

    if not limit_exceeded:
        extra_limits = [
            (listener.is_leech, "LEECH_LIMIT", "Leech"),
            (listener.compress, "ARCHIVE_LIMIT", "Archive"),
            (listener.extract, "EXTRACT_LIMIT", "Extract"),
        ]
        limit_exceeded = await recurr_limits(extra_limits)

        if Config.STORAGE_LIMIT and not listener.is_clone:
            limit = Config.STORAGE_LIMIT * 1024**3
            if not await check_storage_threshold(
                size, limit, any([listener.compress, listener.extract])
            ):
                limit_exceeded = f"┠ <b>Threshold Storage Limit</b> → {get_readable_file_size(limit)}"

    if limit_exceeded:
        return limit_exceeded + f"\n┖ <b>Task By</b> → {listener.tag}"


"""
class UsageChecks: # TODO: Dynamic Check for All Task

class DailyUsageChecks:
"""


async def user_interval_check(user_id):
    bot_cache.setdefault("time_interval", {})
    if (time_interval := bot_cache["time_interval"].get(user_id, False)) and (
        time() - time_interval
    ) < (UTI := Config.USER_TIME_INTERVAL):
        return UTI - (time() - time_interval)
    bot_cache["time_interval"][user_id] = time()
    return None


async def pre_task_check(message):
    LOGGER.info("Running Pre Task Checks ...")
    msg = []
    button = None
    user_id = (message.from_user or message.sender_chat).id
    user_dict = user_data.get(user_id, {})

    def _format_result():
        user = message.from_user or message.sender_chat
        username = user.mention if hasattr(user, "mention") else user.title
        parts = [f"⌬ <b>Task Checks :</b>\n│\n┟ <b>Name</b> → {username}\n┃\n"]
        for i, m_part in enumerate(msg, 1):
            parts.append(m_part)
        menu = button.build_menu(2) if button is not None else None
        return "\n".join(parts), menu

    user_bot_pm = user_dict["BOT_PM"] if "BOT_PM" in user_dict else Config.BOT_PM
    user_private_output = (
        user_dict["PRIVATE_OUTPUT"]
        if "PRIVATE_OUTPUT" in user_dict
        else Config.PRIVATE_OUTPUT
    )

    if await CustomFilters.sudo("", message):
        if user_bot_pm or user_private_output:
            _msg, button = await check_botpm(message, ButtonMaker())
            if _msg:
                msg.append(_msg)
        if msg:
            return _format_result()
        return None, None

    if Config.RSS_CHAT and user_id == int(Config.RSS_CHAT):
        return None, None

    button = ButtonMaker()
    checks = []
    if message.chat.type != message.chat.type.BOT:
        if Config.FORCE_SUB_IDS:
            checks.append(forcesub(message, Config.FORCE_SUB_IDS, button))
        if user_bot_pm or user_private_output:
            checks.append(check_botpm(message, button))
    checks.append(verify_token(user_id, button))

    results = await gather(*checks)
    for _msg, _ in results:
        if _msg:
            msg.append(_msg)

    if (uti := Config.USER_TIME_INTERVAL) and (
        ut := await user_interval_check(user_id)
    ):
        msg.append(
            f"┠ <b>Waiting Time</b> → {get_readable_time(ut)}\n┠ <i>User's Time Interval Restrictions</i> → {get_readable_time(uti)}"
        )

    all_tasks = list(task_dict.values())
    all_tasks_len = len(all_tasks)
    bmax_tasks = safe_int(user_dict.get("bmax_tasks", Config.BOT_MAX_TASKS))
    if bmax_tasks > 0 and all_tasks_len >= bmax_tasks:
        msg.append(
            f"┠ Max Concurrent Bot's Tasks Limit exceeded.\n┃ Bot Tasks Limit : {bmax_tasks} task"
        )
    maxtask = safe_int(user_dict.get("maxtask", Config.USER_MAX_TASKS))
    if maxtask > 0:
        user_tasks = [tk for tk in all_tasks if tk.listener.user_id == user_id]
        if len(user_tasks) >= maxtask:
            msg.append(
                f"┠ Max Concurrent User's Task(s) Limit exceeded! \n┃ User Task Limit : {maxtask} tasks"
            )

    # Phase 5.5 — per-user quota check. Sudo users bypass. If the user
    # has exceeded their daily or monthly quota, block the task with a
    # clear message including when the quota resets.
    quota_msg = await _check_user_quota(user_id)
    if quota_msg:
        msg.append(quota_msg)

    if msg:
        return _format_result()
    return None, None


async def check_blacklisted_keywords(listener, name_or_link=None):
    if not name_or_link:
        name_or_link = listener.name or listener.link
    if not name_or_link or not listener.blacklisted_keywords:
        return False, None

    import re
    from urllib.parse import unquote

    text = unquote(str(name_or_link)).replace("+", " ").lower()
    for kw in listener.blacklisted_keywords:
        if not kw:
            continue
        kw_clean = kw.lower().strip()
        pattern = (
            r"(^|[\s_.\-+=!\[\]()/\\])"
            + re.escape(kw_clean)
            + r"($|[\s_.\-+=!\[\]()/\\])"
        )
        if re.search(pattern, text):
            return True, kw
    return False, None


async def _check_user_quota(user_id):
    """Phase 5.5 — Check if user has exceeded their daily/monthly quota.

    Returns a message string if quota exceeded, or None if OK.
    Sudo users bypass — checked by caller (pre_task_check returns early
    for sudo). Reads Config.USER_DAILY_QUOTA_GB and USER_MONTHLY_QUOTA_GB.
    Uses database.get_user_quota_usage() which lazily resets expired
    counters.
    """
    try:
        from .db_handler import database
        daily_limit_gb = safe_int(Config.USER_DAILY_QUOTA_GB)
        monthly_limit_gb = safe_int(Config.USER_MONTHLY_QUOTA_GB)
        if daily_limit_gb <= 0 and monthly_limit_gb <= 0:
            return None  # no quota configured
        if database.db is None:
            return None  # DB not connected — can't check quota
        daily_bytes, monthly_bytes, daily_reset, monthly_reset = (
            await database.get_user_quota_usage(user_id)
        )
        from .status_utils import get_readable_file_size
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        msgs = []
        if daily_limit_gb > 0:
            daily_limit_bytes = daily_limit_gb * 1024 ** 3
            if daily_bytes >= daily_limit_bytes:
                # Calculate reset time
                if daily_reset:
                    reset_in = 86400 - (now - daily_reset).total_seconds()
                    reset_str = get_readable_time(max(0, int(reset_in)))
                else:
                    reset_str = "24h"
                msgs.append(
                    f"┠ <b>Daily quota exceeded</b> → "
                    f"{get_readable_file_size(daily_bytes)} / "
                    f"{daily_limit_gb} GB\n"
                    f"┠ <i>Resets in</i> → {reset_str}"
                )
        if monthly_limit_gb > 0:
            monthly_limit_bytes = monthly_limit_gb * 1024 ** 3
            if monthly_bytes >= monthly_limit_bytes:
                if monthly_reset:
                    reset_in = 30 * 86400 - (now - monthly_reset).total_seconds()
                    reset_str = get_readable_time(max(0, int(reset_in)))
                else:
                    reset_str = "30d"
                msgs.append(
                    f"┠ <b>Monthly quota exceeded</b> → "
                    f"{get_readable_file_size(monthly_bytes)} / "
                    f"{monthly_limit_gb} GB\n"
                    f"┠ <i>Resets in</i> → {reset_str}"
                )
        return "\n".join(msgs) if msgs else None
    except Exception as e:
        LOGGER.warning(f"Quota check error for user {user_id}: {e}")
        return None  # don't block on quota check errors
