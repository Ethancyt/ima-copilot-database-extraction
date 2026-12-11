"""First IMA browser export slice: manually select one PDF, capture, verify, resume.

No IMA selectors, private APIs, existing profiles, or Panda bridge are used.
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile


ROOT = Path(__file__).resolve().parent
MANIFEST_NAME = ".ima_export_manifest.json"
PROFILE = ROOT / ".ima-browser-profile"


class ExportError(Exception):
    """An actionable error whose message is safe to show in the terminal."""


def safe_component(value: str) -> str:
    """Make a portable Windows path component without interpreting paths."""
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value).strip(" .")
    if not value:
        value = "untitled"
    if re.match(r"^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)", value, re.I):
        value = "_" + value
    return value[:80].rstrip(" .")


def folder_parts(value: str) -> list[str]:
    parts = value.replace("\\", "/").split("/")
    if any(part.strip() in {"", ".", ".."} for part in parts):
        raise ExportError("Use a relative folder such as My KB/Research, without . or .. segments.")
    if re.match(r"^[a-zA-Z]:", value):
        raise ExportError("The folder must be relative to the output directory.")
    return [safe_component(part) for part in parts]


def item_key(value: str) -> str:
    # Hash a user-selected stable identity; never persist raw URLs or their tokens.
    return hashlib.sha256(value.strip().encode("utf-8")).hexdigest()


def contained_path(root: Path, relative: str) -> Path:
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()) or path == root.resolve():
        raise ExportError("A saved path points outside the output directory.")
    return path


def load_manifest(path: Path) -> dict:
    if not path.exists():
        return {"version": 1, "items": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("version") != 1 or not isinstance(data.get("items"), dict):
            raise ValueError
        for key, entry in data["items"].items():
            if not re.fullmatch(r"[a-f0-9]{64}", key) or not isinstance(entry, dict):
                raise ValueError
            if not isinstance(entry.get("path"), str):
                raise ValueError
            if not isinstance(entry.get("size"), int) or entry["size"] <= 0:
                raise ValueError
            if not re.fullmatch(r"[a-f0-9]{64}", str(entry.get("sha256", ""))):
                raise ValueError
            contained_path(path.parent, entry["path"])
        return data
    except (ValueError, AttributeError, OSError) as exc:
        raise ExportError("Manifest is invalid or unreadable. Preserve it and inspect it before retrying.") from exc


def save_manifest(path: Path, manifest: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".manifest-", suffix=".tmp", dir=path.parent)
    temp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(manifest, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def pdf_info(path: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        if not stream.read(5) == b"%PDF-":
            raise ExportError("The download is not a PDF (missing PDF header); no success was recorded.")
        stream.seek(0)
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
            size += len(chunk)
        stream.seek(max(0, size - 4096))
        if b"%%EOF" not in stream.read():
            raise ExportError("The PDF appears truncated (missing EOF marker); no success was recorded.")
    return size, digest.hexdigest()


def verified_entry(root: Path, manifest: dict, key: str) -> Path | None:
    entry = manifest["items"].get(key)
    if entry is None:
        return None
    path = contained_path(root, entry["path"])
    try:
        size, digest = pdf_info(path)
    except (OSError, ExportError):
        return None
    return path if size == entry["size"] and digest == entry["sha256"] else None


@contextmanager
def output_lock(root: Path):
    """Fail closed on concurrent writers; a crash leaves an inspectable lock."""
    root.mkdir(parents=True, exist_ok=True)
    lock = root / ".ima-export.lock"
    try:
        fd = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        raise ExportError("Output is locked. If no exporter is running, remove .ima-export.lock and retry.") from exc
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(str(os.getpid()))
        yield
    finally:
        lock.unlink(missing_ok=True)


async def launch_persistent_browser(playwright, *, channel: str):
    # Fixed dedicated profile: never attach to or copy an existing app/browser profile.
    return await playwright.chromium.launch_persistent_context(
        str(PROFILE), channel=None if channel == "chromium" else channel,
        headless=False, accept_downloads=True,
    )


async def prompt(message: str) -> str:
    try:
        return (await asyncio.to_thread(input, message)).strip()
    except EOFError as exc:
        raise ExportError("Run this command in an interactive PowerShell terminal.") from exc


async def wait_for_manual_login(page) -> None:
    await page.goto("https://ima.qq.com", wait_until="domcontentloaded", timeout=60000)
    print("Log in yourself in the browser, then open the knowledge base and chosen PDF.")
    print("Do not click Download yet. Login completion is confirmed by you, not inferred by this script.")
    if (await prompt("Press Enter when ready, or type q to quit: ")).lower() == "q":
        raise ExportError("Stopped before capturing any download.")


async def capture_download(context, *, timeout: float, ready=None):
    """Listen on all existing/new tabs while the user triggers a normal download."""
    loop = asyncio.get_running_loop()
    result = loop.create_future()
    pages = []

    def received(download):
        if not result.done():
            result.set_result(download)

    def closed(*_):
        if not result.done():
            result.set_exception(ExportError("Browser closed before a download was captured."))

    def attach(page):
        if page not in pages:
            pages.append(page)
            page.on("download", received)

    context.on("page", attach)
    context.on("close", closed)
    for page in context.pages:
        attach(page)
    try:
        print("Capture armed. Click the normal Download action for ONE PDF in the browser now.", flush=True)
        if ready:
            ready.set()
        return await asyncio.wait_for(result, timeout=timeout)
    except asyncio.TimeoutError as exc:
        raise ExportError("No download event arrived. A preview or Save dialog may not expose a browser download. No success was recorded.") from exc
    finally:
        context.remove_listener("page", attach)
        context.remove_listener("close", closed)
        for page in pages:
            page.remove_listener("download", received)


async def download_pdf(download, *, root: Path, folders: list[str], key: str,
                       manifest: dict, timeout: float = 180,
                       identity_source: str = "user-provided", folder_source: str = "user-provided") -> Path:
    """Persist original bytes only after download completion and basic PDF validation."""
    filename = safe_component(download.suggested_filename)
    if filename.lower().endswith(".pdf"):
        filename = filename[:-4]
    filename = safe_component(filename) + ".pdf"
    directory = contained_path(root, "/".join(folders))
    directory.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".download-", suffix=".part", dir=directory)
    os.close(fd)
    temp = Path(name)
    try:
        try:
            await asyncio.wait_for(download.save_as(str(temp)), timeout=timeout)
        except asyncio.TimeoutError as exc:
            await download.cancel()
            raise ExportError("Download did not finish within the timeout; no success was recorded.") from exc
        size, digest = pdf_info(temp)
        # A full identity hash and exclusive creation preserve distinct same-name items.
        stem = f"{Path(filename).stem}--{key}"
        index = 0
        while True:
            suffix = "" if index == 0 else f"-{index}"
            target = contained_path(root, str(directory.relative_to(root) / f"{stem}{suffix}.pdf"))
            try:
                # Hard-link the fully saved file atomically; never overwrite any existing file.
                os.link(temp, target)
                break
            except FileExistsError:
                index += 1
        manifest["items"][key] = {
            "path": target.relative_to(root).as_posix(), "size": size,
            "sha256": digest, "downloaded_at": datetime.now(timezone.utc).isoformat(),
            "identity_source": identity_source, "folder_source": folder_source,
        }
        save_manifest(root / MANIFEST_NAME, manifest)
        return target
    finally:
        temp.unlink(missing_ok=True)


def positive(value: str) -> float:
    result = float(value)
    if not 0 < result <= 3600:
        raise argparse.ArgumentTypeError("Use a timeout between 0 and 3600 seconds.")
    return result


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument("--output", type=Path, default=ROOT / "ima_export")
    result.add_argument("--folder", help="Relative KB/folder path; prompted if omitted")
    result.add_argument("--item-id", help="Stable unique identity including KB; prompted if omitted")
    result.add_argument("--channel", choices=["msedge", "chrome", "chromium"], default="msedge")
    result.add_argument("--timeout", type=positive, default=180, help="Seconds for capture and separately for download (default: 180)")
    result.add_argument("--check", action="store_true", help="Verify the local manifest and PDFs without launching a browser")
    return result


async def run(args) -> int:
    root = args.output.resolve()
    with output_lock(root):
        manifest = load_manifest(root / MANIFEST_NAME)
        if args.check:
            good = sum(verified_entry(root, manifest, key) is not None for key in manifest["items"])
            print(f"Verified {good}/{len(manifest['items'])} saved PDFs (local integrity only).")
            return 0 if good == len(manifest["items"]) else 1
        identity = args.item_id or await prompt("Stable item ID (include KB, or use KB/folder/exact title): ")
        if not identity.strip():
            raise ExportError("A stable item identity is required for resume.")
        key = item_key(identity)
        existing = verified_entry(root, manifest, key)
        if existing:
            print(f"Already downloaded and verified: {existing}")
            return 0
        folders = folder_parts(args.folder or await prompt("Knowledge base/folder path (e.g. My KB/Research): "))
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:
            raise ExportError("Playwright is missing. Run the setup command in README.md.") from exc
        async with async_playwright() as playwright:
            context = await launch_persistent_browser(playwright, channel=args.channel)
            try:
                page = context.pages[0] if context.pages else await context.new_page()
                await wait_for_manual_login(page)
                download = await capture_download(context, timeout=args.timeout)
                target = await download_pdf(download, root=root, folders=folders, key=key,
                                            manifest=manifest, timeout=args.timeout)
                print(f"Saved and verified: {target}")
            finally:
                await context.close()
    return 0


def main() -> int:
    try:
        return asyncio.run(run(parser().parse_args()))
    except KeyboardInterrupt:
        print("Stopped. Run --check before resuming.", file=sys.stderr)
        return 130
    except ExportError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        # Playwright exceptions can embed signed URLs or page content: do not print them.
        print(f"Export failed ({type(exc).__name__}). No new success is confirmed. "
              "Run --check; see README.md for browser/setup troubleshooting.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
