import asyncio
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest


def load_bridge():
    path = Path(__file__).parents[1] / "bot/helper/ext_utils/go_bridge.py"
    spec = importlib.util.spec_from_file_location("go_bridge_fixture", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.asyncio
async def test_go_bridge_uses_explicit_task_lifecycle(monkeypatch):
    bridge = load_bridge()
    paths = []
    task_id = None
    progress = []

    def request(req):
        nonlocal task_id
        paths.append((req.method, req.url.path))
        if req.method == "POST":
            task_id = req.headers["X-Amaterasu-Task-ID"]
            return httpx.Response(202, json={"id": task_id})
        if req.method == "DELETE":
            assert req.url.path == f"/v1/tasks/{task_id}"
            return httpx.Response(204)
        assert req.url.path == f"/v1/tasks/{task_id}/events"
        return httpx.Response(200, text=(
            'data: {"status":"running","processed_bytes":2,"total_bytes":3}\n\n'
            'data: {"status":"complete","result":3}\n\n'
        ))

    def client(_timeout):
        return httpx.AsyncClient(base_url="http://sidecar", transport=httpx.MockTransport(request))

    async def report(current, total):
        progress.append((current, total))

    monkeypatch.setattr(bridge, "go_client", client)
    assert await bridge.run_task("hyperdl", {}, report) == 3
    assert progress == [(2, 3)]
    assert [method for method, _ in paths] == ["POST", "GET", "DELETE"]


def test_go_bridge_keeps_unsupported_proxies_on_python():
    bridge = load_bridge()
    client = SimpleNamespace(bot_token="1:fixture", api_id=1, api_hash="hash",
                             proxy={"scheme": "socks5", "hostname": "localhost", "port": 1080})
    assert bridge.bot_auth(client)["proxy"]["host"] == "localhost"
    client.proxy["scheme"] = "http"
    assert bridge.bot_auth(client) is None


@pytest.mark.asyncio
async def test_go_bridge_preserves_small_upload_checksum(monkeypatch, tmp_path):
    bridge = load_bridge()
    client = SimpleNamespace(bot_token="1:fixture", api_id=1, api_hash="hash", proxy=None)
    source = tmp_path / "small.txt"
    source.write_text("fixture", encoding="utf-8")

    async def run_task(task, payload, progress):
        assert task == "hyperul"
        assert Path(payload["path"]) == source
        return {"id": 1, "parts": 1, "name": source.name, "md5_checksum": "fixture-checksum"}

    monkeypatch.setattr(bridge, "run_task", run_task)
    receipt = await bridge.upload_parts(client, str(source), None)
    assert isinstance(receipt, bridge.InputFile)
    assert receipt.md5_checksum == "fixture-checksum"


async def test_go_download_publishes_only_a_complete_file(monkeypatch, tmp_path):
    bridge = load_bridge()
    monkeypatch.setenv("AMATERASU_GO_SOCKET", "/tmp/go.sock")
    monkeypatch.setattr(bridge, "GO_TRANSFER_MIN_SIZE", 1)
    monkeypatch.setattr(bridge, "media_request", lambda *args: {"id": 1})
    written = {"size": 5}

    async def run_task(task, payload, progress):
        assert task == "hyperdl" and payload["sources"] == [{"id": 1}]
        Path(payload["path"]).write_bytes(b"x" * written["size"])
        return written["size"]

    monkeypatch.setattr(bridge, "run_task", run_task)
    client = SimpleNamespace()
    final = tmp_path / "movie.mkv"
    assert await bridge.download_file(client, "fid", 5, str(final), None) == str(final.absolute())
    assert final.read_bytes() == b"xxxxx"

    short = tmp_path / "short.mkv"
    written["size"] = 3
    assert await bridge.download_file(client, "fid", 5, str(short), None) is None
    assert not short.exists() and sorted(p.name for p in tmp_path.iterdir()) == ["movie.mkv"]

    monkeypatch.delenv("AMATERASU_GO_SOCKET")
    assert await bridge.download_file(client, "fid", 5, str(short), None) is None


async def test_go_watchdog_registers_again_after_restart_or_outage(monkeypatch):
    bridge = load_bridge()
    monkeypatch.setenv("AMATERASU_GO_SOCKET", "/tmp/go.sock")
    # startup, steady, restarted (uptime fell), steady, outage, back
    answers = iter([10, 15, 1, 6, None, 3, 8])
    registered = []

    class Done(Exception):
        pass

    def request(_req):
        uptime = next(answers, Done)
        if uptime is Done:
            raise Done
        if uptime is None:
            raise httpx.ConnectError("down")
        return httpx.Response(200, json={"uptime_seconds": uptime})

    monkeypatch.setattr(bridge, "go_client", lambda _timeout: httpx.AsyncClient(
        base_url="http://sidecar", transport=httpx.MockTransport(request)))

    async def reconfigure():
        registered.append(len(registered))

    watcher = asyncio.create_task(bridge.watch_go_engine(reconfigure, interval=0))
    with pytest.raises(Done):
        await asyncio.wait_for(watcher, 1)
    # first sight, after the restart, after the outage
    assert len(registered) == 3
