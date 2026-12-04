"""Staged qBittorrent, Seedr.cc and AllDebrid engines."""

import asyncio
import hashlib
from types import SimpleNamespace

import pytest

from bot.core.config_manager import Config
from bot.helper.ext_utils.exceptions import DirectDownloadLinkException
from bot.helper.mirror_leech_utils.download_utils import alldebrid_resolver as ad
from bot.helper.mirror_leech_utils.download_utils.staged_qbit_planner import (
    StagedFile,
    normalize_storage_percent,
    plan_batch,
    preflight_error,
    usable_space,
)

GB = 1024**3


def run(coro):
    return asyncio.run(coro)


# ── staged planner ─────────────────────────────────────────────────────────


def test_storage_percent_is_clamped_and_defaults_on_bad_input():
    assert normalize_storage_percent(30) == 30
    assert normalize_storage_percent(250) == 100
    assert normalize_storage_percent(0) == 50
    assert normalize_storage_percent("x") == 50
    assert usable_space(10 * GB, 50) == 5 * GB
    assert usable_space(-5, 50) == 0


def test_plan_batch_keeps_torrent_order_and_skips_files_that_do_not_fit():
    files = [
        StagedFile(0, "a", 4 * GB),
        StagedFile(1, "b", 3 * GB),
        StagedFile(2, "c", 2 * GB),
        StagedFile(3, "d", 1 * GB),
    ]
    batch = plan_batch(files, 6 * GB)
    assert [f.index for f in batch] == [0, 2]
    assert plan_batch(files, GB // 2) == []


def test_preflight_rejects_unselected_oversized_and_unsplittable_files():
    files = [StagedFile(0, "small", GB), StagedFile(1, "big", 5 * GB)]
    assert preflight_error([], 10 * GB) == "No torrent files are selected."
    assert "big" in preflight_error(files, 4 * GB)
    assert "upload destination" in preflight_error(files, 10 * GB, 2 * GB)
    assert preflight_error(files, 10 * GB, 8 * GB) == ""


def test_staged_status_merges_completed_and_active_bytes():
    from bot.helper.mirror_leech_utils.status_utils.staged_qbit_status import (
        StagedQbitStatus,
    )

    coordinator = SimpleNamespace(
        phase="Downloading batch",
        completed_bytes=2 * GB,
        current_bytes=GB,
        total_bytes=4 * GB,
        active_uploader=None,
        files=[1, 2, 3, 4],
        completed_files=2,
        speed=0,
        hash="abcdef0123456789",
    )
    listener = SimpleNamespace(name="Show", is_leech=True, staged_drive_root="")
    status = StagedQbitStatus(listener, coordinator)
    assert status.progress() == "75.0%"
    assert status.name() == "[Downloading batch | Files: 2/4] Show"
    assert status.gid() == "abcdef012345"
    assert status.eta() == "-"
    coordinator.phase = "Uploading batch"
    assert status.progress() == "50.0%"


# ── AllDebrid ──────────────────────────────────────────────────────────────


def test_alldebrid_key_falls_back_to_debrid_link_ad_prefix(monkeypatch):
    monkeypatch.setattr(Config, "ALLDEBRID_API_KEY", "", raising=False)
    monkeypatch.setattr(Config, "DEBRID_LINK_API", "ad: shared ")
    assert ad._ensure_api_key() == "shared"
    monkeypatch.setattr(Config, "ALLDEBRID_API_KEY", "own", raising=False)
    assert ad._ensure_api_key() == "own"
    monkeypatch.setattr(Config, "ALLDEBRID_API_KEY", "", raising=False)
    monkeypatch.setattr(Config, "DEBRID_LINK_API", "rd:other")
    with pytest.raises(DirectDownloadLinkException, match="not configured"):
        ad._ensure_api_key()


def test_alldebrid_file_tree_paths_are_folders_for_the_direct_listener():
    tree = [
        {"n": "Show", "e": [{"n": "S01", "e": [{"n": "ep1.mkv", "s": 5, "l": "L1"}]}]},
        {"n": "readme.txt", "s": "2", "l": "L2"},
        "junk",
    ]
    assert ad._flatten_files(tree) == [
        {"filename": "ep1.mkv", "path": "Show/S01", "size": 5, "link": "L1"},
        {"filename": "readme.txt", "path": "", "size": 2, "link": "L2"},
    ]


def test_alldebrid_magnet_canonicalisation_and_errors():
    magnet = "magnet:?xt=urn:btih:ABCDEF&dn=My%20Show&tr=udp://x"
    assert ad._extract_infohash(magnet) == "abcdef"
    assert ad._canonicalize_magnet(magnet) == "magnet:?xt=urn:btih:abcdef&dn=My%20Show"
    assert ad._canonicalize_magnet("not a magnet") == "not a magnet"
    assert ad._api_error_message({"code": "LINK_DOWN"}, "u") == (
        "AllDebrid: the file is no longer available (LINK_DOWN) for u"
    )


def _patch_magnet_api(monkeypatch, statuses, files=None):
    calls = {"deleted": [], "status": 0}

    async def get_magnet_status(magnet_id):
        status = statuses[min(calls["status"], len(statuses) - 1)]
        calls["status"] += 1
        return status

    async def get_magnet_files(magnet_id):
        return files or []

    async def unlock(link):
        return {"link": f"https://cdn/{link}"}

    async def delete_magnet(magnet_id):
        calls["deleted"].append(magnet_id)
        return True

    async def no_sleep(_):
        return None

    monkeypatch.setattr(ad, "get_magnet_status", get_magnet_status)
    monkeypatch.setattr(ad, "get_magnet_files", get_magnet_files)
    monkeypatch.setattr(ad, "_unlock_alldebrid_link", unlock)
    monkeypatch.setattr(ad, "delete_magnet", delete_magnet)
    monkeypatch.setattr(ad, "sleep", no_sleep)
    return calls


def test_alldebrid_magnet_resolves_to_direct_download_contents(monkeypatch):
    files = [
        {"filename": "a.mkv", "path": "Show", "size": 10, "link": "f1"},
        {"filename": "b.mkv", "path": "Show", "size": 20, "link": ""},
    ]
    calls = _patch_magnet_api(
        monkeypatch, [{"statusCode": 1}, {"statusCode": 4}], files=files
    )
    result = run(ad._wait_and_resolve(7, "Show", 99, no_seed_timeout=0))
    assert result == {
        "magnet_id": 7,
        "title": "Show",
        "total_size": 10,
        "contents": [
            {
                "filename": "a.mkv",
                "path": "Show",
                "url": "https://cdn/f1",
                "size": 10,
                "headers": {},
            }
        ],
    }
    assert calls["deleted"] == []


def test_alldebrid_dead_magnet_is_reported_and_removed(monkeypatch):
    calls = _patch_magnet_api(monkeypatch, [{"statusCode": 15}])
    with pytest.raises(DirectDownloadLinkException, match="dead"):
        run(ad._wait_and_resolve(9, "x", 0, no_seed_timeout=0))
    assert calls["deleted"] == [9]


def test_alldebrid_cancel_stops_polling_and_removes_magnet(monkeypatch):
    calls = _patch_magnet_api(monkeypatch, [{"statusCode": 1}])
    with pytest.raises(DirectDownloadLinkException, match="cancelled"):
        run(ad._wait_and_resolve(3, "x", 0, is_cancelled=lambda: True))
    assert calls["deleted"] == [3]


# ── Seedr ──────────────────────────────────────────────────────────────────


def test_seedr_folder_matching_and_progress_scales():
    from bot.helper.mirror_leech_utils.download_utils.seedr_download import (
        _match_folder,
        _torrent_progress,
    )

    folders = [{"id": 1, "name": "Old"}, {"id": 2, "name": "New"}]
    assert _match_folder(folders, {"New"}, {1}, False)["id"] == 2
    assert _match_folder(folders, set(), {1}, True)["id"] == 2
    assert _match_folder(folders, set(), {1}, False) is None
    assert _torrent_progress({"progress": 0.5}) == 50.0
    assert _torrent_progress({"progress": 40}) == 40.0
    assert _torrent_progress({"progress": 0, "size": 100, "downloaded": 75}) == 75.0


@pytest.mark.parametrize(
    ("response", "message"),
    [
        ({"result": "queue_full_added_to_wishlist"}, "queue is full"),
        ({"error": "invalid magnet"}, "Invalid magnet"),
        ({"result": False, "code": 500}, "add torrent failed"),
    ],
)
def test_seedr_add_torrent_maps_api_errors(monkeypatch, response, message):
    from bot.core.seedr_client import SeedrClient

    client = SeedrClient("e", "p")

    async def fake_api(func, payload):
        return response

    monkeypatch.setattr(client, "_api", fake_api)
    with pytest.raises(ValueError, match=message):
        run(client.add_torrent("magnet:?xt=urn:btih:abc"))


def test_seedr_add_torrent_returns_id_on_success(monkeypatch):
    from bot.core.seedr_client import SeedrClient

    client = SeedrClient("e", "p")

    async def fake_api(func, payload):
        assert func == "add_torrent"
        return {"result": True, "user_torrent_id": 12, "title": "T"}

    monkeypatch.setattr(client, "_api", fake_api)
    assert run(client.add_torrent("magnet:?xt=urn:btih:abc"))["user_torrent_id"] == 12


def test_torrent_file_converts_to_magnet_with_trackers():
    from bot.helper.ext_utils.links_utils import get_magnet_from_torrent

    info = b"d6:lengthi5e4:name4:test12:piece lengthi16e6:pieces0:e"
    data = (
        b"d8:announce11:udp://t/ann13:announce-listll11:udp://t/ann"
        b"el9:udp://t2eee4:info" + info + b"e"
    )
    magnet = get_magnet_from_torrent(data)
    assert magnet.startswith(
        f"magnet:?xt=urn:btih:{hashlib.sha1(info, usedforsecurity=False).hexdigest()}&dn=test"
    )
    assert magnet.count("&tr=") == 2
    with pytest.raises(ValueError):
        get_magnet_from_torrent(b"not bencode")


# ── wiring ─────────────────────────────────────────────────────────────────


def test_new_flags_are_switches_and_commands_are_registered():
    from bot.helper.ext_utils.bot_utils import arg_parser
    from bot.helper.ext_utils.help_messages import MIRROR_HELP_DICT, get_bot_commands
    from bot.helper.telegram_helper.bot_commands import BotCommands

    args = {"-ad": False, "-seedr": False, "-n": "", "link": ""}
    arg_parser(["magnet:?xt=urn:btih:abc", "-ad", "-seedr", "-n", "x"], args)
    assert args["-ad"] is True and args["-seedr"] is True and args["-n"] == "x"
    assert args["link"] == "magnet:?xt=urn:btih:abc"

    described = get_bot_commands()
    for key in ("QbStreamMirror", "QbStreamLeech", "SeedrLink", "SeedrClean"):
        assert getattr(BotCommands, f"{key}Command")
        assert key in described
    assert "AllDebrid" in MIRROR_HELP_DICT and "Seedr" in MIRROR_HELP_DICT


def test_new_config_defaults():
    from bot.core.config_manager import DEFAULT_CONFIG

    assert DEFAULT_CONFIG["STAGED_TORRENT_STORAGE_PERCENT"] == 50
    assert DEFAULT_CONFIG["ALLDEBRID_NO_SEED_TIMEOUT"] == 180
    assert DEFAULT_CONFIG["SEEDR_LIMIT"] == 0
    assert DEFAULT_CONFIG["DISABLE_SEEDR"] is False
