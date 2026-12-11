import asyncio
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, patch

import browser_export as storage
import ima_desktop as desktop
from test_browser_export import PDF


def node(identity, kind="attachment"):
    return {"media_id": identity, "id": identity, "name": identity + ".pdf", "kind": kind,
            "pdf_candidate": kind == "attachment", "share_id": None, "source_knowledge_base_id": None}


KB = {"id": "kb", "api_knowledge_base_id": None, "name": "KB"}


class FixtureBridge:
    def __init__(self, failure=None):
        self.calls = 0
        self.failure = failure
        self.stop_reason = None

    async def request(self, request, key):
        self.calls += 1
        if self.failure:
            raise self.failure
        await asyncio.sleep(0)
        if request.path.endswith("check_media_access_perm"):
            return {"code": 0, "media_audit_status": 0}
        return {"code": 0, "action": 1, "jump_url": "https://file.ima.qq.com/" + request.payload["media_id"]}

    def assert_session(self, key):
        pass


class BatchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "output"
        self.reports = Path(self.temp.name) / "reports"
        self.active = self.peak = 0
        self.started = asyncio.Event()
        self.hold = False
        owner = self

        class Download:
            def __init__(self, url, name, still_current):
                self.suggested_filename = name

            async def save_as(self, path):
                owner.active += 1
                owner.peak = max(owner.peak, owner.active)
                owner.started.set()
                try:
                    if owner.hold:
                        await asyncio.Future()
                    await asyncio.sleep(0.03)
                    Path(path).write_bytes(b"<html>Error</html>" if self.suggested_filename == "bad.pdf" else PDF)
                finally:
                    owner.active -= 1

            async def cancel(self):
                pass

        self.mock = patch.object(desktop, "MediaDownload", Download)
        self.mock.start()

    async def asyncTearDown(self):
        self.mock.stop()
        self.temp.cleanup()

    async def run_batch(self, nodes, bridge=None, concurrency=3):
        return await desktop.download_batch(bridge or FixtureBridge(), (1, 1), KB, nodes, ["KB", "Research"],
            self.root, concurrency=concurrency, report_dir=self.reports)

    async def test_parallel_transfers_manifest_integrity_and_resume(self):
        nodes = [node(str(i)) for i in range(8)]
        report_path, report = await self.run_batch(nodes + [nodes[0]])
        self.assertEqual(self.peak, 3)
        self.assertTrue(report["complete"])
        self.assertEqual(report["counts"]["downloaded"], 8)
        self.assertEqual(json.loads(report_path.read_text(encoding="utf-8")), report)
        manifest = storage.load_manifest(self.root / storage.MANIFEST_NAME)
        self.assertEqual(len(manifest["items"]), 8)
        for identity, entry in manifest["items"].items():
            self.assertIsNotNone(storage.verified_entry(self.root, manifest, identity))
            self.assertEqual(entry["identity_source"], "ima-native")
        bridge = FixtureBridge()
        _, resumed = await self.run_batch(nodes, bridge)
        self.assertEqual(bridge.calls, 0)
        self.assertEqual(resumed["counts"]["skipped"], 8)
        self.assertTrue(resumed["complete"])

    async def test_invalid_pdf_does_not_stop_other_files(self):
        path, report = await self.run_batch([node("good1"), node("bad"), node("good2")])
        self.assertFalse(report["complete"])
        self.assertEqual(report["counts"]["failed"], 1)
        self.assertEqual(report["counts"]["downloaded"], 2)
        manifest = storage.load_manifest(self.root / storage.MANIFEST_NAME)
        self.assertEqual(len(manifest["items"]), 2)
        self.assertNotIn("jump_url", path.read_text())
        self.assertNotIn("https://", path.read_text())
        self.assertFalse(list(self.root.rglob("*.part")))

    async def test_resume_verification_keeps_connection_responsive(self):
        cached = node("cached")
        await self.run_batch([cached])
        original = storage.verified_entry
        responsive = []
        loop = asyncio.get_running_loop()

        def slow_verify(*args):
            # Model a slow disk/hash while a native reply needs the event loop.
            replied = threading.Event()
            loop.call_soon_threadsafe(replied.set)
            responsive.append(replied.wait(0.5))
            return original(*args)

        with patch.object(storage, "verified_entry", slow_verify):
            _, report = await self.run_batch([cached, node("new")])
        self.assertTrue(report["complete"])
        self.assertEqual(report["counts"]["skipped"], 1)
        self.assertTrue(all(responsive), "Disk verification blocked native replies")

    async def test_slow_checkpoints_keep_connection_responsive(self):
        original = desktop.write_json
        responsive = []
        loop = asyncio.get_running_loop()

        def slow_write(*args):
            replied = threading.Event()
            loop.call_soon_threadsafe(replied.set)
            responsive.append(replied.wait(0.5))
            return original(*args)

        with patch.object(desktop, "write_json", slow_write):
            _, report = await self.run_batch([node("new")])
        self.assertTrue(report["complete"])
        self.assertTrue(all(responsive), "Checkpoint writes blocked native replies")

    async def test_cancellation_drains_disk_write_before_returning(self):
        started = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        destination = Path(self.temp.name) / "checkpoint.json"

        def write():
            loop.call_soon_threadsafe(started.set)
            if not release.wait(2):
                raise AssertionError("Disk write was never released")
            destination.write_text("{}")

        task = asyncio.create_task(desktop._disk_operation(write))
        try:
            await asyncio.wait_for(started.wait(), 1)
            task.cancel()
            await asyncio.sleep(0.02)
            self.assertFalse(task.done(), "Cancellation left a detached disk writer")
        finally:
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(destination.read_text(), "{}")

    async def test_transient_media_failure_refreshes_url_and_retries(self):
        attempts = 0
        owner = self

        class FlakyDownload:
            def __init__(self, url, name, still_current):
                self.suggested_filename = name

            async def save_as(self, path):
                nonlocal attempts
                attempts += 1
                if attempts < 3:
                    raise desktop.NativeError("Media transfer was truncated")
                Path(path).write_bytes(PDF)

            async def cancel(self):
                pass

        self.mock.stop()
        with patch.object(desktop, "MediaDownload", FlakyDownload):
            _, report = await self.run_batch([node("flaky")], concurrency=1)
        self.assertTrue(report["complete"])
        self.assertEqual(attempts, 3)
        self.assertFalse(list(owner.root.rglob("*.part")))

    async def test_rate_limit_records_unstarted_files(self):
        bridge = FixtureBridge(desktop.BatchStopError("RATE_LIMITED"))
        _, report = await self.run_batch([node(str(i)) for i in range(5)], bridge, concurrency=1)
        self.assertEqual(bridge.calls, 1)
        self.assertEqual(report["counts"]["failed"], 1)
        self.assertEqual(report["counts"]["not_started"], 4)
        self.assertEqual(report["stage"], "stopped")
        self.assertFalse(report["complete"])

    async def test_session_recovery_retries_interrupted_files_and_preserves_progress(self):
        bridge = FixtureBridge()
        original_request = bridge.request
        recovered = False
        owner = self

        async def request(request, key):
            if request.payload.get("media_id") == "lost" and not recovered:
                await asyncio.sleep(0.01)
                raise desktop.SessionUnavailableError("IMA login/session is unavailable")
            self.assertEqual(key, (2, 2) if recovered else (1, 1))
            return await original_request(request, key)

        async def recover(kb, timeout):
            nonlocal recovered
            self.assertEqual(owner.active, 0)
            self.assertEqual(kb, KB)
            recovered = True
            return (2, 2)

        bridge.request = request
        bridge.recover_session = AsyncMock(side_effect=recover)
        path, report = await self.run_batch([node("good"), node("lost"), node("later"), node("last")], bridge)
        self.assertTrue(report["complete"])
        self.assertEqual(report["counts"]["downloaded"], 4)
        self.assertEqual(report["counts"]["failed"], 0)
        self.assertEqual(len(report["session_recoveries"]), 1)
        bridge.recover_session.assert_awaited_once()
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), report)
        self.assertFalse(any("error" in row for row in report["items"]))

    async def test_session_recovery_timeout_preserves_unstarted_items(self):
        bridge = FixtureBridge(desktop.SessionUnavailableError("IMA connection closed"))
        bridge.recover_session = AsyncMock(side_effect=desktop.BatchStopError("Session recovery timed out"))
        _, report = await self.run_batch([node(str(i)) for i in range(5)], bridge, concurrency=1)
        self.assertEqual(report["counts"]["not_started"], 4)
        self.assertEqual(report["stop_reason"], "Session recovery timed out")
        self.assertEqual(report["stage"], "stopped")
        self.assertFalse((self.root / ".ima-export.lock").exists())

    async def test_repeated_session_failure_has_bounded_recovery(self):
        bridge = FixtureBridge(desktop.SessionUnavailableError("IMA session changed"))
        bridge.recover_session = AsyncMock(return_value=(2, 2))
        _, report = await self.run_batch([node("lost"), node("later")], bridge, concurrency=1)
        self.assertEqual(bridge.recover_session.await_count, 3)
        self.assertIn("repeatedly failed", report["stop_reason"])
        self.assertEqual(report["counts"]["not_started"], 1)

    async def test_rate_limit_during_session_loss_never_recovers(self):
        bridge = FixtureBridge()

        async def request(request, key):
            await asyncio.sleep(0.01)
            if request.payload["media_id"] == "limited":
                raise desktop.BatchStopError("RATE_LIMITED")
            raise desktop.SessionUnavailableError("IMA connection closed")

        bridge.request = request
        bridge.recover_session = AsyncMock()
        _, report = await self.run_batch([node("limited"), node("lost"), node("later")], bridge)
        bridge.recover_session.assert_not_awaited()
        self.assertEqual(report["stop_reason"], "RATE_LIMITED")

    async def test_cancel_while_waiting_for_session_keeps_report(self):
        bridge = FixtureBridge(desktop.SessionUnavailableError("IMA connection closed"))
        waiting = asyncio.Event()

        async def recover(kb, timeout):
            waiting.set()
            await asyncio.Future()

        bridge.recover_session = recover
        task = asyncio.create_task(self.run_batch([node("lost"), node("later")], bridge, concurrency=1))
        await asyncio.wait_for(waiting.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        report = json.loads(next(self.reports.glob("*.json")).read_text())
        self.assertEqual(report["stage"], "interrupted")
        self.assertEqual(report["counts"]["not_started"], 1)
        self.assertFalse((self.root / ".ima-export.lock").exists())

    async def test_temporary_http_failures_get_fresh_media_urls(self):
        attempts = []
        bridge = FixtureBridge()

        class Download:
            def __init__(self, url, name, still_current):
                self.suggested_filename = name

            async def save_as(self, path):
                attempts.append(bridge.calls)
                if len(attempts) < 3:
                    raise desktop.NativeError("Media transfer returned HTTP " + ("522" if len(attempts) == 1 else "525"))
                Path(path).write_bytes(PDF)

            async def cancel(self):
                pass

        with patch.object(desktop, "MediaDownload", Download), patch.object(desktop, "MEDIA_RETRY_DELAY", 0):
            _, report = await self.run_batch([node("flaky")], bridge)
        self.assertTrue(report["complete"])
        self.assertEqual(attempts, [2, 4, 6])
        for code in (401, 403, 404, 429):
            self.assertFalse(desktop._retryable_media_error(desktop.NativeError(f"Media transfer returned HTTP {code}")))

    async def test_cancellation_drains_workers_and_releases_output(self):
        self.hold = True
        task = asyncio.create_task(self.run_batch([node(str(i)) for i in range(10)]))
        await self.started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.active, 0)
        self.assertFalse((self.root / ".ima-export.lock").exists())
        self.assertFalse(list(self.root.rglob("*.part")))
        report = json.loads(next(self.reports.glob("*.json")).read_text())
        self.assertEqual(report["stage"], "interrupted")
        self.assertEqual(report["counts"]["running"], 0)
        self.assertFalse(report["complete"])

    async def test_one_worker_limits_concurrency(self):
        await self.run_batch([node(str(i)) for i in range(4)], concurrency=1)
        self.assertEqual(self.peak, 1)


class SelectionTests(unittest.TestCase):
    def setUp(self):
        self.items = [node("folder", "folder")] + [node(str(i)) for i in range(5)]

    def test_ranges_and_duplicates(self):
        selected = desktop.parse_batch_selection("2, 4-6, 2", self.items)
        self.assertEqual([n["media_id"] for n in selected], ["0", "2", "3", "4"])

    def test_all_excludes_subfolders_and_single_folder_opens(self):
        self.assertEqual(len(desktop.parse_batch_selection("all", self.items)), 5)
        self.assertEqual(desktop.parse_batch_selection("1", self.items)["kind"], "folder")

    def test_invalid_selections_fail_before_work(self):
        for selection in ("", "0", "7", "4-2", "1,2", "2,,3", "2-999999999", "-1", "q"):
            with self.subTest(selection=selection), self.assertRaises(desktop.NativeError):
                desktop.parse_batch_selection(selection, self.items)
        with self.assertRaises(desktop.NativeError):
            desktop.parse_batch_selection("all", self.items[:1])


class BackupCollectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_recursive_collection_preserves_folder_paths(self):
        root_pdf = node("root")
        research = node("research", "folder")
        research["name"] = "Research"
        nested_pdf = node("nested")
        nested = node("nested-folder", "folder")
        nested["name"] = "Deep"
        leaf_pdf = node("leaf")
        pages = {None: [root_pdf, research], "research": [nested_pdf, nested], "nested-folder": [leaf_pdf]}

        async def fake_scan(bridge, key, kb, folder):
            return pages[folder]

        with patch.object(desktop, "scan_folder", new=fake_scan):
            result = await desktop.collect_backup_nodes(None, None, None, folders=["KB"])

        self.assertEqual([item["media_id"] for item in result], ["root", "nested", "leaf"])
        self.assertEqual([item["_export_folders"] for item in result],
                         [["KB"], ["KB", "Research"], ["KB", "Research", "Deep"]])


if __name__ == "__main__":
    unittest.main()
