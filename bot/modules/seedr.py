from asyncio import sleep
from contextlib import suppress
from html import escape
from os import path as ospath
from time import time

from aiofiles.os import remove
from pyrogram.enums import ButtonStyle

from .. import LOGGER, user_data
from ..core.config_manager import Config
from ..core.seedr_client import SeedrClient
from ..helper.ext_utils.bot_utils import new_task
from ..helper.ext_utils.links_utils import (
    get_magnet_from_torrent,
    get_magnet_from_url,
    is_magnet,
    is_url,
)
from ..helper.ext_utils.status_utils import get_readable_file_size, get_readable_time
from ..helper.ext_utils.telegraph_helper import telegraph
from ..helper.mirror_leech_utils.download_utils.seedr_download import (
    _build_contents,
    _delete_seedr_folder,
    _match_folder,
    _torrent_progress,
)
from ..helper.telegram_helper.bot_commands import BotCommands
from ..helper.telegram_helper.button_build import ButtonMaker
from ..helper.telegram_helper.filters import CustomFilters
from ..helper.telegram_helper.message_utils import (
    delete_message,
    edit_message,
    send_message,
)


def _row(label, value, branch="├─"):
    return f"{branch} <b>{label}</b> : {value}\n"


def _primary(cmd):
    return f"/{cmd[0]}" if isinstance(cmd, list) else f"/{cmd}"


async def clear_seedr_account(email, password):
    client = SeedrClient(email, password)
    await client.login()
    res = await client.list_contents("0")
    if not isinstance(res, dict):
        return 0, 0
    t_count = 0
    f_count = 0
    for t in res.get("torrents", []):
        t_id = t.get("id") or t.get("user_torrent_id")
        if t_id:
            with suppress(Exception):
                await client.delete("torrent", t_id)
                t_count += 1
    for f in res.get("folders", []):
        f_id = f.get("id")
        if f_id:
            with suppress(Exception):
                await client.delete("folder", f_id)
                f_count += 1
    return t_count, f_count


def seedr_creds(user_id):
    user_dict = user_data.get(user_id, {})
    email = user_dict.get("SEEDR_EMAIL") or Config.SEEDR_EMAIL
    password = user_dict.get("SEEDR_PASSWORD") or Config.SEEDR_PASSWORD
    return email, password


async def seedr_guard(message, user_id):
    if Config.DISABLE_SEEDR:
        await send_message(message, "Seedr is currently disabled by the Bot Owner.")
        return False
    email, password = seedr_creds(user_id)
    if not email or not password:
        await send_message(
            message,
            "Seedr credentials are not configured! Please set SEEDR_EMAIL and "
            f"SEEDR_PASSWORD in {_primary(BotCommands.UserSetCommand)} or bot config.",
        )
        return False
    return True


async def _torrent_file_to_magnet(client, media, label):
    tor_path = await client.download_media(media)
    try:
        return get_magnet_from_torrent(tor_path)
    except Exception as e:
        LOGGER.error(f"Failed to parse {label} torrent file for SeedrLink: {e}")
        return ""
    finally:
        if tor_path and ospath.exists(tor_path):
            await remove(tor_path)


def _stopped_card(error, elapsed, tag):
    return (
        "<b>✦ SEEDR LINK STOPPED</b>\n\n"
        + _row("Due To", escape(str(error)), "╭─")
        + _row("Time Taken", f"<code>{get_readable_time(elapsed)}</code>")
        + _row("In Mode", "Seedr Cloud")
        + _row("Task By", tag, "╰─")
    )


@new_task
async def seedr_link(client, message):
    user_id = message.from_user.id
    if not await seedr_guard(message, user_id):
        return
    email, password = seedr_creds(user_id)
    tag = message.from_user.mention
    seedrlink_cmd = _primary(BotCommands.SeedrLinkCommand)

    link = ""
    args = message.text.split(maxsplit=1)
    if len(args) > 1:
        link = args[1].strip()
    elif reply_to := message.reply_to_message:
        if reply_to.text:
            link = reply_to.text.split("\n", 1)[0].strip()
        elif reply_to.document and (reply_to.document.file_name or "").endswith(
            ".torrent"
        ):
            link = await _torrent_file_to_magnet(client, reply_to.document, "replied")

    if (
        not link
        and message.document
        and (message.document.file_name or "").endswith(".torrent")
    ):
        link = await _torrent_file_to_magnet(client, message.document, "attached")

    if is_url(link) and not is_magnet(link):
        try:
            link = await get_magnet_from_url(link)
        except Exception as e:
            LOGGER.error(f"Failed to fetch/parse torrent URL for SeedrLink: {e}")
            await send_message(
                message, f"Failed to fetch/parse .torrent from URL: {escape(str(e))}"
            )
            return

    if not link or not is_magnet(link):
        await send_message(
            message,
            "Please provide a valid magnet link or .torrent URL!\n\n<b>Usage:</b> "
            f"<code>{seedrlink_cmd} magnet:...</code> or "
            f"<code>{seedrlink_cmd} https://.../file.torrent</code>",
        )
        return

    msg = await send_message(message, "<i>Processing Seedr Magnet Link...</i>")
    seedr_client = SeedrClient(email, password)
    torrent_id = None
    folder_id = None

    try:
        await seedr_client.login()
        LOGGER.info(f"SeedrLink: Adding magnet: {link[:60]}...")
        result = await seedr_client.add_torrent(link)
        torrent_id = result.get("torrent_id") or result.get("user_torrent_id")
        title = result.get("title") or ""

        if not torrent_id:
            raise ValueError("Failed to obtain Seedr torrent ID!")

        known_folders = {
            f.get("id")
            for f in (await seedr_client.list_contents("0")).get("folders", [])
        }
        folder_names = {title} if title else set()
        not_found_count = 0
        last_progress = ""
        last_prog_value = -1.0
        stall_count = 0

        while True:
            await sleep(3)
            stall_count += 1
            if stall_count >= 400:
                raise ValueError("Seedr cloud download stalled with no progress!")
            res = await seedr_client.list_contents("0")
            torrent = next(
                (
                    t
                    for t in res.get("torrents", [])
                    if t.get("id") == torrent_id
                    or t.get("user_torrent_id") == torrent_id
                ),
                None,
            )
            if torrent is not None:
                not_found_count = 0
                prog = _torrent_progress(torrent)
                if prog != last_prog_value:
                    last_prog_value = prog
                    stall_count = 0
                name_str = torrent.get("name") or title or "Torrent"
                if torrent.get("name"):
                    folder_names.add(torrent["name"])
                prog_str = (
                    "<b>✦ SEEDR CLOUD DOWNLOAD</b>\n\n"
                    + _row("Task", f"<code>{escape(name_str)}</code>", "╭─")
                    + _row("Progress", f"<code>{round(prog, 2)}%</code>")
                    + _row("In Mode", "Seedr Cloud")
                    + _row("Task By", tag, "╰─")
                )
                if prog_str != last_progress:
                    last_progress = prog_str
                    c_btn = ButtonMaker()
                    c_btn.data_button(
                        "↻ Sync", f"seedrlink sync {user_id} 0 {torrent_id or 0}"
                    )
                    c_btn.data_button(
                        "✕ Cancel",
                        f"seedrlink cancel {user_id} 0 {torrent_id or 0}",
                        style=ButtonStyle.DANGER,
                    )
                    await edit_message(msg, prog_str, c_btn.build_menu(2))

            if torrent is None or float(torrent.get("progress", 0) or 0) >= 100:
                folder = _match_folder(
                    res.get("folders", []),
                    folder_names,
                    known_folders,
                    torrent is None,
                )

                if folder is not None:
                    folder_contents = await seedr_client.list_contents(folder["id"])
                    if folder_contents.get("files") or folder_contents.get("folders"):
                        folder_id = folder["id"]
                        break
            else:
                not_found_count += 1
                if not_found_count >= 36:
                    raise ValueError("Torrent not found on Seedr account!")

        contents, total_size = await _build_contents(seedr_client, folder_id)
        if not contents:
            raise ValueError("No downloadable files found in Seedr folder!")

        page_title = title or contents[0]["filename"]
        html_content = f"<h3>{escape(page_title)}</h3>"
        html_content += f"<p><b>Task Size:</b> {get_readable_file_size(total_size)}<br>"
        html_content += f"<b>Total Files:</b> {len(contents)}</p><ol>"
        for item in contents:
            html_content += (
                f"<li><a href='{escape(item['url'], quote=True)}'>"
                f"{escape(item['filename'])}</a> "
                f"(<code>{get_readable_file_size(item['size'])}</code>)</li>"
            )
        html_content += "</ol>"

        telegraph_url = ""
        try:
            page = await telegraph.create_page(
                title=page_title[:64], content=html_content
            )
            if isinstance(page, dict) and page.get("path"):
                telegraph_url = f"https://telegra.ph/{page['path']}"
        except Exception as e:
            LOGGER.error(f"SeedrLink telegraph page failed: {e}")

        buttons = ButtonMaker()
        if len(contents) == 1:
            buttons.url_button(
                "💾 Direct Download", contents[0]["url"], style=ButtonStyle.PRIMARY
            )
        elif telegraph_url:
            buttons.url_button(
                "🌐 View Telegraph Page", telegraph_url, style=ButtonStyle.PRIMARY
            )
        else:
            buttons.url_button("Download Link", contents[0]["url"])
        buttons.data_button(
            "✕ Delete",
            f"seedrlink del {user_id} {folder_id or 0} {torrent_id or 0}",
            style=ButtonStyle.DANGER,
        )

        out_text = (
            "<b>✦ SEEDR LINK READY</b>\n\n"
            + _row("Task", f"<b>{escape(page_title)}</b>", "╭─")
            + _row("Task Size", f"<code>{get_readable_file_size(total_size)}</code>")
            + _row(
                "Time Taken",
                f"<code>{get_readable_time(time() - message.date.timestamp())}</code>",
            )
            + _row("In Mode", "Seedr Cloud")
            + _row("Total Files", f"<code>{len(contents)}</code>")
            + _row("Task By", tag, "╰─")
        )
        await edit_message(msg, out_text, buttons.build_menu(2))

    except Exception as e:
        LOGGER.error(f"SeedrLink error: {e}")
        if torrent_id:
            with suppress(Exception):
                await seedr_client.delete("torrent", torrent_id)
        await _delete_seedr_folder(seedr_client, folder_id)
        await edit_message(
            msg, _stopped_card(e, time() - message.date.timestamp(), tag)
        )


@new_task
async def seedr_link_cb(client, query):
    data = query.data.split()
    action = data[1]
    target_user_id = int(data[2])
    user_id = query.from_user.id

    if user_id != target_user_id and not await CustomFilters.sudo("", query):
        await query.answer("You cannot interact with this task!", show_alert=True)
        return

    if action == "sync":
        await query.answer("Syncing progress...", show_alert=False)
        return

    if action in ("del", "cancel"):
        folder_id = data[3]
        torrent_id = data[4]
        msg_action = "Cancelling" if action == "cancel" else "Deleting"
        email, password = seedr_creds(target_user_id)
        sc = SeedrClient(email, password)
        try:
            await sc.login()
            if folder_id and folder_id != "0":
                await sc.delete("folder", folder_id)
            if torrent_id and torrent_id != "0":
                await sc.delete("torrent", torrent_id)
            alert_msg = (
                "Task Cancelled!" if action == "cancel" else "Deleted from Seedr Cloud!"
            )
            await query.answer(alert_msg, show_alert=True)
            await delete_message(query.message)
            if query.message.reply_to_message:
                await delete_message(query.message.reply_to_message)
        except Exception as e:
            LOGGER.error(f"SeedrLink {msg_action.lower()} failed: {e}")
            await query.answer(f"Failed: {e}"[:180], show_alert=True)


async def _get_seedr_clean_details(user_id, message_or_query):
    user_dict = user_data.get(user_id, {})
    email = user_dict.get("SEEDR_EMAIL", "")
    password = user_dict.get("SEEDR_PASSWORD", "")
    is_global = False
    if not (email and password):
        if await CustomFilters.sudo("", message_or_query):
            email = Config.SEEDR_EMAIL
            password = Config.SEEDR_PASSWORD
            is_global = True
    return email, password, is_global


async def get_seedr_clean_menu(user_id, message_or_query):
    email, password, is_global = await _get_seedr_clean_details(
        user_id, message_or_query
    )

    if not (email and password):
        return (
            "<b>✦ SEEDR CREDENTIALS NOT CONFIGURED</b>\n\n"
            "Set <code>SEEDR_EMAIL</code> and <code>SEEDR_PASSWORD</code> in "
            f"{_primary(BotCommands.UserSetCommand)} to manage your personal "
            "Seedr cloud storage.",
            None,
        )

    try:
        sc = SeedrClient(email, password)
        await sc.login()
        res = await sc.list_contents("0")
    except Exception as e:
        return f"<b>✦ SEEDR LOGIN FAILED</b>\n\n<code>{escape(str(e))}</code>", None

    if not isinstance(res, dict):
        return "<b>✦ SEEDR ERROR</b>\n\nFailed to fetch Seedr contents!", None

    space_max = int(res.get("space_max", 0) or 0)
    space_used = int(res.get("space_used", 0) or 0)
    torrents = res.get("torrents", [])
    folders = res.get("folders", [])

    account_type = "Global Shared Account" if is_global else "Personal User Account"
    text = (
        "<b>✦ SEEDR CLOUD STORAGE</b>\n\n"
        + _row("Account", account_type, "╭─")
        + _row(
            "Space Used",
            f"<code>{get_readable_file_size(space_used)} / "
            f"{get_readable_file_size(space_max)}</code>",
        )
        + _row("Torrents", f"<code>{len(torrents)}</code>")
        + _row("Folders", f"<code>{len(folders)}</code>", "╰─")
        + "\n"
    )

    buttons = ButtonMaker()
    has_items = False

    if torrents:
        text += "<b>Torrents</b>\n"
        for t in torrents:
            t_id = t.get("id") or t.get("user_torrent_id")
            name = t.get("name") or t.get("title") or f"Torrent #{t_id}"
            size = get_readable_file_size(t.get("size", 0))
            text += f"• <code>{escape(name)}</code> ({size})\n"
            buttons.data_button(f"✕ {name[:20]}", f"seedrclean del_t {user_id} {t_id}")
            has_items = True

    if folders:
        if torrents:
            text += "\n"
        text += "<b>Folders</b>\n"
        for f in folders:
            f_id = f.get("id")
            name = f.get("name") or f"Folder #{f_id}"
            size = get_readable_file_size(f.get("size", 0))
            text += f"• <code>{escape(name)}</code> ({size})\n"
            buttons.data_button(f"✕ {name[:20]}", f"seedrclean del_f {user_id} {f_id}")
            has_items = True

    if not has_items:
        text += "<i>Seedr cloud storage is currently empty!</i>"
    else:
        buttons.data_button(
            "✕ Clear All",
            f"seedrclean clear_all {user_id}",
            position="footer",
            style=ButtonStyle.DANGER,
        )

    buttons.data_button("↻ Refresh", f"seedrclean refresh {user_id}", position="footer")
    buttons.data_button(
        "✕ Close",
        f"seedrclean close {user_id}",
        position="footer",
        style=ButtonStyle.DANGER,
    )
    return text, buttons.build_menu(2)


@new_task
async def seedr_clean(client, message):
    if Config.DISABLE_SEEDR:
        await send_message(message, "Seedr is currently disabled by the Bot Owner.")
        return
    user_id = message.from_user.id
    msg_text, buttons = await get_seedr_clean_menu(user_id, message)
    await send_message(message, msg_text, buttons)


@new_task
async def seedr_clean_cb(client, query):
    data = query.data.split()
    action = data[1]
    target_user_id = int(data[2])
    user_id = query.from_user.id

    if user_id != target_user_id and not await CustomFilters.sudo("", query):
        await query.answer("You cannot interact with this menu!", show_alert=True)
        return

    if action == "close":
        await query.answer()
        await delete_message(query.message)
        return

    email, password, _ = await _get_seedr_clean_details(target_user_id, query)
    if not (email and password):
        await query.answer("Seedr credentials missing!", show_alert=True)
        return

    if action == "clear_all":
        try:
            t_c, f_c = await clear_seedr_account(email, password)
            await query.answer(
                f"Removed {t_c} torrent(s) and {f_c} folder(s)!", show_alert=True
            )
        except Exception as e:
            await query.answer(f"Error: {e}"[:180], show_alert=True)
    elif action in ("del_t", "del_f"):
        item_id = data[3]
        item_type = "torrent" if action == "del_t" else "folder"
        try:
            sc = SeedrClient(email, password)
            await sc.login()
            await sc.delete(item_type, item_id)
            await query.answer(f"Deleted {item_type} successfully!", show_alert=False)
        except Exception as e:
            await query.answer(f"Failed to delete: {e}"[:180], show_alert=True)
    else:
        await query.answer("Refreshing...", show_alert=False)

    msg_text, buttons = await get_seedr_clean_menu(target_user_id, query)
    await edit_message(query.message, msg_text, buttons)
