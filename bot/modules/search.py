import asyncio
import re
import xml.etree.ElementTree as ET
from niquests import AsyncSession
from html import escape
from urllib.parse import quote
from pyrogram.enums import ButtonStyle

from .. import LOGGER, bot_loop
from ..core.config_manager import Config
from ..core.torrent_manager import TorrentManager
from ..helper.ext_utils.bot_utils import new_task
from ..helper.ext_utils.status_utils import get_readable_file_size
from ..helper.ext_utils.telegraph_helper import telegraph
from ..helper.telegram_helper.button_build import ButtonMaker
from ..helper.telegram_helper.message_utils import (
    delete_message,
    edit_message,
    send_message,
)

PLUGINS = []
SITES = None
TELEGRAPH_LIMIT = 300

# ---------------- Jackett / Prowlarr (Torznab) search ---------------- #
JACKETT_CACHE = {}
JACKETT_PAGE_SIZE = 8
SERIES_QUEUE_LOCK = asyncio.Lock()
_TORZNAB_NS = "{http://torznab.com/schemas/2015/feed}attr"


def jackett_enabled():
    return bool(Config.JACKETT_URL and Config.JACKETT_API_KEY)


def parse_season_info(title: str):
    """Return (is_series, season_num, is_pack) for a release title."""
    clean_title = re.sub(r"[._\-]", " ", title)
    if re.search(
        r"\b(complete series|s01\s*[-–]\s*s\d+|seasons?\s*1\s*[-–]\s*\d+)\b",
        clean_title,
        re.IGNORECASE,
    ):
        return True, None, True
    match = re.search(r"\b(?:s|season\s*)(\d{1,2})\b", clean_title, re.IGNORECASE)
    if match:
        season_num = int(match.group(1))
        if re.search(r"\b(?:s\d{1,2})?e\d{1,3}\b", clean_title, re.IGNORECASE):
            return True, season_num, False
        return True, season_num, True
    return False, None, False


def _result_entry(title, size, seeders, url):
    is_series, season_num, is_pack = parse_season_info(title)
    return {
        "title": title,
        "size": size,
        "readable_size": get_readable_file_size(size),
        "seeders": seeders,
        "url": url,
        "is_series": is_series,
        "season": season_num,
        "is_pack": is_pack,
    }


def jackett_api_url(base_url: str):
    """Support full Torznab URLs, Prowlarr endpoints, or Jackett endpoints."""
    base_url = base_url.rstrip("/")
    if "/torznab" in base_url or "/api" in base_url:
        return base_url
    if "prowlarr" in base_url.lower() or ":9696" in base_url:
        return f"{base_url}/api/v1/indexer/all/torznab/api"
    return f"{base_url}/api/v2.0/indexers/all/results/torznab/api"


def jackett_engine_name():
    url = Config.JACKETT_URL or ""
    return "Prowlarr" if "prowlarr" in url.lower() or ":9696" in url else "Jackett"


def parse_torznab(xml_text: str, limit: int):
    """Parse a Torznab RSS response into result dicts sorted by seeders."""
    results = []
    # Owner-configured indexer; stdlib expat does not resolve external entities.
    channel = ET.fromstring(xml_text).find("channel")  # noqa: S314
    if channel is None:
        return results
    for item in channel.findall("item"):
        title_elem = item.find("title")
        title = title_elem.text if title_elem is not None and title_elem.text else "Unknown"
        size_elem = item.find("size")
        try:
            size = int(size_elem.text) if size_elem is not None and size_elem.text else 0
        except ValueError:
            size = 0
        link_elem = item.find("link")
        torrent_link = link_elem.text if link_elem is not None and link_elem.text else ""
        seeders = 0
        magnet_url = ""
        for attr in item.findall(_TORZNAB_NS):
            name, value = attr.get("name"), attr.get("value")
            if name == "seeders" and value:
                try:
                    seeders = int(value)
                except ValueError:
                    pass
            elif name == "magneturl" and value:
                magnet_url = value
        download_url = magnet_url or torrent_link
        if download_url:
            results.append(_result_entry(title, size, seeders, download_url))
        if len(results) >= limit:
            break
    results.sort(key=lambda x: x["seeders"], reverse=True)
    return results


async def query_jackett(query: str, limit: int = None):
    """Query the Jackett/Prowlarr Torznab API."""
    if not jackett_enabled():
        return []
    limit = limit or Config.JACKETT_SEARCH_LIMIT or 50
    params = {"apikey": Config.JACKETT_API_KEY, "t": "search", "q": query}
    try:
        async with AsyncSession() as session:
            resp = await session.get(
                jackett_api_url(Config.JACKETT_URL), params=params, timeout=20
            )
            if resp.status_code != 200:
                LOGGER.error(f"Jackett API returned status {resp.status_code}")
                return []
            return parse_torznab(resp.text, limit)
    except Exception as e:
        LOGGER.error(f"Error querying Jackett: {e}")
        return []


async def query_qb_plugins(query: str, limit: int = None):
    """Query installed qBittorrent search plugins (Jackett fallback)."""
    limit = limit or Config.SEARCH_LIMIT or 50
    results = []
    try:
        if not PLUGINS:
            for i in await TorrentManager.qbittorrent.search.plugins():
                PLUGINS.append(i.name)
        if not PLUGINS:
            return []
        search_job = await TorrentManager.qbittorrent.search.start(
            pattern=query, plugins=["all"], category="all"
        )
        search_id = search_job.id
        for _ in range(30):
            await asyncio.sleep(1)
            result_status = await TorrentManager.qbittorrent.search.status(search_id)
            if result_status and result_status[0].status != "Running":
                break
        dict_search_results = await TorrentManager.qbittorrent.search.results(
            id=search_id, limit=limit
        )
        await TorrentManager.qbittorrent.search.delete(search_id)
        for r in getattr(dict_search_results, "results", []):
            url = getattr(r, "fileUrl", "")
            if url:
                results.append(
                    _result_entry(
                        getattr(r, "fileName", "Unknown"),
                        getattr(r, "fileSize", 0),
                        getattr(r, "nbSeeders", 0),
                        url,
                    )
                )
    except Exception as e:
        LOGGER.error(f"Error querying qBittorrent plugins: {e}")
    results.sort(key=lambda x: x["seeders"], reverse=True)
    return results[:limit]


def jackett_total_pages(results):
    return max(1, (len(results) + JACKETT_PAGE_SIZE - 1) // JACKETT_PAGE_SIZE)


def _distinct_seasons(results):
    seasons = {}
    for r in results:
        s_num = r.get("season")
        if s_num is not None and s_num not in seasons:
            seasons[s_num] = r
    return seasons


def build_search_page(search_id: str, session: dict, page_no: int = 1):
    results = session["results"]
    total_results = len(results)
    total_pages = jackett_total_pages(results)
    page_no = max(1, min(page_no, total_pages))
    start_idx = (page_no - 1) * JACKETT_PAGE_SIZE
    page_items = results[start_idx : start_idx + JACKETT_PAGE_SIZE]

    buttons = ButtonMaker()
    for idx, item in enumerate(page_items, start=start_idx):
        badge = f"[S{item['season']:02d}] " if item.get("season") else ""
        buttons.data_button(
            f"[{idx + 1}] {badge}{item['readable_size']} | ⬆️ {item['seeders']}s",
            f"torser {search_id} pick {idx}",
        )
    if page_no > 1:
        buttons.data_button("Previous", f"torser {search_id} page prev")
    if page_no < total_pages:
        buttons.data_button("Next", f"torser {search_id} page next")
    if any(r.get("season") for r in results):
        buttons.data_button("📺 Filter by Season", f"torser {search_id} season_view")
    buttons.data_button("Cancel", f"torser {search_id} cancel", "footer")

    caption = (
        "<b>✦ TORRENT SEARCH</b>\n"
        f"<b>Query</b> : <code>{escape(session['query'])}</code>\n"
        f"<b>Engine</b> : <code>{session['engine']}</code> | <b>Page</b> : "
        f"{page_no}/{total_pages} ({total_results} results)\n\n"
    )
    for idx, item in enumerate(page_items, start=start_idx):
        caption += (
            f"<b>{idx + 1}.</b> <code>{escape(item['title'])}</code>\n"
            f"   📦 <b>Size</b> : {item['readable_size']} | ⬆️ <b>Seeds</b> : {item['seeders']}\n"
        )
    caption += "\n<i>Select an item to Mirror or Leech:</i>"
    return caption, buttons.build_menu(2)


async def jackett_search(message):
    if Config.DISABLE_TORRENTS:
        await send_message(
            message,
            "<b>✦ SEARCH UNAVAILABLE</b>\n"
            "<i>Torrent search is currently disabled by the bot owner.</i>",
        )
        return
    text_parts = message.text.split(maxsplit=1)
    if len(text_parts) == 1:
        await send_message(
            message,
            "<b>✦ TORRENT SEARCH</b>\n"
            "Usage: <code>/search &lt;query&gt;</code>\n"
            "<i>Example:</i> <code>/search Inception</code>",
        )
        return

    query = text_parts[1].strip()
    status_msg = await send_message(
        message, f"<i>Searching torrents for</i> <b>{escape(query)}</b>..."
    )
    engine_name = jackett_engine_name()
    # Priority 1: Torznab indexer, Priority 2: qBittorrent plugins
    results = await query_jackett(query)
    if not results:
        engine_name = "qBit Plugins"
        results = await query_qb_plugins(query)
    if not results:
        await edit_message(
            status_msg,
            "<b>✦ NO RESULTS FOUND</b>\n"
            f"<i>Query</i> : <code>{escape(query)}</code>",
        )
        return

    search_id = f"{message.from_user.id}_{message.id}"
    JACKETT_CACHE[search_id] = {
        "results": results,
        "user_id": message.from_user.id,
        "query": query,
        "engine": engine_name,
        "page_no": 1,
    }
    caption, menu = build_search_page(search_id, JACKETT_CACHE[search_id], 1)
    await edit_message(status_msg, caption, menu)


async def execute_task(client, message, torrent_url: str, mode: str):
    from .mirror_leech import Mirror

    dummy_message = message.reply_to_message or message
    dummy_message.text = f"dummy {torrent_url}"
    bot_loop.create_task(
        Mirror(
            client, dummy_message, is_qbit=True, is_leech=mode == "leech"
        ).new_event()
    )


async def process_series_queue(client, message, season_tasks: list, mode: str):
    async with SERIES_QUEUE_LOCK:
        cooldown = Config.JACKETT_SERIES_COOLDOWN or 180
        total = len(season_tasks)
        for idx, task in enumerate(season_tasks, start=1):
            await send_message(
                message,
                f"<b>✦ STARTING SEASON [{idx}/{total}]</b>\n"
                f"<code>{escape(task['title'])}</code>\n"
                f"<b>Mode</b> : <b>{mode.upper()}</b>",
            )
            await execute_task(client, message, task["url"], mode)
            if idx < total:
                wait_note = await send_message(
                    message,
                    f"<i>Waiting {cooldown}s cooldown before next season to prevent flood limits...</i>",
                )
                await asyncio.sleep(cooldown)
                await delete_message(wait_note)


def _action_buttons(search_id, idx, back):
    buttons = ButtonMaker()
    buttons.data_button("📥 qbMirror", f"torser {search_id} run mirror {idx}")
    buttons.data_button("📤 qbLeech", f"torser {search_id} run leech {idx}")
    buttons.data_button("Back", f"torser {search_id} {back}", "footer")
    buttons.data_button("Cancel", f"torser {search_id} cancel", "footer")
    return buttons.build_menu(2)


def _release_details(title, item, engine_name, footer):
    return (
        f"<b>✦ {title}</b>\n"
        f"🎬 <code>{escape(item['title'])}</code>\n"
        f"📦 <b>Size</b> : {item['readable_size']}\n"
        f"⬆️ <b>Seeders</b> : {item['seeders']}\n"
        f"⚙️ <b>Engine</b> : <code>{engine_name}</code>\n\n"
        f"🧲 <b>Magnet / Link (tap to copy)</b> :\n<code>{escape(item['url'])}</code>\n\n"
        f"<i>{footer}</i>"
    )


async def jackett_search_update(client, query):
    data = query.data.split()
    if len(data) < 3:
        await query.answer("Invalid request!", show_alert=True)
        return
    search_id, action = data[1], data[2]
    session = JACKETT_CACHE.get(search_id)
    if not session and action != "cancel":
        await query.answer("Search session expired! Please search again.", show_alert=True)
        return
    if session and session["user_id"] != query.from_user.id:
        await query.answer("This search menu is not yours!", show_alert=True)
        return
    message = query.message

    if action == "cancel":
        JACKETT_CACHE.pop(search_id, None)
        await query.answer("Search canceled.")
        await edit_message(
            message, "<b>✦ SEARCH CANCELLED</b>\n<i>Search session canceled.</i>"
        )
        return

    results = session["results"]
    engine_name = session.get("engine", "Search Engine")

    if action == "page":
        page_no = session.get("page_no", 1)
        if data[3] == "next":
            page_no = min(page_no + 1, jackett_total_pages(results))
        elif data[3] == "prev":
            page_no = max(page_no - 1, 1)
        session["page_no"] = page_no
        caption, menu = build_search_page(search_id, session, page_no)
        await query.answer()
        await edit_message(message, caption, menu)
    elif action == "season_view":
        buttons = ButtonMaker()
        for s_num in sorted(_distinct_seasons(results)):
            buttons.data_button(
                f"Season {s_num}", f"torser {search_id} pick_season {s_num}"
            )
        buttons.data_button(
            "📦 All Seasons (Safe Queue)", f"torser {search_id} pick_all_seasons"
        )
        buttons.data_button("Back", f"torser {search_id} back_list", "footer")
        buttons.data_button("Cancel", f"torser {search_id} cancel", "footer")
        await query.answer()
        await edit_message(
            message,
            "<b>✦ TV SERIES DETECTED</b>\n"
            f"<b>Query</b> : <code>{escape(session['query'])}</code>\n"
            f"<b>Engine</b> : <code>{engine_name}</code>\n\n"
            "Select an individual season or choose <b>All Seasons</b>.\n"
            "<i>(All Seasons downloads one season at a time with anti-flood delay)</i>",
            buttons.build_menu(2),
        )
    elif action == "back_list":
        caption, menu = build_search_page(search_id, session, session.get("page_no", 1))
        await query.answer()
        await edit_message(message, caption, menu)
    elif action == "pick":
        idx = int(data[3])
        if not 0 <= idx < len(results):
            await query.answer("Invalid selection!", show_alert=True)
            return
        await query.answer()
        await edit_message(
            message,
            _release_details(
                "SELECTED RELEASE",
                results[idx],
                engine_name,
                "Choose action or copy link above for manual -s selection:",
            ),
            _action_buttons(search_id, idx, "back_list"),
        )
    elif action == "pick_season":
        s_num = int(data[3])
        item = _distinct_seasons(results).get(s_num)
        if item is None:
            await query.answer("No release found for this season!", show_alert=True)
            return
        await query.answer()
        await edit_message(
            message,
            _release_details(
                f"SELECTED SEASON {s_num}",
                item,
                engine_name,
                f"Choose action for Season {s_num} or copy link above:",
            ),
            _action_buttons(search_id, results.index(item), "season_view"),
        )
    elif action == "pick_all_seasons":
        seasons = _distinct_seasons(results)
        buttons = ButtonMaker()
        buttons.data_button("📥 Mirror All", f"torser {search_id} run_all mirror")
        buttons.data_button("📤 Leech All", f"torser {search_id} run_all leech")
        buttons.data_button("Back", f"torser {search_id} season_view", "footer")
        buttons.data_button("Cancel", f"torser {search_id} cancel", "footer")
        cooldown = Config.JACKETT_SERIES_COOLDOWN or 180
        summary_text = (
            f"<b>✦ QUEUE ALL SEASONS ({len(seasons)} found)</b>\n"
            f"<b>Engine</b> : <code>{engine_name}</code>\n\n"
        )
        for s_num in sorted(seasons):
            summary_text += (
                f"• Season {s_num}: {seasons[s_num]['readable_size']} "
                f"(Seeds: {seasons[s_num]['seeders']})\n"
            )
        summary_text += (
            f"\n<i>Each season will be processed one by one with a {cooldown}s "
            "rest period to prevent Telegram FloodWait.</i>\n\nChoose destination:"
        )
        await query.answer()
        await edit_message(message, summary_text, buttons.build_menu(2))
    elif action == "run":
        mode, idx = data[3], int(data[4])
        if not 0 <= idx < len(results):
            await query.answer("Invalid selection!", show_alert=True)
            return
        item = results[idx]
        JACKETT_CACHE.pop(search_id, None)
        await query.answer(f"Starting {mode.upper()}...")
        await edit_message(
            message,
            f"<b>✦ TRIGGERED {mode.upper()} VIA QBITTORRENT</b>\n"
            f"<code>{escape(item['title'])}</code>\n"
            f"<b>Size</b> : {item['readable_size']}\n"
            f"<b>Engine</b> : <code>{engine_name}</code>",
        )
        await execute_task(client, message, item["url"], mode)
    elif action == "run_all":
        mode = data[3]
        seasons = _distinct_seasons(results)
        if not seasons:
            await query.answer("No distinct seasons found!", show_alert=True)
            return
        sorted_tasks = [seasons[k] for k in sorted(seasons)]
        JACKETT_CACHE.pop(search_id, None)
        await query.answer(f"Queued {len(sorted_tasks)} seasons for {mode.upper()}!")
        await edit_message(
            message,
            f"<b>✦ QUEUED {len(sorted_tasks)} SEASONS FOR {mode.upper()}</b>\n"
            f"<b>Engine</b> : <code>{engine_name}</code>\n"
            "<i>Processing sequentially with safe cooldown...</i>",
        )
        bot_loop.create_task(process_series_queue(client, message, sorted_tasks, mode))


async def initiate_search_tools():
    if Config.DISABLE_TORRENTS or Config.DISABLE_SEARCH:
        LOGGER.warning("Torrents are disabled. Skipping search plugin initialization.")
        return
    qb_plugins = await TorrentManager.qbittorrent.search.plugins()
    if qb_plugins:
        names = [plugin.name for plugin in qb_plugins]
        await TorrentManager.qbittorrent.search.uninstall_plugin(names)
        PLUGINS.clear()
    if Config.SEARCH_PLUGINS:
        await TorrentManager.qbittorrent.search.install_plugin(Config.SEARCH_PLUGINS)

    if Config.SEARCH_API_LINK:
        global SITES
        try:
            async with AsyncSession() as client:
                response = await client.get(f"{Config.SEARCH_API_LINK}/api/v1/sites")
                data = response.json()
            SITES = {
                str(site): str(site).capitalize() for site in data["supported_sites"]
            }
            SITES["all"] = "All"
        except Exception as e:
            LOGGER.error(
                f"{e} Can't fetching sites from SEARCH_API_LINK make sure use latest version of API"
            )
            SITES = None


async def search(key, site, message, method):
    if method.startswith("api"):
        if method == "apisearch":
            LOGGER.info(f"API Searching: {key} from {site}")
            if site == "all":
                api = f"{Config.SEARCH_API_LINK}/api/v1/all/search?query={key}&limit={Config.SEARCH_LIMIT}"
            else:
                api = f"{Config.SEARCH_API_LINK}/api/v1/search?site={site}&query={key}&limit={Config.SEARCH_LIMIT}"
        elif method == "apitrend":
            LOGGER.info(f"API Trending from {site}")
            if site == "all":
                api = f"{Config.SEARCH_API_LINK}/api/v1/all/trending?limit={Config.SEARCH_LIMIT}"
            else:
                api = f"{Config.SEARCH_API_LINK}/api/v1/trending?site={site}&limit={Config.SEARCH_LIMIT}"
        elif method == "apirecent":
            LOGGER.info(f"API Recent from {site}")
            if site == "all":
                api = f"{Config.SEARCH_API_LINK}/api/v1/all/recent?limit={Config.SEARCH_LIMIT}"
            else:
                api = f"{Config.SEARCH_API_LINK}/api/v1/recent?site={site}&limit={Config.SEARCH_LIMIT}"
        try:
            async with AsyncSession() as client:
                response = await client.get(api)
                search_results = response.json()
            if "error" in search_results or search_results["total"] == 0:
                await edit_message(
                    message,
                    "<b>✦ NO RESULTS FOUND</b>\n"
                    f"<i>Query</i> : <code>{escape(str(key))}</code>\n"
                    f"<i>Source</i> : <code>{escape(str(SITES.get(site)))}</code>",
                )
                return
            msg = (
                "<b>✦ TORRENT SEARCH</b>\n"
                f"<b>{min(search_results['total'], TELEGRAPH_LIMIT)}</b>"
            )
            if method == "apitrend":
                msg += f" <b>trending result(s)\nTorrent Site:- <i>{SITES.get(site)}</i></b>"
            elif method == "apirecent":
                msg += (
                    f" <b>recent result(s)\nTorrent Site:- <i>{SITES.get(site)}</i></b>"
                )
            else:
                msg += f" <b>result(s) for <i>{key}</i>\nTorrent Site:- <i>{SITES.get(site)}</i></b>"
            search_results = search_results["data"]
        except Exception as e:
            await edit_message(message, str(e))
            return
    else:
        LOGGER.info(f"PLUGINS Searching: {key} from {site}")
        search = await TorrentManager.qbittorrent.search.start(
            pattern=key, plugins=[site], category="all"
        )
        search_id = search.id
        while True:
            result_status = await TorrentManager.qbittorrent.search.status(search_id)
            status = result_status[0].status
            if status != "Running":
                break
        dict_search_results = await TorrentManager.qbittorrent.search.results(
            id=search_id, limit=TELEGRAPH_LIMIT
        )
        search_results = dict_search_results.results
        total_results = dict_search_results.total
        if total_results == 0:
            await edit_message(
                message,
                "<b>✦ NO RESULTS FOUND</b>\n"
                f"<i>Query</i> : <code>{escape(str(key))}</code>\n"
                f"<i>Source</i> : <code>{escape(site.capitalize())}</code>",
            )
            return
        msg = (
            "<b>✦ TORRENT SEARCH</b>\n"
            f"<b>{min(total_results, TELEGRAPH_LIMIT)}</b>"
        )
        msg += f" <b>result(s) for <i>{key}</i>\nTorrent Site:- <i>{site.capitalize()}</i></b>"
        await TorrentManager.qbittorrent.search.delete(search_id)
    link = await get_result(search_results, key, message, method)
    buttons = ButtonMaker()
    buttons.url_button("🔎 VIEW", link, style=ButtonStyle.PRIMARY)
    button = buttons.build_menu(1)
    await edit_message(message, msg, button)


async def get_result(search_results, key, message, method):
    telegraph_content = []
    if method == "apirecent":
        msg = "<h4>API Recent Results</h4>"
    elif method == "apisearch":
        msg = f"<h4>API Search Result(s) For {key}</h4>"
    elif method == "apitrend":
        msg = "<h4>API Trending Results</h4>"
    else:
        msg = f"<h4>PLUGINS Search Result(s) For {key}</h4>"
    for index, result in enumerate(search_results, start=1):
        if method.startswith("api"):
            try:
                if "name" in result.keys():
                    msg += f"<code><a href='{result['url']}'>{escape(result['name'])}</a></code><br>"
                if "torrents" in result.keys():
                    for subres in result["torrents"]:
                        msg += f"<b>Quality: </b>{subres['quality']} | <b>Type: </b>{subres['type']} | "
                        msg += f"<b>Size: </b>{subres['size']}<br>"
                        if "torrent" in subres.keys():
                            msg += f"<a href='{subres['torrent']}'>Direct Link</a><br>"
                        elif "magnet" in subres.keys():
                            msg += "<b>Share Magnet to</b> "
                            msg += f"<a href='http://t.me/share/url?url={subres['magnet']}'>Telegram</a><br>"
                    msg += "<br>"
                else:
                    msg += f"<b>Size: </b>{result['size']}<br>"
                    try:
                        msg += f"<b>Seeders: </b>{result['seeders']} | <b>Leechers: </b>{result['leechers']}<br>"
                    except Exception:
                        pass
                    if "torrent" in result.keys():
                        msg += f"<a href='{result['torrent']}'>Direct Link</a><br><br>"
                    elif "magnet" in result.keys():
                        msg += "<b>Share Magnet to</b> "
                        msg += f"<a href='http://t.me/share/url?url={quote(result['magnet'])}'>Telegram</a><br><br>"
                    else:
                        msg += "<br>"
            except Exception:
                continue
        else:
            msg += f"<a href='{result.descrLink}'>{escape(result.fileName)}</a><br>"
            msg += f"<b>Size: </b>{get_readable_file_size(result.fileSize)}<br>"
            msg += f"<b>Seeders: </b>{result.nbSeeders} | <b>Leechers: </b>{result.nbLeechers}<br>"
            link = result.fileUrl
            if link.startswith("magnet:"):
                msg += f"<b>Share Magnet to</b> <a href='http://t.me/share/url?url={quote(link)}'>Telegram</a><br><br>"
            else:
                msg += f"<a href='{link}'>Direct Link</a><br><br>"

        if len(msg.encode("utf-8")) > 39000:
            telegraph_content.append(msg)
            msg = ""

        if index == TELEGRAPH_LIMIT:
            break

    if msg != "":
        telegraph_content.append(msg)

    await edit_message(
        message, f"<b>Creating</b> {len(telegraph_content)} <b>Telegraph pages.</b>"
    )
    path = [
        (
            await telegraph.create_page(
                title="Mirror-leech-bot Torrent Search", content=content
            )
        )["path"]
        for content in telegraph_content
    ]
    if len(path) > 1:
        await edit_message(
            message, f"<b>Editing</b> {len(telegraph_content)} <b>Telegraph pages.</b>"
        )
        await telegraph.edit_telegraph(path, telegraph_content)
    return f"https://telegra.ph/{path[0]}"


def api_buttons(user_id, method):
    buttons = ButtonMaker()
    for data, name in SITES.items():
        buttons.data_button(name, f"torser {user_id} {data} {method}")
    buttons.data_button("✕ CANCEL", f"torser {user_id} cancel")
    return buttons.build_menu(2)


async def plugin_buttons(user_id):
    buttons = ButtonMaker()
    if not PLUGINS:
        pl = await TorrentManager.qbittorrent.search.plugins()
        for i in pl:
            PLUGINS.append(i.name)
    for siteName in PLUGINS:
        buttons.data_button(
            siteName.capitalize(), f"torser {user_id} {siteName} plugin"
        )
    buttons.data_button("All", f"torser {user_id} all plugin")
    buttons.data_button("✕ CANCEL", f"torser {user_id} cancel")
    return buttons.build_menu(2)


@new_task
async def torrent_search(_, message):
    if Config.DISABLE_SEARCH:
        await send_message(
            message,
            "<b>✦ SEARCH UNAVAILABLE</b>\n"
            "<i>Torrent search is currently disabled by the bot owner.</i>",
        )
        return
    key = message.text.split()
    if jackett_enabled() and (len(key) > 1 or SITES is None):
        await jackett_search(message)
        return
    user_id = message.from_user.id
    buttons = ButtonMaker()
    if SITES is None and not Config.SEARCH_PLUGINS:
        await send_message(
            message, "No API link or search PLUGINS added for this function"
        )
    elif len(key) == 1 and SITES is None:
        await send_message(
            message,
            "<b>✦ TORRENT SEARCH</b>\n"
            "<i>Send a search term together with the command.</i>",
        )
    elif len(key) == 1:
        buttons.data_button("Trending", f"torser {user_id} apitrend")
        buttons.data_button("Recent", f"torser {user_id} apirecent")
        buttons.data_button("✕ CANCEL", f"torser {user_id} cancel")
        button = buttons.build_menu(2)
        await send_message(
            message,
            "<b>✦ DISCOVER TORRENTS</b>\n"
            "<i>Choose a discovery feed, or send a search term with the command.</i>",
            button,
        )
    elif SITES is not None and Config.SEARCH_PLUGINS:
        buttons.data_button("Api", f"torser {user_id} apisearch")
        buttons.data_button("Plugins", f"torser {user_id} plugin")
        buttons.data_button("✕ CANCEL", f"torser {user_id} cancel")
        button = buttons.build_menu(2)
        await send_message(
            message,
            "<b>✦ SEARCH ENGINE</b>\n"
            "<i>Choose how Amaterasu should search.</i>",
            button,
        )
    elif SITES is not None:
        button = api_buttons(user_id, "apisearch")
        await send_message(
            message,
            "<b>✦ SEARCH SOURCE</b>\n<i>Choose an API source.</i>",
            button,
        )
    else:
        button = await plugin_buttons(user_id)
        await send_message(
            message,
            "<b>✦ SEARCH SOURCE</b>\n<i>Choose a qBittorrent plugin.</i>",
            button,
        )


@new_task
async def torrent_search_update(client, query):
    data = query.data.split()
    if len(data) > 1 and "_" in data[1]:
        # Jackett sessions use "<user_id>_<message_id>" ids.
        await jackett_search_update(client, query)
        return
    user_id = query.from_user.id
    message = query.message
    key = message.reply_to_message.text.split(maxsplit=1)
    key = key[1].strip() if len(key) > 1 else None
    data = query.data.split()
    if user_id != int(data[1]):
        await query.answer("Not Yours!", show_alert=True)
    elif data[2].startswith("api"):
        await query.answer()
        button = api_buttons(user_id, data[2])
        await edit_message(
            message, "<b>✦ SEARCH SOURCE</b>\n<i>Choose an API source.</i>", button
        )
    elif data[2] == "plugin":
        await query.answer()
        button = await plugin_buttons(user_id)
        await edit_message(
            message,
            "<b>✦ SEARCH SOURCE</b>\n"
            "<i>Choose a qBittorrent plugin.</i>",
            button,
        )
    elif data[2] != "cancel":
        await query.answer()
        site = data[2]
        method = data[3]
        if method.startswith("api"):
            if key is None:
                if method == "apirecent":
                    endpoint = "Recent"
                elif method == "apitrend":
                    endpoint = "Trending"
                await edit_message(
                    message,
                    f"<b>Listing {endpoint} Items...\nTorrent Site:- <i>{SITES.get(site)}</i></b>",
                )
            else:
                await edit_message(
                    message,
                    f"<b>Searching for <i>{key}</i>\nTorrent Site:- <i>{SITES.get(site)}</i></b>",
                )
        else:
            await edit_message(
                message,
                f"<b>Searching for <i>{key}</i>\nTorrent Site:- <i>{site.capitalize()}</i></b>",
            )
        await search(key, site, message, method)
    else:
        await query.answer()
        await edit_message(
            message,
            "<b>✦ SEARCH CANCELLED</b>\n<i>No search was performed.</i>",
        )

