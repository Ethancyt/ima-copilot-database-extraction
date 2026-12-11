import asyncio
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed, InvalidStatus

import ima_desktop as desktop
import ima_protocol as protocol


class InstallationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.profile = self.root / "profile"
        self.state = self.root / "state"
        self.ext = self.profile / f"Default/Extensions/{desktop.EXTENSION_ID}/5.12.8_0"
        (self.ext / "assets").mkdir(parents=True)
        (self.ext / "manifest.json").write_text(json.dumps({"version": "5.12.8", "chrome_url_overrides": {"allknowledge": "index.html"}}))
        self.entry = self.ext / "index.html"
        self.original = b"<!doctype html><html><head></head><body>Fixture</body></html>"
        self.entry.write_bytes(self.original)

    def tearDown(self):
        self.temp.cleanup()

    def test_install_and_exact_restore(self):
        desktop.install_connector(self.profile, self.state)
        self.assertIn(desktop.TAG, self.entry.read_text())
        self.assertTrue((self.ext / "assets" / desktop.SCRIPT_NAME).exists())
        desktop.restore_connector(self.profile, self.state)
        self.assertEqual(self.entry.read_bytes(), self.original)
        self.assertFalse((self.ext / "assets" / desktop.SCRIPT_NAME).exists())

    def add_version(self, version):
        ext = self.ext.parent / (version + "_0")
        (ext / "assets").mkdir(parents=True)
        (ext / "manifest.json").write_text(json.dumps({
            "version": version, "chrome_url_overrides": {"allknowledge": "index.html"}}))
        (ext / "index.html").write_bytes(self.original)
        return ext

    def test_prepare_selects_newest_version_numerically(self):
        self.add_version("5.9.9")
        newest = self.add_version("5.20.2")
        desktop.install_connector(self.profile, self.state)
        self.assertEqual(desktop.load_installation(self.state)["version"], "5.20.2")
        self.assertIn(desktop.TAG, (newest / "index.html").read_text())
        self.assertEqual(self.entry.read_bytes(), self.original)

    def test_prepare_prefers_active_version_over_staged_update(self):
        self.add_version("5.20.2")
        (self.profile / "Default/Secure Preferences").write_text(json.dumps({
            "extensions": {"settings": {desktop.EXTENSION_ID: {
                "path": str(self.ext.relative_to(self.profile / "Default/Extensions"))}}}}))
        desktop.install_connector(self.profile, self.state)
        self.assertEqual(desktop.load_installation(self.state)["version"], "5.12.8")

    def test_startup_repair_keeps_listener_pairing_and_reopens_page(self):
        desktop.install_connector(self.profile, self.state)
        record = desktop.load_installation(self.state)
        self.entry.write_bytes(self.original)
        (self.ext / "assets" / desktop.SCRIPT_NAME).unlink()

        async def check():
            bridge = desktop.NativeBridge(record["token"], self.state / "status.json")
            reopen = Mock(side_effect=bridge.ready.set)
            await desktop.wait_for_initial_session(bridge, 1, reopen,
                self.profile, self.state, poll_interval=0.01)
            reopen.assert_called_once()
        asyncio.run(check())
        repaired = desktop.load_installation(self.state)
        self.assertEqual(repaired["token"], record["token"])
        self.assertTrue(desktop.connector_is_current(repaired, self.profile))

    def test_startup_repair_refuses_unknown_edits(self):
        desktop.install_connector(self.profile, self.state)
        record = desktop.load_installation(self.state)
        self.entry.write_bytes(b"Unexpected edits")

        async def check():
            bridge = desktop.NativeBridge(record["token"], self.state / "status.json")
            reopen = Mock()
            with self.assertRaisesRegex(desktop.NativeError, "refusing to overwrite"):
                await desktop.wait_for_initial_session(bridge, 1, reopen,
                    self.profile, self.state, poll_interval=0.01)
            reopen.assert_not_called()
        asyncio.run(check())
        self.assertEqual(self.entry.read_bytes(), b"Unexpected edits")

    def test_startup_repair_disabled_for_connected_page_or_no_launch(self):
        desktop.install_connector(self.profile, self.state)
        record = desktop.load_installation(self.state)
        self.entry.write_bytes(self.original)
        (self.ext / "assets" / desktop.SCRIPT_NAME).unlink()

        async def check():
            for connected in (False, True):
                bridge = desktop.NativeBridge(record["token"], self.state / "status.json")
                bridge.connection = Mock() if connected else None
                reopen = Mock() if connected else None
                with self.assertRaises(asyncio.TimeoutError):
                    await desktop.wait_for_initial_session(bridge, 0.04, reopen,
                        self.profile, self.state, poll_interval=0.01)
                if reopen is not None:
                    reopen.assert_not_called()
        asyncio.run(check())
        self.assertEqual(desktop.load_installation(self.state), record)

    def test_startup_repair_stops_after_repeated_replacements(self):
        desktop.install_connector(self.profile, self.state)
        record = desktop.load_installation(self.state)

        def reset_files():
            self.entry.write_bytes(self.original)
            (self.ext / "assets" / desktop.SCRIPT_NAME).unlink()
        reset_files()

        async def check():
            bridge = desktop.NativeBridge(record["token"], self.state / "status.json")
            reopen = Mock(side_effect=reset_files)
            with self.assertRaisesRegex(desktop.NativeError, "repeatedly replaced"):
                await desktop.wait_for_initial_session(bridge, 1, reopen,
                    self.profile, self.state, poll_interval=0.01)
            self.assertEqual(reopen.call_count, 2)
        asyncio.run(check())

    def test_refresh_after_app_restores_original_files(self):
        desktop.install_connector(self.profile, self.state)
        self.entry.write_bytes(self.original)
        (self.ext / "assets" / desktop.SCRIPT_NAME).unlink()
        newest = self.add_version("5.20.2")
        with patch.object(desktop, "ensure_stopped") as stopped:
            record = desktop.refresh_connector(self.profile, self.state)
        stopped.assert_called_once()
        self.assertTrue(desktop.connector_is_current(record, self.profile))
        self.assertEqual(Path(record["entry"]), newest / "index.html")
        self.assertEqual(self.entry.read_bytes(), self.original)

    def test_refresh_after_old_version_is_deleted(self):
        desktop.install_connector(self.profile, self.state)
        shutil.rmtree(self.ext)
        self.add_version("5.20.2")
        with patch.object(desktop, "ensure_stopped"):
            record = desktop.refresh_connector(self.profile, self.state)
        self.assertTrue(desktop.connector_is_current(record, self.profile))

    def test_refresh_current_installation_preserves_pairing(self):
        desktop.install_connector(self.profile, self.state)
        original = desktop.load_installation(self.state)
        with patch.object(desktop, "ensure_stopped") as stopped:
            self.assertEqual(desktop.refresh_connector(self.profile, self.state), original)
        stopped.assert_not_called()

    def test_refresh_refuses_unknown_changes(self):
        desktop.install_connector(self.profile, self.state)
        self.entry.write_bytes(b"Unexpected changes")
        with patch.object(desktop, "ensure_stopped"):
            with self.assertRaisesRegex(desktop.NativeError, "refusing to overwrite"):
                desktop.refresh_connector(self.profile, self.state)
        self.assertEqual(self.entry.read_bytes(), b"Unexpected changes")

    def test_refresh_refuses_running_app(self):
        desktop.install_connector(self.profile, self.state)
        original = desktop.load_installation(self.state)
        self.add_version("5.20.2")
        with patch.object(desktop, "ensure_stopped", side_effect=desktop.NativeError("Close the dedicated IMA test window")):
            with self.assertRaisesRegex(desktop.NativeError, "Close the dedicated"):
                desktop.refresh_connector(self.profile, self.state)
        self.assertEqual(desktop.load_installation(self.state), original)

    def test_restore_missing_entry_preserves_unknown_script(self):
        desktop.install_connector(self.profile, self.state)
        self.entry.unlink()
        script = self.ext / "assets" / desktop.SCRIPT_NAME
        script.write_bytes(b"Unexpected script")
        with self.assertRaisesRegex(desktop.NativeError, "refusing to remove"):
            desktop.restore_connector(self.profile, self.state)
        self.assertEqual(script.read_bytes(), b"Unexpected script")

    def test_refuse_unknown_post_install_changes(self):
        desktop.install_connector(self.profile, self.state)
        self.entry.write_bytes(b"IMA update changed this file")
        with self.assertRaises(desktop.NativeError):
            desktop.restore_connector(self.profile, self.state)
        self.assertEqual(self.entry.read_bytes(), b"IMA update changed this file")

    def test_refuse_panda_profile(self):
        self.entry.write_text('<head><script src="/assets/panda-ima-connector.js"></script></head>')
        with self.assertRaises(desktop.NativeError):
            desktop.install_connector(self.profile, self.state)
        self.assertFalse((self.state / "installation.json").exists())

    def test_recovery_record_cannot_escape_profile(self):
        desktop.install_connector(self.profile, self.state)
        record = desktop.load_installation(self.state)
        outside = self.root / "outside.html"
        outside.write_bytes(self.entry.read_bytes())
        record["entry"] = str(outside)
        (self.state / "installation.json").write_text(json.dumps(record))
        with self.assertRaises(desktop.NativeError):
            desktop.restore_connector(self.profile, self.state)
        self.assertTrue(outside.exists())

    def test_media_actions_and_host_validation(self):
        self.assertEqual(desktop.select_media_url({"action": 1, "jump_url_info": {"url": "https://file.ima.myqcloud.com/test.pdf"}}),
                         "https://file.ima.myqcloud.com/test.pdf")
        for value in ({"action": 2, "jump_url": "https://ima.qq.com/test.pdf"},
                      {"action": 1, "jump_url": "https://ima.qq.com.evil.test/file"},
                      {"jump_url": "http://ima.qq.com/file"},
                      {"jump_url": "https://user:secret@ima.qq.com/file"}):
            with self.assertRaises(desktop.NativeError):
                desktop.select_media_url(value)


class BridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.bridge = desktop.NativeBridge("synthetic-pairing-key", Path(self.temp.name) / "status.json")
        self.server = await serve(self.bridge.handler, "127.0.0.1", 0, origins=[desktop.ORIGIN])
        self.uri = f"ws://127.0.0.1:{self.server.sockets[0].getsockname()[1]}"

    async def asyncTearDown(self):
        self.server.close()
        await self.server.wait_closed()
        self.temp.cleanup()

    async def authenticate(self, ws):
        await ws.send(json.dumps({"type": "hello", "token": "synthetic-pairing-key"}))
        await ws.send(json.dumps({"type": "state", "native": True, "session": True, "generation": 1, "version": "fixture"}))
        await asyncio.wait_for(self.bridge.ready.wait(), 2)

    async def test_wrong_origin_rejected(self):
        with self.assertRaises(InvalidStatus):
            async with connect(self.uri, origin="https://example.org"):
                pass

    async def test_wrong_pairing_key_rejected(self):
        async with connect(self.uri, origin=desktop.ORIGIN) as ws:
            await ws.send(json.dumps({"type": "hello", "token": "wrong"}))
            with self.assertRaises(ConnectionClosed):
                await ws.recv()
        self.assertFalse(self.bridge.ready.is_set())

    async def test_read_request_and_no_token_in_status(self):
        async with connect(self.uri, origin=desktop.ORIGIN) as ws:
            await self.authenticate(ws)
            task = asyncio.create_task(self.bridge.request(protocol.catalog_home_request(), self.bridge.session_key()))
            request = json.loads(await ws.recv())
            self.assertEqual(request["path"], protocol.catalog_home_request().path)
            self.assertNotIn("token", request)
            await ws.send(json.dumps({"type": "result", "id": request["id"], "ok": True, "data": {"results": []}}))
            self.assertEqual(await task, {"results": []})
            text = self.bridge.status_file.read_text()
            self.assertNotIn("synthetic-pairing-key", text)
            self.assertNotIn("results", text)

    async def test_session_change_invalidates_inflight_result(self):
        async with connect(self.uri, origin=desktop.ORIGIN) as ws:
            await self.authenticate(ws)
            task = asyncio.create_task(self.bridge.request(protocol.catalog_home_request(), self.bridge.session_key()))
            request = json.loads(await ws.recv())
            await ws.send(json.dumps({"type": "state", "native": True, "session": True, "generation": 2}))
            await ws.send(json.dumps({"type": "result", "id": request["id"], "ok": True, "data": {"results": []}}))
            with self.assertRaises(desktop.NativeError):
                await task

    async def test_non_read_operation_never_sent(self):
        async with connect(self.uri, origin=desktop.ORIGIN) as ws:
            await self.authenticate(ws)
            with self.assertRaises(desktop.NativeError):
                await self.bridge.request(protocol.ReadRequest("/cgi-bin/delete", {}), self.bridge.session_key())

    async def test_concurrent_requests_are_serialized(self):
        async with connect(self.uri, origin=desktop.ORIGIN) as ws:
            await self.authenticate(ws)
            tasks = [asyncio.create_task(self.bridge.request(protocol.permission_request(str(i)), self.bridge.session_key())) for i in range(2)]
            first = json.loads(await ws.recv())
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(ws.recv(), 0.1)
            await ws.send(json.dumps({"type": "result", "id": first["id"], "ok": True, "data": {"code": 0}}))
            second = json.loads(await ws.recv())
            self.assertNotEqual(first["id"], second["id"])
            await ws.send(json.dumps({"type": "result", "id": second["id"], "ok": True, "data": {"code": 0}}))
            self.assertEqual(await asyncio.gather(*tasks), [{"code": 0}, {"code": 0}])

    async def test_rate_limit_stops_queued_native_requests(self):
        async with connect(self.uri, origin=desktop.ORIGIN) as ws:
            await self.authenticate(ws)
            tasks = [asyncio.create_task(self.bridge.request(protocol.permission_request(str(i)), self.bridge.session_key())) for i in range(2)]
            first = json.loads(await ws.recv())
            await ws.send(json.dumps({"type": "result", "id": first["id"], "ok": False, "code": "RATE_LIMITED"}))
            results = await asyncio.gather(*tasks, return_exceptions=True)
            self.assertTrue(all(isinstance(r, desktop.BatchStopError) for r in results))
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(ws.recv(), 0.1)

    async def test_login_error_survives_state_loss_and_queued_requests(self):
        async with connect(self.uri, origin=desktop.ORIGIN) as ws:
            await self.authenticate(ws)
            key = self.bridge.session_key()
            tasks = [asyncio.create_task(self.bridge.request(protocol.permission_request(str(i)), key)) for i in range(2)]
            request = json.loads(await ws.recv())
            await ws.send(json.dumps({"type": "state", "native": True, "session": False, "generation": 2}))
            await ws.send(json.dumps({"type": "result", "id": request["id"], "ok": False, "code": "LOGIN_REQUIRED"}))
            results = await asyncio.gather(*tasks, return_exceptions=True)
            self.assertTrue(all(isinstance(result, desktop.SessionUnavailableError) for result in results))
            self.assertTrue(all("LOGIN_REQUIRED" in str(result) for result in results))

    async def test_business_41_rejects_stale_heartbeats_until_fresh_login(self):
        async with connect(self.uri, origin=desktop.ORIGIN) as ws:
            await self.authenticate(ws)
            key = self.bridge.session_key()
            task = asyncio.create_task(self.bridge.request(protocol.catalog_home_request(), key))
            request = json.loads(await ws.recv())
            await ws.send(json.dumps({"type": "result", "id": request["id"], "ok": False, "code": "BUSINESS_41"}))
            with self.assertRaisesRegex(desktop.SessionUnavailableError, "login expired.*BUSINESS_41"):
                await task
            self.assertFalse(self.bridge.ready.is_set())
            self.assertEqual(self.bridge.state["login_error"], "BUSINESS_41")
            # Simulate the old connector's periodic heartbeat with cached credentials.
            await ws.send(json.dumps({"type": "state", "native": True, "session": True, "generation": 1}))
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(self.bridge.ready.wait(), 0.05)
            with self.assertRaises(desktop.SessionUnavailableError):
                self.bridge.session_key()
            kb = {"id": "kb"}
            with patch.object(desktop, "list_knowledge_bases", new=AsyncMock(return_value=[kb])) as catalog:
                recovery = asyncio.create_task(self.bridge.recover_session(kb, 2))
                await asyncio.sleep(0.02)
                catalog.assert_not_awaited()
                await ws.send(json.dumps({"type": "state", "native": True, "session": True, "generation": 2}))
                new_key = await recovery
                self.assertNotEqual(new_key, key)
                catalog.assert_awaited_once_with(self.bridge, new_key)

    async def test_unknown_business_error_still_stops_without_login_retry(self):
        async with connect(self.uri, origin=desktop.ORIGIN) as ws:
            await self.authenticate(ws)
            task = asyncio.create_task(self.bridge.request(protocol.catalog_home_request(), self.bridge.session_key()))
            request = json.loads(await ws.recv())
            await ws.send(json.dumps({"type": "result", "id": request["id"], "ok": False, "code": "BUSINESS_999"}))
            with self.assertRaises(desktop.BatchStopError) as caught:
                await task
            self.assertNotIsInstance(caught.exception, desktop.SessionUnavailableError)
            self.assertIsNone(self.bridge.rejected_session_key)

    async def test_recovery_waits_for_login_and_revalidates_knowledge_base(self):
        async with connect(self.uri, origin=desktop.ORIGIN) as ws:
            await self.authenticate(ws)
            self.bridge.ready.clear()
            self.bridge.stop_reason = "LOGIN_REQUIRED"
            self.bridge.stop_error_type = desktop.SessionUnavailableError
            kb = {"id": "display", "api_knowledge_base_id": "stable-kb"}
            with patch.object(desktop, "list_knowledge_bases", new=AsyncMock(return_value=[kb])) as catalog:
                task = asyncio.create_task(self.bridge.recover_session(kb, 2))
                await asyncio.sleep(0.02)
                catalog.assert_not_awaited()
                await ws.send(json.dumps({"type": "state", "native": True, "session": True, "generation": 2}))
                key = await task
                self.assertEqual(key, self.bridge.session_key())
                catalog.assert_awaited_once_with(self.bridge, key)
                self.assertIsNone(self.bridge.stop_reason)

    async def test_recovery_rejects_different_knowledge_base(self):
        async with connect(self.uri, origin=desktop.ORIGIN) as ws:
            await self.authenticate(ws)
            with patch.object(desktop, "list_knowledge_bases", new=AsyncMock(return_value=[{"id": "different"}])):
                with self.assertRaisesRegex(desktop.BatchStopError, "knowledge base is unavailable"):
                    await self.bridge.recover_session({"id": "kb"}, 2)

    async def test_recovery_before_selection_checks_authenticated_catalog(self):
        async with connect(self.uri, origin=desktop.ORIGIN) as ws:
            await self.authenticate(ws)
            with patch.object(desktop, "list_knowledge_bases", new=AsyncMock(return_value=[])) as catalog:
                key = await self.bridge.recover_session(None, 2)
            catalog.assert_awaited_once_with(self.bridge, key)
            self.assertEqual(key, self.bridge.session_key())

    async def test_recovery_wait_is_bounded(self):
        with self.assertRaisesRegex(desktop.BatchStopError, "Session recovery timed out"):
            await self.bridge.recover_session({"id": "kb"}, 0.02)

    async def test_recovery_relaunches_while_no_page_is_connected(self):
        self.bridge.relaunch = Mock()
        self.bridge.relaunch_interval = 0.01
        with self.assertRaisesRegex(desktop.BatchStopError, "Session recovery timed out"):
            await self.bridge.recover_session({"id": "kb"}, 0.06)
        self.bridge.relaunch.assert_called()

    async def test_recovery_never_relaunches_while_a_page_is_connected(self):
        async with connect(self.uri, origin=desktop.ORIGIN) as ws:
            await self.authenticate(ws)
            self.bridge.ready.clear()
            self.bridge.rejected_session_key = (self.bridge.epoch, 1)
            self.bridge.relaunch = Mock()
            self.bridge.relaunch_interval = 0.01
            with self.assertRaisesRegex(desktop.BatchStopError, "Session recovery timed out"):
                await self.bridge.recover_session({"id": "kb"}, 0.06)
            self.bridge.relaunch.assert_not_called()

    async def test_recovery_without_hook_does_not_relaunch(self):
        self.assertIsNone(self.bridge.relaunch)
        with self.assertRaisesRegex(desktop.BatchStopError, "Session recovery timed out"):
            await self.bridge.recover_session({"id": "kb"}, 0.02)

    async def test_relaunch_failure_does_not_stop_the_wait(self):
        self.bridge.relaunch = Mock(side_effect=desktop.NativeError("IMA executable not found"))
        self.bridge.relaunch_interval = 0.01
        with self.assertRaisesRegex(desktop.BatchStopError, "Session recovery timed out"):
            await self.bridge.recover_session({"id": "kb"}, 0.06)
        self.bridge.relaunch.assert_called()
        self.assertFalse(self.bridge.ready.is_set())

    async def test_disconnected_request_can_recover_on_new_connection(self):
        async with connect(self.uri, origin=desktop.ORIGIN) as ws:
            await self.authenticate(ws)
            old_key = self.bridge.session_key()
            task = asyncio.create_task(self.bridge.request(protocol.permission_request("file"), old_key))
            await ws.recv()
            await ws.close()
            with self.assertRaises(desktop.SessionUnavailableError):
                await task
        async with connect(self.uri, origin=desktop.ORIGIN) as ws:
            await self.authenticate(ws)
            kb = {"id": "kb"}
            with patch.object(desktop, "list_knowledge_bases", new=AsyncMock(return_value=[kb])):
                new_key = await self.bridge.recover_session(kb, 2)
            self.assertNotEqual(new_key, old_key)
            with self.assertRaises(desktop.SessionUnavailableError):
                self.bridge.assert_session(old_key)

    async def test_recovery_handles_session_changing_during_catalog_check(self):
        async with connect(self.uri, origin=desktop.ORIGIN) as ws:
            await self.authenticate(ws)
            kb = {"id": "kb"}
            catalog = AsyncMock(side_effect=[desktop.SessionUnavailableError("IMA session changed"), [kb]])
            with patch.object(desktop, "list_knowledge_bases", new=catalog):
                self.assertEqual(await self.bridge.recover_session(kb, 2), self.bridge.session_key())
            self.assertEqual(catalog.await_count, 2)

    async def test_recovery_does_not_clear_a_rate_limit(self):
        self.bridge.stop_reason = "RATE_LIMITED"
        with self.assertRaisesRegex(desktop.BatchStopError, "RATE_LIMITED"):
            await self.bridge.recover_session({"id": "kb"}, 0.02)


if __name__ == "__main__":
    unittest.main()
