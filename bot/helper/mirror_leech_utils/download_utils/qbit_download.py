from asyncio import TimeoutError, create_task, sleep
from contextlib import suppress

from aiofiles import open as aiopen
from aiofiles.os import path as aiopath
from aiofiles.os import remove
from aiohttp.client_exceptions import ClientError
from aioqbt.api import AddFormBuilder
from aioqbt.exc import AQError

from .... import (
    LOGGER,
    qb_listener_lock,
    qb_torrents,
    task_dict,
    task_dict_lock,
)
from ....core.config_manager import Config
from ....core.torrent_manager import TorrentManager
from ...ext_utils.bot_utils import bt_selection_buttons
from ...ext_utils.merge_order import episode_sort_key
from ...ext_utils.task_manager import check_blacklisted_keywords, check_running_tasks
from ...listeners.qbit_listener import on_download_start
from ...mirror_leech_utils.status_utils.qbit_status import QbittorrentStatus
from ...telegram_helper.message_utils import (
    delete_message,
    send_message,
    send_status_message,
)
from ..qbit_compat import PAUSED_STATES, is_metadata_state

"""
Only v1 torrents
#from hashlib import sha1
#from base64 import b16encode, b32decode
#from bencoding import bencode, bdecode
#from re import search as re_search
def _get_hash_magnet(mgt: str):
    hash_ = re_search(r'(?<=xt=urn:btih:)[a-zA-Z0-9]+', mgt).group(0)
    if len(hash_) == 32:
        hash_ = b16encode(b32decode(hash_.upper())).decode()
    return hash_

def _get_hash_file(fpath):
    with open(fpath, "rb") as f:
        decodedDict = bdecode(f.read())
        return sha1(bencode(decodedDict[b'info'])).hexdigest()
"""

_cleanup_tasks = set()


async def _discard_torrents(tag, sweep=0):
    """Delete every torrent carrying this task's tag (with its files) and
    forget it. With ``sweep`` > 0, keep checking for that many seconds for a
    torrent that qBittorrent registers late."""
    waited = 0
    while True:
        with suppress(Exception):
            if TorrentManager.qbittorrent is not None:
                torrents = await TorrentManager.qbittorrent.torrents.info(tag=tag)
                if torrents:
                    await TorrentManager.qbittorrent.torrents.delete(
                        [tor.hash for tor in torrents], True
                    )
                    with suppress(Exception):
                        await TorrentManager.qbittorrent.torrents.delete_tags([tag])
                    sweep = 0
        async with qb_listener_lock:
            qb_torrents.pop(tag, None)
        if waited >= sweep:
            return
        await sleep(10)
        waited += 10


async def add_qb_torrent(listener, path, ratio, seed_time):
    if Config.DISABLE_TORRENTS:
        await listener.on_download_error("Torrents are disabled in the configuration.")
        return
    is_bl, bl_kw = await check_blacklisted_keywords(
        listener, listener.name or listener.link
    )
    if is_bl:
        await listener.on_download_error(
            f"Task cancelled! Name/Link contains blacklisted keyword: {bl_kw}"
        )
        return
    try:
        form = AddFormBuilder.with_client(TorrentManager.qbittorrent)
        if await aiopath.exists(listener.link):
            async with aiopen(listener.link, "rb") as f:
                data = await f.read()
                form = form.include_file(data)
        else:
            form = form.include_url(listener.link)
        form = form.savepath(path).tags([f"{listener.mid}"])
        add_to_queue, event = await check_running_tasks(listener)
        if add_to_queue:
            form = form.stopped(add_to_queue)
        if ratio:
            form = form.ratio_limit(ratio)
        if seed_time:
            form = form.seeding_time_limit(int(seed_time))
        try:
            await TorrentManager.qbittorrent.torrents.add(form.build())
        except (ClientError, TimeoutError, Exception, AQError) as e:
            LOGGER.error(
                f"{e}. {listener.mid}. Already added torrent or unsupported link/file type!"
            )
            await listener.on_download_error(
                f"{e}. {listener.mid}. Already added torrent or unsupported link/file type!"
            )
            return
        tor_info = await TorrentManager.qbittorrent.torrents.info(tag=f"{listener.mid}")
        if len(tor_info) == 0:
            for _ in range(60):
                if add_to_queue and event.is_set():
                    add_to_queue = False
                tor_info = await TorrentManager.qbittorrent.torrents.info(
                    tag=f"{listener.mid}"
                )
                if len(tor_info) > 0:
                    break
                await sleep(1)
            else:
                # The torrent can still appear later (slow magnet / busy
                # qBittorrent); sweep for it so it does not keep downloading
                # untracked after the task has been reported as failed.
                task = create_task(_discard_torrents(f"{listener.mid}", sweep=300))
                _cleanup_tasks.add(task)
                task.add_done_callback(_cleanup_tasks.discard)
                await listener.on_download_error(
                    "qBittorrent did not register the torrent within 60 seconds."
                )
                return
        tor_info = tor_info[0]
        listener.name = tor_info.name
        ext_hash = tor_info.hash

        if listener.is_merge and listener.merge_plan_id:
            with suppress(Exception):
                torrent_files = await TorrentManager.qbittorrent.torrents.files(
                    ext_hash
                )
                await listener.set_merge_plan_candidates(
                    sorted(
                        (file_.name for file_ in torrent_files if file_.priority != 0),
                        key=episode_sort_key,
                    ),
                    video_only=True,
                )

        # Phase 4.1 — sequential torrent streaming. When --stream flag
        # is set, enable sequential download so pieces arrive in order
        # and the file can be streamed while still downloading. Also
        # prioritize first and last pieces (for fast seek/preview).
        if getattr(listener, "is_stream", False):
            try:
                # aioqbt exposes set_sequential_download and
                # set_first_last_piece_prio as separate methods that
                # take (hash, bool) — not a single set_preferences call.
                await TorrentManager.qbittorrent.torrents.set_sequential_download(
                    ext_hash, True
                )
                await TorrentManager.qbittorrent.torrents.set_first_last_piece_prio(
                    ext_hash, True
                )
                LOGGER.info(
                    f"Sequential streaming enabled for torrent {ext_hash} ({listener.name})"
                )
            except Exception as e:
                LOGGER.warning(f"Could not enable sequential download for {ext_hash}: {e}")

        async with task_dict_lock:
            task_dict[listener.mid] = QbittorrentStatus(listener, queued=add_to_queue)
        await on_download_start(f"{listener.mid}")

        if add_to_queue:
            LOGGER.info(f"Added to Queue/Download: {tor_info.name} - Hash: {ext_hash}")
        else:
            LOGGER.info(f"QbitDownload started: {tor_info.name} - Hash: {ext_hash}")

        await listener.on_download_start()

        if Config.BASE_URL and listener.select:
            if listener.link.startswith("magnet:"):
                metamsg = "<b>Fetching Metadata...</b>\n\n<i>Hold tight! You can select files once it's done.</i>\n\n<b>💡 Tip:</b> Use <code>.torrent</code> file instead to skip this wait."
                meta = await send_message(listener.message, metamsg)
                while True:
                    tor_info = await TorrentManager.qbittorrent.torrents.info(
                        tag=f"{listener.mid}"
                    )
                    if len(tor_info) == 0:
                        await delete_message(meta)
                        return
                    try:
                        tor_info = tor_info[0]
                        if not (
                            is_metadata_state(tor_info.state)
                            or tor_info.state in PAUSED_STATES
                        ):
                            await delete_message(meta)
                            break
                    except Exception:
                        await delete_message(meta)
                        return
                    await sleep(1)

            ext_hash = tor_info.hash
            if not add_to_queue:
                await TorrentManager.qbittorrent.torrents.stop([ext_hash])
            SBUTTONS = bt_selection_buttons(ext_hash)
            msg = "<b>Download Paused!</b>\n\n<i>Select your files &amp; press <b>Done Selecting</b> to start !</i>"
            await send_message(listener.message, msg, SBUTTONS)
        elif listener.multi <= 1:
            await send_status_message(listener.message)

        if event is not None:
            if not event.is_set():
                await event.wait()
                if listener.is_cancelled:
                    return
                async with task_dict_lock:
                    task_dict[listener.mid].queued = False
                LOGGER.info(
                    f"Start Queued Download from Qbittorrent: {tor_info.name} - Hash: {ext_hash}"
                )
            await on_download_start(f"{listener.mid}")
            await TorrentManager.qbittorrent.torrents.start([ext_hash])
    except (ClientError, TimeoutError, Exception, AQError) as e:
        await _discard_torrents(f"{listener.mid}")
        await listener.on_download_error(f"{e}")
    finally:
        if await aiopath.exists(listener.link):
            await remove(listener.link)
