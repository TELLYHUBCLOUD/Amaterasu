"""Tests for stop-duplicate checks (min size, -ssd/-dup, rclone branch).

``stop_duplicate_check`` is extracted with ``ast`` so the bot package is never
imported; rc_search and cmd_exec are faked through ``sys.modules``. No network.
"""

import ast
import asyncio
import re
import sys
import types
from html import escape
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote, urljoin

import pytest

ROOT = Path(__file__).parents[1]
TM = "bot/helper/ext_utils/task_manager.py"


def _fresh_namespace(drive_calls, drive_result=(None, 0)):
    source = (ROOT / TM).read_text(encoding="utf-8")
    nodes = [
        node
        for node in ast.parse(source).body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name in {"stop_duplicate_check", "_rclone_stop_duplicate_check"}
    ]

    class FakeDriveSearch:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def drive_list(self, name, dest, user_id):
            drive_calls.append((name, dest, user_id, self.kwargs))
            return drive_result

    async def sync_to_async(func, *args):
        return func(*args)

    async def get_telegraph_list(content):
        return f"button:{content}"

    links_src = (ROOT / "bot/helper/ext_utils/links_utils.py").read_text(encoding="utf-8")
    link_nodes = [
        n
        for n in ast.parse(links_src).body
        if isinstance(n, ast.FunctionDef) and n.name in {"is_gdrive_id", "is_rclone_path"}
    ]
    ns = {"re_match": re.match}
    exec(compile(ast.Module(link_nodes, type_ignores=[]), "links", "exec"), ns)
    namespace = {
        "__package__": "bot.helper.ext_utils",
        "__name__": "bot.helper.ext_utils.task_manager",
        "LOGGER": SimpleNamespace(info=lambda *a, **k: None),
        "Config": SimpleNamespace(
            STOP_DUPLICATE_MIN_SIZE=0,
            RCLONE_SERVE_URL="",
            RCLONE_USE_REMOTE_PREFIX=True,
        ),
        "BinConfig": SimpleNamespace(RCLONE_NAME="rclone"),
        "GoogleDriveSearch": FakeDriveSearch,
        "sync_to_async": sync_to_async,
        "get_telegraph_list": get_telegraph_list,
        "get_base_name": lambda n: n.rsplit(".", 1)[0],
        "get_readable_file_size": lambda s: f"{s}B",
        "is_gdrive_id": ns["is_gdrive_id"],
        "is_rclone_path": ns["is_rclone_path"],
        "escape": escape,
        "quote": quote,
        "urljoin": urljoin,
    }
    exec(compile(ast.Module(nodes, type_ignores=[]), TM, "exec"), namespace)
    return namespace


@pytest.fixture
def fake_rclone(monkeypatch):
    state = {"files": [], "remote": "gd:", "base": "", "cmds": []}
    rc = types.ModuleType("bot.modules.rc_search")
    rc.search_files = lambda: state["files"]
    rc.format_size = lambda size: f"{size} B"
    rc._remote = lambda: state["remote"]
    rc._base_path = lambda: state["base"]

    async def cmd_exec(cmd):
        state["cmds"].append(cmd)
        return "https://cloud.example/x", "", 0

    bu = types.ModuleType("bot.helper.ext_utils.bot_utils")
    bu.cmd_exec = cmd_exec
    for name in ("bot", "bot.modules", "bot.helper", "bot.helper.ext_utils"):
        pkg = types.ModuleType(name)
        pkg.__path__ = []
        monkeypatch.setitem(sys.modules, name, pkg)
    monkeypatch.setitem(sys.modules, "bot.modules.rc_search", rc)
    monkeypatch.setitem(sys.modules, "bot.helper.ext_utils.bot_utils", bu)
    return state


def _listener(**kw):
    base = dict(
        up_dest="1" * 33,
        is_leech=False,
        select=False,
        stop_duplicate=True,
        same_dir=None,
        user_dict={},
        size=0,
        name="Movie.mkv",
        compress=False,
        extract=False,
        is_clone=False,
        user_id=7,
        is_uphoster=False,
        is_yt=False,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def run(coro):
    return asyncio.run(coro)


def test_gdrive_path_unchanged():
    calls = []
    ns = _fresh_namespace(calls, ("tg", 3))
    msg, button = run(ns["stop_duplicate_check"](_listener(compress=True)))
    assert calls == [("Movie.mkv.zip", "1" * 33, 7, {"stop_dup": True, "no_multi": False})]
    assert msg == "File/Folder is already available in Drive.\nHere are 3 list results:"
    assert button == "button:tg"

    calls.clear()
    assert run(ns["stop_duplicate_check"](_listener(up_dest="mtp:" + "1" * 33))) == (False, None)
    assert run(ns["stop_duplicate_check"](_listener(stop_duplicate=False))) == (False, None)
    assert run(ns["stop_duplicate_check"](_listener(is_leech=True))) == (False, None)
    assert calls == []


def test_skip_flag_bypasses_check():
    calls = []
    ns = _fresh_namespace(calls, ("tg", 1))
    assert run(ns["stop_duplicate_check"](_listener(skip_stop_duplicate=True))) == (False, None)
    assert calls == []


def test_min_size_skip_user_overrides_config():
    calls = []
    ns = _fresh_namespace(calls, ("tg", 1))
    ns["Config"].STOP_DUPLICATE_MIN_SIZE = 100
    small = 50 * 1024 * 1024
    assert run(ns["stop_duplicate_check"](_listener(size=small))) == (False, None)
    assert calls == []
    # user 0 means check every size even when config sets a minimum
    msg, _ = run(
        ns["stop_duplicate_check"](
            _listener(size=small, user_dict={"STOP_DUPLICATE_MIN_SIZE": 0})
        )
    )
    assert msg and len(calls) == 1
    # big enough files are still checked
    msg, _ = run(ns["stop_duplicate_check"](_listener(size=200 * 1024 * 1024)))
    assert msg and len(calls) == 2


def test_rclone_branch_match(fake_rclone):
    fake_rclone["files"] = [
        {"Name": "movie.MKV", "Path": "Media/movie.MKV", "Size": 10, "IsDir": False},
        {"Name": "<b>x</b>", "Path": "Media/<b>x</b>", "IsDir": True},
        {"Name": "other.mkv", "Path": "other.mkv", "Size": 1},
    ]
    fake_rclone["base"] = "Media"
    ns = _fresh_namespace([])
    ns["Config"].RCLONE_SERVE_URL = "https://serve.example"
    msg, button = run(ns["stop_duplicate_check"](_listener(up_dest="gd:Media")))
    assert button is None
    assert "Duplicates Found:</b> 1" in msg
    assert "movie.MKV" in msg and "10 B" in msg
    assert 'href="https://serve.example/gd/Media/movie.MKV"' in msg
    assert 'href="https://cloud.example/x">Cloud Link' in msg
    assert fake_rclone["cmds"] == [
        ["rclone", "link", "--config", "rclone.conf", "gd:Media/movie.MKV"]
    ]

    msg, _ = run(ns["stop_duplicate_check"](_listener(up_dest="gd:Media", name="<b>x</b>")))
    assert "&lt;b&gt;x&lt;/b&gt;" in msg and "<b>x</b>" not in msg
    assert "Folder" in msg and 'Media/%3Cb%3Ex%3C/b%3E/"' in msg


def test_rclone_branch_no_match_and_non_rclone_dests(fake_rclone):
    fake_rclone["files"] = [{"Name": "Movie.mkv", "Path": "Movie.mkv"}]
    ns = _fresh_namespace([])
    assert run(ns["stop_duplicate_check"](_listener(up_dest="gd:", name="nope"))) == (False, None)
    assert run(ns["stop_duplicate_check"](_listener(up_dest="mega:"))) == (False, None)
    assert run(ns["stop_duplicate_check"](_listener(up_dest="gofile:", is_uphoster=True))) == (False, None)
    fake_rclone["remote"] = ""
    assert run(ns["stop_duplicate_check"](_listener(up_dest="gd:"))) == (False, None)
    assert fake_rclone["cmds"] == []


def test_flags_registered():
    bot_utils = (ROOT / "bot/helper/ext_utils/bot_utils.py").read_text(encoding="utf-8")
    assert '"-ssd"' in bot_utils and '"-dup"' in bot_utils
    for mod in ("mirror_leech", "clone", "ytdlp"):
        src = (ROOT / f"bot/modules/{mod}.py").read_text(encoding="utf-8")
        assert 'self.skip_stop_duplicate = args["-ssd"] or args["-dup"]' in src
    help_src = (ROOT / "bot/helper/ext_utils/help_messages.py").read_text(encoding="utf-8")
    assert help_src.count('"Skip-Duplicate": skip_duplicate') == 3
