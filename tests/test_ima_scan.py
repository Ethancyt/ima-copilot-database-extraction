import asyncio
import unittest
from unittest.mock import AsyncMock, patch

import ima_desktop as desktop
from test_ima_batch import FixtureBridge, KB, node


class ScanRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bridge = FixtureBridge()
        self.bridge.recover_session = AsyncMock(return_value=(2, 2))
        self.session = desktop.ScanSession(self.bridge, (1, 1), timeout=30)
        self.session.kb = KB

    async def test_recursive_recovery_keeps_completed_folders_and_updates_sibling_key(self):
        folders = [node(name, "folder") for name in ("first", "interrupted", "last")]
        calls = []

        async def scan(bridge, key, kb, folder):
            calls.append((folder, key))
            if folder is None:
                return folders
            if folder == "interrupted" and key == (1, 1):
                raise desktop.SessionUnavailableError("IMA session changed")
            return [node(folder + "-pdf")]

        with patch.object(desktop, "scan_folder", new=scan):
            result = await desktop.collect_backup_nodes(self.bridge, (1, 1), KB, folders=["KB"],
                                                         scan_session=self.session)
        self.assertEqual(calls, [(None, (1, 1)), ("first", (1, 1)),
                                ("interrupted", (1, 1)), ("interrupted", (2, 2)), ("last", (2, 2))])
        self.assertEqual([item["media_id"] for item in result], ["first-pdf", "interrupted-pdf", "last-pdf"])
        self.assertEqual(self.session.key, (2, 2))
        self.bridge.recover_session.assert_awaited_once_with(KB, 30)

    async def test_interrupted_pagination_restarts_folder_without_old_rows_or_cursor(self):
        calls = []

        async def request(request, key):
            cursor = request.payload.get("cursor", "")
            calls.append((key, cursor))
            if key == (1, 1) and cursor:
                raise desktop.SessionUnavailableError("IMA session changed")
            name = "old" if key == (1, 1) else "new"
            if cursor:
                name = "tail"
            return {"knowledge_list": [{"media_id": name, "name": name + ".pdf", "media_type": 1}],
                    "is_end": bool(cursor), **({} if cursor else {"next_cursor": "page2"})}

        self.bridge.request = request
        result = await self.session.run(desktop.scan_folder, {**KB, "root_folder_id": "root"}, "folder")
        self.assertEqual([item["media_id"] for item in result], ["new", "tail"])
        self.assertEqual(calls, [((1, 1), ""), ((1, 1), "page2"), ((2, 2), ""), ((2, 2), "page2")])

    async def test_path_resolution_uses_recovered_key_for_next_component(self):
        calls = []

        async def scan(bridge, key, kb, folder):
            calls.append((folder, key))
            if key == (1, 1):
                raise desktop.SessionUnavailableError("IMA session changed")
            name = "month" if folder is None else "day"
            return [{**node(name, "folder"), "name": name}]

        with patch.object(desktop, "scan_folder", new=scan):
            folder, parts = await desktop.resolve_folder_path(self.bridge, (1, 1), KB, "month/day",
                                                              scan_session=self.session)
        self.assertEqual((folder, parts), ("day", ["month", "day"]))
        self.assertEqual(calls, [(None, (1, 1)), (None, (2, 2)), ("month", (2, 2))])

    async def test_initial_catalog_can_recover_before_base_selection(self):
        self.session.kb = None
        listing = AsyncMock(side_effect=[desktop.SessionUnavailableError("IMA session changed"), [KB]])
        self.assertEqual(await self.session.run(listing), [KB])
        self.bridge.recover_session.assert_awaited_once_with(None, 30)
        self.assertEqual(listing.await_args.args, (self.bridge, (2, 2)))

    async def test_repeated_session_changes_are_bounded(self):
        listing = AsyncMock(side_effect=desktop.SessionUnavailableError("IMA session changed"))
        with self.assertRaisesRegex(desktop.BatchStopError, "Catalog session repeatedly changed"):
            await self.session.run(listing)
        self.assertEqual(listing.await_count, 4)
        self.assertEqual(self.bridge.recover_session.await_count, 3)

    async def test_terminal_errors_and_cancellation_do_not_trigger_recovery(self):
        for error in (desktop.BatchStopError("RATE_LIMITED"), desktop.NativeError("PERMISSION_DENIED"),
                      asyncio.CancelledError()):
            with self.subTest(error=type(error).__name__):
                with self.assertRaises(type(error)):
                    await self.session.run(AsyncMock(side_effect=error))
        self.bridge.recover_session.assert_not_awaited()

    async def test_recovery_failure_never_continues_catalog(self):
        listing = AsyncMock(side_effect=desktop.SessionUnavailableError("IMA session changed"))
        self.bridge.recover_session.side_effect = desktop.BatchStopError("Selected knowledge base is unavailable")
        with self.assertRaisesRegex(desktop.BatchStopError, "knowledge base is unavailable"):
            await self.session.run(listing)
        self.assertEqual(listing.await_count, 1)


if __name__ == "__main__":
    unittest.main()
