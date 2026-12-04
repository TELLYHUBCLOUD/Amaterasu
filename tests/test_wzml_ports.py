import ast
import asyncio
import io
import sys
import zipfile
from pathlib import Path
from time import monotonic, time
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from bot.helper.ext_utils.stream_links import (
    link_gone,
    merge_blocker,
    merge_parts,
    order_parts,
    parse_stream_args,
    timeline,
    token_of,
    uses_extras,
)
from web.security import make_route_token

ROOT = Path(__file__).parents[1]
WSERVER = ROOT / "web" / "wserver.py"


# FileToLink extras: argument parsing


def test_stream_args_parse_ttl_merge_cover_and_delete():
    args = parse_stream_args(
        ["-m", "-ttl", "1d2h3m", "-t", "https://img.example/cover.jpg", "My", "Show"]
    )
    assert args["merge"] and args["ttl"] == 86400 + 7200 + 180
    assert args["poster"] == "https://img.example/cover.jpg"
    assert args["name"] == "My Show"
    assert uses_extras(args)

    link = parse_stream_args(["https://t.me/c/123/10-12", "-d"])
    assert link["link"] == "https://t.me/c/123/10-12" and link["delete"]
    # A bad ttl value is not swallowed; it stays part of the name.
    assert parse_stream_args(["-ttl", "soon"])["ttl"] == 0
    assert not uses_extras(parse_stream_args(["episode", "one"]))


def test_token_of_takes_only_the_last_path_segment():
    assert token_of("https://x.example/watch/rAbC123?list=pl") == "rAbC123"
    assert token_of("https://x.example/stream/1/2/file.mkv") is None
    assert token_of("../../etc") is None


def test_link_gone_reports_deleted_and_expired_only():
    now = time()
    assert link_gone(None) is None
    assert link_gone({"exp": None, "deleted": False}) is None
    assert link_gone({"exp": now + 60}, now) is None
    assert link_gone({"exp": now - 1}, now) == "expired"
    assert link_gone({"exp": now + 60, "deleted": True}, now) == "deleted"


# Merged playback timeline


def test_split_parts_are_ordered_by_part_number():
    names = ["Show.part003.mkv", "Show.part001.mkv", "Show.part002.mkv"]
    ordered, split = order_parts(names, lambda name: name)
    assert split and ordered == sorted(names)

    gapped = ["Show.part001.mkv", "Show.part003.mkv"]
    assert order_parts(gapped, lambda name: name) == (gapped, False)


def test_merged_timeline_drops_the_split_overlap():
    starts, total = timeline([100, 100, 50], [0, 3, 3])
    assert starts == [0, 100, 197] and total == 244

    items = [{"token": f"r{i}", "name": f"p{i}"} for i in range(3)]
    parts, total = merge_parts(items, [100, 100, 50], [0, 3, 3])
    assert total == 244
    assert [(p["start"], p["span"], p["trim"]) for p in parts] == [
        (0, 100, 0),
        (100, 97, 3),
        (197, 47, 3),
    ]


def test_merge_is_refused_for_gaps_and_documents():
    video = SimpleNamespace(mime_type="video/x-matroska", duration=60)
    document = SimpleNamespace(mime_type="video/x-matroska", duration=0)
    name = lambda item: item[0]  # noqa: E731
    assert "INCOMPLETE" in merge_blocker([("a", video)], 2, name)
    assert "NO DURATION" in merge_blocker([("a", video), ("b", document)], 2, name)
    assert merge_blocker([("a", video), ("b", video)], 2, name) is None


# Expired links on web routes


def _load(names, namespace):
    tree = ast.parse(WSERVER.read_text(encoding="utf-8"))
    wanted = [
        node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name in names
    ]
    exec(compile(ast.Module(wanted, type_ignores=[]), str(WSERVER), "exec"), namespace)
    return namespace


@pytest.fixture
def links_db(monkeypatch):
    records = {}
    db = ModuleType("bot.helper.ext_utils.db_handler")
    db.database = SimpleNamespace(
        get_filetolink_link=AsyncMock(side_effect=lambda token: records.get(token))
    )
    monkeypatch.setitem(sys.modules, "bot.helper.ext_utils.db_handler", db)
    return records


@pytest.mark.asyncio
async def test_expired_and_deleted_links_answer_410(links_db):
    ns = _load(
        {"_link_record", "_require_live_link"},
        {
            "HTTPException": HTTPException,
            "make_route_token": make_route_token,
            "monotonic": monotonic,
            "_web_secret": lambda: "secret",
            "_link_record_cache": {},
            "_LINK_RECORD_TTL": 0,
        },
    )
    token = make_route_token("secret", "stream", -1001, 7)
    assert await ns["_require_live_link"](-1001, 7) is None

    links_db[token] = {"exp": int(time()) - 5}
    with pytest.raises(HTTPException) as gone:
        await ns["_require_live_link"](-1001, 7)
    assert gone.value.status_code == 410

    links_db[token] = {"exp": None, "deleted": True}
    with pytest.raises(HTTPException) as gone:
        await ns["_require_live_link"](-1001, 7)
    assert gone.value.status_code == 410 and "deleted" in gone.value.detail


def test_every_route_serving_a_link_checks_its_lifetime():
    tree = ast.parse(WSERVER.read_text(encoding="utf-8"))
    routes = {
        "media_tracks",
        "media_poster",
        "companion_subtitle",
        "embedded_subtitle",
        "watch_media",
        "stream_media",
    }
    checked = set()
    for node in tree.body:
        if isinstance(node, ast.AsyncFunctionDef) and node.name in routes:
            calls = {
                call.func.id
                for call in ast.walk(node)
                if isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
            }
            if "_require_live_link" in calls:
                checked.add(node.name)
    assert checked == routes


@pytest.mark.asyncio
async def test_expired_playlist_archive_answers_410(monkeypatch):
    import web
    from web import filetolink_routes as routes

    playlist = {"items": [], "exp": int(time()) - 1}
    db = ModuleType("bot.helper.ext_utils.db_handler")
    db.database = SimpleNamespace(get_filetolink_playlist=AsyncMock(return_value=playlist))
    monkeypatch.setitem(sys.modules, "bot.helper.ext_utils.db_handler", db)
    server = SimpleNamespace(_web_secret=lambda: "secret")
    monkeypatch.setitem(sys.modules, "web.wserver", server)
    monkeypatch.setattr(web, "wserver", server, raising=False)
    with pytest.raises(HTTPException) as gone:
        await routes._playlist("abcdefgh12")
    assert gone.value.status_code == 410


# mem_guard


@pytest.mark.asyncio
async def test_budget_blocks_until_memory_is_released():
    from bot.helper.ext_utils.mem_guard import Budget

    budget = Budget()
    budget.resize(100)
    assert await budget.reserve(80) == 80
    waiter = asyncio.create_task(budget.reserve(40))
    await asyncio.sleep(0.01)
    assert not waiter.done()
    await budget.release(80)
    assert await asyncio.wait_for(waiter, 1) == 40
    assert budget.stats()["waits"] == 1 and budget.peak == 80
    # One oversized request still runs alone instead of deadlocking.
    await budget.release(40)
    assert await budget.reserve(500) == 500


def test_trim_caches_reports_freed_bytes(monkeypatch):
    from bot.helper.ext_utils import mem_guard

    monkeypatch.setattr(mem_guard, "_caches", {})
    cache = {"a": b"x" * 10, "b": b"y" * 30}

    def trim(aggressive):
        cache.clear() if aggressive else cache.pop("a", None)

    mem_guard.register_cache("test", lambda: sum(map(len, cache.values())), trim)
    mem_guard.register_cache("broken", lambda: 1 / 0, lambda aggressive: 1 / 0)
    assert mem_guard.trim_caches() == 10
    assert mem_guard.trim_caches(aggressive=True) == 30
    assert mem_guard.cache_sizes() == {"test": 0, "broken": 0}


# Plugin installer and manifest


def _zip(path, members):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        for name, data in members.items():
            bundle.writestr(name, data)
    path.write_bytes(buffer.getvalue())
    return path


@pytest.mark.parametrize("name", ["../evil.py", "a/../../evil.py", "/abs.py", "C:/x.py", "~/x"])
def test_installer_rejects_paths_outside_the_target(tmp_path, name):
    from bot.core.plugin_installer import InstallError, safe_target

    with pytest.raises(InstallError):
        safe_target(tmp_path.resolve(), name)


def test_zip_with_traversal_extracts_nothing(tmp_path):
    from bot.core.plugin_installer import InstallError, extract_archive

    archive = _zip(tmp_path / "p.zip", {"ok/a.py": "x", "../escape.py": "boom"})
    with pytest.raises(InstallError):
        extract_archive(archive, tmp_path / "out")
    assert not (tmp_path / "escape.py").exists()
    assert not (tmp_path / "out" / "ok" / "a.py").exists()


def test_zip_over_the_unpacked_limit_is_refused(tmp_path, monkeypatch):
    from bot.core import plugin_installer

    monkeypatch.setattr(plugin_installer, "MAX_UNPACKED", 10)
    archive = _zip(tmp_path / "big.zip", {"a.py": "x" * 64})
    with pytest.raises(plugin_installer.InstallError):
        plugin_installer.extract_archive(archive, tmp_path / "out")
    ok = _zip(tmp_path / "small.zip", {"pkg/a.py": "x"})
    monkeypatch.setattr(plugin_installer, "MAX_UNPACKED", 1024)
    assert (plugin_installer.extract_archive(ok, tmp_path / "ok") / "pkg" / "a.py").is_file()


def test_github_specs_and_index_shapes():
    from bot.core.plugin_installer import InstallError, github_archive_url, index_problem

    assert github_archive_url("https://github.com/o/r/tree/dev") == (
        "https://codeload.github.com/o/r/tar.gz/refs/heads/dev"
    )
    assert github_archive_url("o/r@v2").endswith("/o/r/tar.gz/refs/heads/v2")
    with pytest.raises(InstallError):
        github_archive_url("just-a-name")
    assert index_problem({"plugins": []}) == ""
    assert "SCHEMA" in index_problem({"$schema": "x", "properties": {}})
    assert index_problem("nope")


def test_bundled_index_lists_valid_plugin_folders():
    import json

    index = json.loads((ROOT / "plugins" / "index.json").read_text(encoding="utf-8"))
    names = {item["id"] for item in index["plugins"]}
    assert names == {"anilist", "mydramalist"}
    for name in names:
        assert (ROOT / "plugins" / name / "wzml_plugin.yml").is_file()


def test_manifest_validation():
    from bot.core.plugin_manager import PluginManifest

    manifest = PluginManifest.from_dict(
        {"name": "demo", "version": "1.0", "commands": ["hello", {"bad": 1}]}
    )
    assert manifest.entry == "demo.py"
    assert [(c.name, c.handler) for c in manifest.commands] == [("hello", "hello_command")]
    for bad in ({"name": "Bad-Name", "version": "1"}, {"name": "demo"}, ["demo"]):
        with pytest.raises(ValueError):
            PluginManifest.from_dict(bad)


@pytest.mark.asyncio
async def test_legacy_single_file_plugin_still_loads(tmp_path, monkeypatch):
    from bot.core import plugin_manager as pm

    (tmp_path / "hello_plugin.py").write_text(
        "from bot.core.plugin_manager import PluginBase, PluginInfo\n"
        "class Hello(PluginBase):\n"
        "    PLUGIN_INFO = PluginInfo(name='hello_plugin', version='1', author='a',\n"
        "        description='d', commands=['hello'])\n"
        "async def hello_command(client, message):\n"
        "    return 'hi'\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(pm.PluginManager, "_resolve_dir", staticmethod(lambda: tmp_path))
    manager = pm.PluginManager()
    monkeypatch.setattr(manager, "_attach", lambda rec: True)
    monkeypatch.setattr(manager, "_refresh_commands", lambda: None)
    assert "hello_plugin" in manager.legacy_names()
    ok, err = await manager.load("hello_plugin", enabled=True)
    assert ok, err
    record = manager.records["hello_plugin"]
    assert record.legacy and [c.name for c in record.manifest.commands] == ["hello"]
    assert (await manager.unload("hello_plugin"))[0]


# Uptime Kuma heartbeat


@pytest.mark.asyncio
async def test_kuma_heartbeat_pings_and_cancels_cleanly(monkeypatch):
    from bot.helper.ext_utils import kuma_heartbeat as kuma

    pinged = asyncio.Event()

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, timeout):
            assert url == "https://kuma.example/push"
            pinged.set()

    monkeypatch.setattr(kuma.Config, "KUMA_URL", "https://kuma.example/push", raising=False)
    monkeypatch.setattr(kuma.httpx, "AsyncClient", FakeClient)
    task = asyncio.create_task(kuma.kuma_heartbeat())
    await asyncio.wait_for(pinged.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    monkeypatch.setattr(kuma.Config, "KUMA_URL", "", raising=False)
    assert await kuma.kuma_heartbeat() is None
