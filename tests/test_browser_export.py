import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import tempfile
import threading
import unittest

import browser_export as exporter


def synthetic_pdf():
    """Minimal valid one-page PDF used only for local mechanics tests."""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 100 100] >>",
    ]
    content = b"%PDF-1.4\n"
    offsets = [0]
    for number, obj in enumerate(objects, 1):
        offsets.append(len(content))
        content += f"{number} 0 obj\n".encode() + obj + b"\nendobj\n"
    start = len(content)
    content += b"xref\n0 4\n0000000000 65535 f \n"
    for offset in offsets[1:]:
        content += f"{offset:010d} 00000 n \n".encode()
    content += f"trailer\n<< /Size 4 /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n".encode()
    return content


PDF = synthetic_pdf()


class FakeDownload:
    def __init__(self, payload=PDF, filename="report.pdf", delay=0):
        self.payload = payload
        self.suggested_filename = filename
        self.delay = delay
        self.cancelled = False

    async def save_as(self, path):
        await asyncio.sleep(self.delay)
        Path(path).write_bytes(self.payload)

    async def cancel(self):
        self.cancelled = True


class StorageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.manifest_path = self.root / exporter.MANIFEST_NAME
        self.manifest = exporter.load_manifest(self.manifest_path)
        self.key = exporter.item_key("kb:item-123")

    async def asyncTearDown(self):
        self.temp.cleanup()

    async def save(self, download=None, key=None):
        return await exporter.download_pdf(
            download or FakeDownload(), root=self.root, folders=["KB", "Macro"],
            key=key or self.key, manifest=self.manifest,
        )

    async def test_original_bytes_manifest_resume_and_corruption(self):
        target = await self.save()
        self.assertEqual(target.read_bytes(), PDF)
        loaded = exporter.load_manifest(self.manifest_path)
        self.assertEqual(exporter.verified_entry(self.root, loaded, self.key), target)
        target.write_bytes(PDF.replace(b"100", b"200"))
        self.assertIsNone(exporter.verified_entry(self.root, loaded, self.key))
        replacement = await self.save()
        self.assertNotEqual(replacement, target)
        self.assertEqual(target.read_bytes(), PDF.replace(b"100", b"200"))
        replacement.unlink()
        self.assertIsNone(exporter.verified_entry(self.root, self.manifest, self.key))

    async def test_distinct_items_same_filename(self):
        first = await self.save()
        second = await self.save(key=exporter.item_key("kb:item-456"))
        self.assertNotEqual(first, second)
        self.assertEqual(len(self.manifest["items"]), 2)
        self.assertEqual(first.read_bytes(), PDF)

    async def test_bad_download_does_not_record_success(self):
        for payload in (b"<html>Login</html>", b"%PDF-1.4\ntruncated"):
            with self.assertRaises(exporter.ExportError):
                await self.save(FakeDownload(payload))
        self.assertEqual(self.manifest["items"], {})
        self.assertFalse(self.manifest_path.exists())
        self.assertFalse(list(self.root.rglob("*.part")))

    async def test_download_completion_timeout(self):
        download = FakeDownload(delay=1)
        with self.assertRaises(exporter.ExportError):
            await exporter.download_pdf(download, root=self.root, folders=["KB"],
                                        key=self.key, manifest=self.manifest, timeout=0.01)
        self.assertTrue(download.cancelled)
        self.assertEqual(self.manifest["items"], {})

    async def test_untrusted_filename_is_contained(self):
        target = await self.save(FakeDownload(filename="../../CON.pdf"))
        self.assertTrue(target.is_relative_to(self.root / "KB" / "Macro"))

    async def test_manifest_rejects_corruption_and_escaping_paths(self):
        await self.save()
        self.manifest["items"][self.key]["path"] = "../outside.pdf"
        exporter.save_manifest(self.manifest_path, self.manifest)
        with self.assertRaises(exporter.ExportError):
            exporter.load_manifest(self.manifest_path)
        for value in ("{", "[]", '{"version": 99, "items": {}}'):
            self.manifest_path.write_text(value)
            with self.assertRaises(exporter.ExportError):
                exporter.load_manifest(self.manifest_path)

    async def test_invalid_folders_and_reserved_names(self):
        for folder in ("../x", "/x", "a/../b", "C:\\x", "a//b"):
            with self.assertRaises(exporter.ExportError):
                exporter.folder_parts(folder)
        self.assertEqual(exporter.folder_parts("KB\\Macro"), ["KB", "Macro"])
        self.assertEqual(exporter.safe_component("CON.pdf"), "_CON.pdf")

    async def test_lock_blocks_second_writer(self):
        with exporter.output_lock(self.root):
            with self.assertRaises(exporter.ExportError):
                with exporter.output_lock(self.root):
                    pass
        self.assertFalse((self.root / ".ima-export.lock").exists())

    async def test_resume_skips_browser_launch(self):
        await self.save()
        args = exporter.parser().parse_args(["--output", str(self.root), "--item-id", "kb:item-123"])
        self.assertEqual(await exporter.run(args), 0)


class FixtureHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        if self.path in ("/report", "/bad"):
            body = PDF if self.path == "/report" else b"<html>Sign in</html>"
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Disposition", 'attachment; filename="report.pdf"')
        else:
            body = b'<a href="/report">Download</a><a href="/bad">Invalid</a>'
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class BrowserTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    async def asyncSetUp(self):
        from playwright.async_api import async_playwright
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.playwright = await async_playwright().start()
        try:
            self.context = await self.playwright.chromium.launch_persistent_context(
                str(self.root / "profile"), headless=True,
                channel=os.environ.get("IMA_TEST_CHANNEL", "msedge"), accept_downloads=True,
            )
        except Exception:
            await self.playwright.stop()
            self.temp.cleanup()
            raise
        self.page = self.context.pages[0]
        await self.page.goto(self.url)

    async def asyncTearDown(self):
        await self.context.close()
        await self.playwright.stop()
        self.temp.cleanup()

    async def capture(self, label="Download", new_tab=False):
        ready = asyncio.Event()
        task = asyncio.create_task(exporter.capture_download(self.context, timeout=5, ready=ready))
        await ready.wait()
        page = self.page
        if new_tab:
            page = await self.context.new_page()
            await page.goto(self.url)
        await page.get_by_role("link", name=label, exact=True).click()
        return await task

    async def test_real_browser_download_and_resume(self):
        download = await self.capture()
        root = self.root / "output"
        manifest = exporter.load_manifest(root / exporter.MANIFEST_NAME)
        key = exporter.item_key("fixture:item")
        target = await exporter.download_pdf(download, root=root, folders=["KB", "Folder"],
                                             key=key, manifest=manifest)
        self.assertEqual(target.read_bytes(), PDF)
        self.assertEqual(exporter.verified_entry(root, manifest, key), target)

    async def test_new_tab_download(self):
        download = await self.capture(new_tab=True)
        path = self.root / "new-tab.pdf"
        await download.save_as(str(path))
        self.assertEqual(path.read_bytes(), PDF)

    async def test_html_with_pdf_filename_rejected(self):
        download = await self.capture(label="Invalid")
        manifest = {"version": 1, "items": {}}
        with self.assertRaises(exporter.ExportError):
            await exporter.download_pdf(download, root=self.root, folders=["output"],
                                        key=exporter.item_key("bad"), manifest=manifest)
        self.assertEqual(manifest["items"], {})

    async def test_no_download_timeout(self):
        with self.assertRaisesRegex(exporter.ExportError, "No download event"):
            await exporter.capture_download(self.context, timeout=0.05)

    async def test_closed_context(self):
        ready = asyncio.Event()
        task = asyncio.create_task(exporter.capture_download(self.context, timeout=5, ready=ready))
        await ready.wait()
        await self.context.close()
        with self.assertRaisesRegex(exporter.ExportError, "Browser closed"):
            await task


if __name__ == "__main__":
    unittest.main()
