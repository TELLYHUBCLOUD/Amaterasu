"""Per-user sealed sessions, the key vault and passphrase settings export."""

from json import loads
from unittest.mock import AsyncMock

import pytest

from bot import bot_loop, user_data
from bot.core.tg_client import UserSessionPool
from bot.helper.ext_utils import session_vault, settings_portal
from bot.helper.ext_utils.log_redact import redact_log_text
from bot.helper.ext_utils.session_crypt import BadPassphrase, SessionCrypt
from bot.helper.ext_utils.session_vault import KeyVault
from bot.helper.ext_utils.settings_portal import PortalError, SettingsPortal

SESSION = "A" * 351
UID = 777001


def run(coro):
    return bot_loop.run_until_complete(coro)


def test_seal_open_round_trip_and_record_holds_no_plaintext():
    record, key = run(SessionCrypt.seal("correct horse", UID, SESSION))
    assert SESSION not in str(record)
    assert record["kdf"] == "scrypt" and not SessionCrypt.needs_reseal(record)
    assert SessionCrypt.open_with(key, UID, record) == SESSION
    plain, _ = run(SessionCrypt.unseal("correct horse", UID, record))
    assert plain == SESSION


def test_wrong_passphrase_tamper_and_foreign_user_all_fail():
    record, key = run(SessionCrypt.seal("correct horse", UID, SESSION))
    with pytest.raises(BadPassphrase):
        run(SessionCrypt.unseal("wrong horse", UID, record))
    with pytest.raises(BadPassphrase):
        SessionCrypt.open_with(key, UID + 1, record)
    ct = bytearray(record["ct"].encode())
    ct[5] = ord("B") if ct[5] != ord("B") else ord("C")
    with pytest.raises(BadPassphrase):
        SessionCrypt.open_with(key, UID, {**record, "ct": ct.decode()})


def test_vault_expiry_and_purge_wipe_the_key():
    vault = KeyVault()
    key = bytearray(b"\x01" * 32)
    vault.put(UID, key, b"salt")
    assert vault.has(UID) and vault.ttl_left(UID) > 0
    vault._keys[UID].expires = 0
    assert vault.get(UID) is None
    assert key == bytearray(32)
    other = bytearray(b"\x02" * 32)
    vault.put(UID, other, b"salt")
    assert vault.purge(UID) and other == bytearray(32)
    assert not vault.purge(UID)


def test_vault_ensure_runs_one_unlock_for_concurrent_callers():
    vault = KeyVault()
    calls = []

    async def unlock():
        calls.append(1)
        key = bytearray(b"\x03" * 32)
        vault.put(UID, key, b"salt")
        return key

    async def both():
        from asyncio import gather

        return await gather(vault.ensure(UID, unlock), vault.ensure(UID, unlock))

    first, second = run(both())
    assert first == second and len(calls) == 1


def test_unlock_without_prompt_raises_session_locked(monkeypatch):
    monkeypatch.setitem(user_data, UID, {"USER_SESSION": {"salt": ""}})
    session_vault.vault.purge(UID)
    with pytest.raises(session_vault.SessionLocked):
        run(session_vault.UserSession.unlock(UID, prompt=False))


def test_pool_shares_one_client_per_user_and_drop_stops_it(monkeypatch):
    built = []

    class FakeClient:
        stopped = False

        async def stop(self):
            self.stopped = True

    async def fake_build(user_id, session_string):
        built.append(session_string)
        return FakeClient()

    monkeypatch.setattr(UserSessionPool, "_build", classmethod(lambda cls, u, s: fake_build(u, s)))

    async def session_cb():
        return SESSION

    async def scenario():
        async with UserSessionPool.borrow(UID, session_cb) as one:
            async with UserSessionPool.borrow(UID, session_cb) as two:
                assert one is two
        assert await UserSessionPool.drop(UID)
        return one

    client = run(scenario())
    assert built == [SESSION] and client.stopped
    assert UserSessionPool.active() == 0


def test_settings_export_skips_blocked_fields_and_import_refuses_them(monkeypatch):
    monkeypatch.setattr(
        settings_portal.database, "update_user_data", AsyncMock()
    )
    monkeypatch.setitem(
        user_data,
        UID,
        {"LEECH_PREFIX": "prefix-marker-xyz", "SUDO": True, "THUMBNAIL": "t.jpg", "VERIFY_TOKEN": "x"},
    )
    blob, count = run(SettingsPortal.export(UID, "export pass"))
    assert count == 1
    assert b"prefix-marker-xyz" not in blob and loads(blob)["kind"] == SettingsPortal.KIND

    with pytest.raises(BadPassphrase):
        run(SettingsPortal.restore(UID, blob, "nope"))

    # A crafted export carrying privileged fields must not grant them.
    record, _ = run(
        SessionCrypt.seal(
            "export pass",
            SessionCrypt.AAD_EXPORT,
            '{"SUDO": true, "AUTH": true, "TERABOX_COOKIE": "x", "LEECH_SUFFIX": "s"}',
        )
    )
    record["kind"] = SettingsPortal.KIND
    from json import dumps

    user_data[UID] = {}
    taken, refused = run(SettingsPortal.restore(UID, dumps(record), "export pass"))
    assert taken == 1 and refused == ["AUTH", "SUDO", "TERABOX_COOKIE"]
    assert user_data[UID] == {"LEECH_SUFFIX": "s"}

    with pytest.raises(PortalError):
        run(SettingsPortal.restore(UID, b"{}", "export pass"))


def test_log_redaction_hides_session_strings_and_passphrases():
    line = f"USER_SESSION_STRING = {SESSION} passphrase=hunter22 raw {SESSION}"
    out = redact_log_text(line)
    assert SESSION not in out and "hunter22" not in out
    assert "a normal path/to/file.mkv" == redact_log_text("a normal path/to/file.mkv")
