"""Independent native IMA connection test, confined to a dedicated local profile."""
from __future__ import annotations

import argparse
import asyncio
from collections import deque
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.request
import urllib.error
from urllib.parse import urlsplit

import browser_export as storage
import ima_protocol as protocol

ROOT = Path(__file__).resolve().parent
PROFILE = ROOT / ".ima-desktop-profile"
STATE_DIR = ROOT / ".ima-native"
STATE_FILE = STATE_DIR / "installation.json"
STATUS_FILE = STATE_DIR / "status.json"
EXTENSION_ID = "nkohmbngmopdajidckglcoehlaeepeoi"
ORIGIN = "chrome-extension://" + EXTENSION_ID
SCRIPT_NAME = "ima-python-test.js"
TAG = f'<script src="/assets/{SCRIPT_NAME}"></script>'
PORT = 49377
# Large research PDFs can legitimately take several minutes.  The previous
# fixed two-minute transfer deadline caused false failures on otherwise valid
# downloads, especially when three workers were active.
MEDIA_TRANSFER_TIMEOUT = 600
MEDIA_DOWNLOAD_TIMEOUT = MEDIA_TRANSFER_TIMEOUT + 30
MEDIA_TRANSFER_ATTEMPTS = 3
MEDIA_RETRY_DELAY = 2
ALLOWED_PATHS = {
    protocol.catalog_home_request().path,
    protocol.knowledge_base_page_request(1001, "cursor").path,
    protocol.folder_request("kb").path,
    protocol.permission_request("media").path,
    protocol.fresh_media_request("kb", "media").path,
}


class NativeError(Exception):
    pass


class BatchStopError(NativeError):
    """Session, throttling, or bridge failure that stops further batch requests."""


class SessionUnavailableError(BatchStopError):
    """Workers must drain before a ready session can be revalidated."""


def sha(data):
    return hashlib.sha256(data).hexdigest()


def write_json(path, value):
    storage.save_manifest(path, value)


def write_batch_error(path, stage, exc, **context):
    """Write safe batch diagnostics without recording signed URLs or payloads."""
    record = {"timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "stage": stage,
              "error_type": type(exc).__name__, "errno": getattr(exc, "errno", None),
              "winerror": getattr(exc, "winerror", None),
              "strerror": getattr(exc, "strerror", None)}
    filename = getattr(exc, "filename", None)
    if filename:
        record["filename"] = str(filename)[:512]
    for key, value in context.items():
        record[key] = str(value)[:512]
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as stream:
            json.dump(record, stream, ensure_ascii=False)
            stream.write("\n")
    except OSError:
        # Diagnostics must never become a second failure path.
        pass


def safe_child(root, path):
    path = Path(path).resolve()
    if not path.is_relative_to(root.resolve()) or path == root.resolve():
        raise NativeError("Path escapes the dedicated test directory")
    return path


def test_process_ids():
    """Inspect command lines in memory solely to identify our dedicated profile."""
    if sys.platform != "win32":
        return []
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
        '$ErrorActionPreference="Stop"; @(Get-CimInstance Win32_Process -Filter "name=\'ima.copilot.exe\'" | Select-Object ProcessId,CommandLine) | ConvertTo-Json -Compress'],
        capture_output=True, text=True, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode:
        raise NativeError("Cannot inspect IMA process state. Run this command in your normal PowerShell terminal.")
    rows = json.loads(result.stdout or "[]")
    rows = rows if isinstance(rows, list) else [rows]
    return [row["ProcessId"] for row in rows
            if str(PROFILE).lower() in (row.get("CommandLine") or "").lower()
            and "--type=" not in (row.get("CommandLine") or "")]


def close_test_ima(expected_pid=None):
    """Close only processes confirmed to use this exporter-created profile."""
    for pid in test_process_ids():
        if expected_pid is not None and pid != expected_pid:
            continue
        result = subprocess.run([str(Path(os.environ["SystemRoot"]) / "System32/taskkill.exe"),
            "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=15,
            creationflags=subprocess.CREATE_NO_WINDOW)
        if result.returncode:
            raise NativeError("Could not close the dedicated test instance; close its window manually")


def ensure_stopped():
    if test_process_ids():
        raise NativeError("Close the dedicated IMA test window before preparing or restoring it. Your normal IMA window may stay open.")


def selected_extension_manifest(profile=PROFILE):
    """Prefer the registered extension; a newer directory can be a staged update."""
    candidates = []
    for path in profile.glob(f"Default/Extensions/{EXTENSION_ID}/*/manifest.json"):
        path = safe_child(profile, path)
        manifest = json.loads(path.read_text(encoding="utf-8"))
        version = manifest.get("version", "")
        if not isinstance(version, str) or not re.fullmatch(r"\d+(?:\.\d+){0,3}", version):
            raise NativeError("Unrecognized IMA extension version")
        parts = tuple(map(int, version.split(".")))
        candidates.append((parts + (0,) * (4 - len(parts)), path))
    if not candidates:
        raise NativeError("No initialized IMA extension in the dedicated profile. Do not point this tool at your normal profile.")
    for name in ("Secure Preferences", "Preferences"):
        preferences = profile / "Default" / name
        if not preferences.is_file():
            continue
        try:
            data = json.loads(preferences.read_text(encoding="utf-8"))
            registered = data.get("extensions", {}).get("settings", {}).get(EXTENSION_ID, {}).get("path")
        except (OSError, ValueError):
            continue
        if not isinstance(registered, str):
            continue
        registered = safe_child(profile, profile / "Default/Extensions" / registered / "manifest.json")
        if any(path == registered for _, path in candidates):
            return registered
    newest = max(version for version, _ in candidates)
    matches = [path for version, path in candidates if version == newest]
    if len(matches) != 1:
        raise NativeError("Multiple copies of the newest IMA extension; refusing an ambiguous preparation")
    return matches[0]


def install_connector(profile=PROFILE, state_dir=STATE_DIR, token=None):
    profile, state_dir = profile.resolve(), state_dir.resolve()
    if state_dir.joinpath("installation.json").exists():
        raise NativeError("A test connector is already prepared. Use test, or restore before preparing again.")
    manifest_path = selected_extension_manifest(profile)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    entry = manifest.get("chrome_url_overrides", {}).get("allknowledge")
    if not isinstance(entry, str) or not re.fullmatch(r"[A-Za-z0-9_-]+\.html", entry):
        raise NativeError("Unrecognized IMA entry page")
    target = safe_child(profile, manifest_path.parent / entry)
    script = safe_child(profile, manifest_path.parent / "assets" / SCRIPT_NAME)
    before = target.read_bytes()
    html = before.decode("utf-8")
    if "panda-ima" in html.lower() or SCRIPT_NAME in html or script.exists():
        raise NativeError("This profile already contains a connector; no files were changed")
    match = re.search(r"<head\b[^>]*>", html, re.I)
    if not match:
        raise NativeError("IMA entry page has no head element")
    token = token or secrets.token_urlsafe(32)
    source = (ROOT / "native_connector.js").read_text(encoding="utf-8").replace(
        "__IMA_PYTHON_SETTINGS__", json.dumps({"origin": ORIGIN, "endpoint": f"ws://127.0.0.1:{PORT}", "token": token}))
    after = (html[:match.end()] + TAG + html[match.end():]).encode("utf-8")
    state_dir.mkdir(parents=True, exist_ok=True)
    backup = state_dir / "entry.original.html"
    backup.write_bytes(before)
    record = {"profile": str(profile), "entry": str(target), "script": str(script),
              "backup": str(backup), "before_sha256": sha(before), "after_sha256": sha(after),
              "script_sha256": sha(source.encode("utf-8")), "token": token,
              "version": manifest.get("version"), "port": PORT}
    # Save recovery metadata before edits. A failed prepare remains recoverable.
    write_json(state_dir / "installation.json", record)
    script.write_bytes(source.encode("utf-8"))
    temp = target.with_suffix(".ima-python.tmp")
    temp.write_bytes(after)
    os.replace(temp, target)
    return {"version": record["version"], "profile": str(profile)}


def load_installation(state_dir=STATE_DIR):
    try:
        return json.loads((state_dir / "installation.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise NativeError("Run prepare first; no readable connector installation exists") from exc


def restore_connector(profile=PROFILE, state_dir=STATE_DIR):
    record = load_installation(state_dir)
    target = safe_child(profile, record["entry"])
    script = safe_child(profile, record["script"])
    backup = safe_child(state_dir, record["backup"])
    if script.exists() and sha(script.read_bytes()) != record["script_sha256"]:
        raise NativeError("Connector changed since preparation; refusing to remove it")
    if not target.exists():
        before = backup.read_bytes()
        if sha(before) != record["before_sha256"]:
            raise NativeError("Backup checksum failed")
        script.unlink(missing_ok=True)
        (state_dir / "installation.json").unlink()
        return
    current = target.read_bytes()
    if sha(current) not in (record["after_sha256"], record["before_sha256"]):
        raise NativeError("IMA entry changed since preparation; refusing to overwrite it")
    before = backup.read_bytes()
    if sha(before) != record["before_sha256"]:
        raise NativeError("Backup checksum failed")
    temp = target.with_suffix(".ima-python.tmp")
    temp.write_bytes(before)
    os.replace(temp, target)
    script.unlink(missing_ok=True)
    (state_dir / "installation.json").unlink()


def connector_is_current(record, profile=PROFILE):
    entry = safe_child(profile, record["entry"])
    script = safe_child(profile, record["script"])
    return (entry.parent == selected_extension_manifest(profile).parent and
            entry.is_file() and script.is_file() and
            sha(entry.read_bytes()) == record.get("after_sha256") and
            sha(script.read_bytes()) == record.get("script_sha256"))


def refresh_connector(profile=PROFILE, state_dir=STATE_DIR):
    """Repair only recoverable exporter edits, with the dedicated app stopped."""
    record = load_installation(state_dir)
    if connector_is_current(record, profile):
        return record
    ensure_stopped()
    restore_connector(profile, state_dir)
    info = install_connector(profile, state_dir)
    print(f"Refreshed connector for IMA {info['version']} after an extension update.", flush=True)
    return load_installation(state_dir)


async def wait_for_initial_session(bridge, timeout, reopen=None, profile=PROFILE,
                                   state_dir=STATE_DIR, poll_interval=2):
    """IMA can unpack clean extension files after the pre-launch preparation."""
    async def wait():
        repairs = 0
        while not bridge.ready.is_set():
            try:
                await asyncio.wait_for(bridge.ready.wait(), poll_interval)
                return
            except asyncio.TimeoutError:
                pass
            # Only the normal launch flow may reattach during its own startup.
            # A connected page (including one waiting for login) is left alone.
            if reopen is None or bridge.connection is not None:
                continue
            if not any(profile.glob(f"Default/Extensions/{EXTENSION_ID}/*/manifest.json")):
                continue  # IMA may be between deleting and unpacking a version.
            record = load_installation(state_dir)
            if connector_is_current(record, profile):
                continue
            if repairs >= 2:
                raise NativeError("IMA repeatedly replaced the connector during startup. Close the dedicated window and retry.")
            # This dedicated instance was launched by connection_test. Restore
            # still requires known hashes; unknown edits are never overwritten.
            restore_connector(profile, state_dir)
            info = install_connector(profile, state_dir, token=bridge.token)
            repairs += 1
            print(f"IMA replaced extension files during startup. Reattached connector for {info['version']}; "
                  "reopening Knowledge Base. If Python keeps waiting, press Ctrl+R once in that IMA window.", flush=True)
            reopen()
    await asyncio.wait_for(wait(), timeout)


def select_media_url(value):
    value = protocol._unwrap(value)
    nested = value.get("jump_url_info") or value.get("jumpUrlInfo") or {}
    if not isinstance(nested, dict):
        raise NativeError("Invalid media descriptor")
    action = value.get("action", nested.get("action"))
    if action is not None and str(action) != "1":
        raise NativeError("IMA did not authorize an original-file download")
    url = nested.get("url") or value.get("jump_url")
    validate_media_url(url)
    return url


def validate_media_url(url):
    try:
        p = urlsplit(url)
        host = p.hostname or ""
        allowed = any(host == suffix or host.endswith("." + suffix) for suffix in ("ima.qq.com", "ima.myqcloud.com"))
        if p.scheme != "https" or p.username or p.password or p.port not in (None, 443) or not allowed:
            raise ValueError
    except (TypeError, ValueError):
        raise NativeError("Media URL is outside the observed IMA download hosts") from None


class RedirectPolicy(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_media_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class MediaDownload:
    def __init__(self, url, filename, still_current, timeout=MEDIA_TRANSFER_TIMEOUT):
        validate_media_url(url)
        self.url, self.suggested_filename = url, filename
        self.still_current = still_current
        self.timeout = timeout
        self.stop = threading.Event()

    def _save(self, path):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), RedirectPolicy())
        deadline, size = time.monotonic() + self.timeout, 0
        try:
            with opener.open(self.url, timeout=30) as response, open(path, "wb") as output:
                if response.status != 200:
                    raise NativeError("Media transfer did not return a full file")
                length = response.headers.get("Content-Length")
                expected = int(length) if length is not None else None
                if expected is not None and not 0 < expected <= 1024**3:
                    raise NativeError("Unexpected media size")
                while True:
                    if self.stop.is_set() or time.monotonic() > deadline:
                        raise NativeError("Media transfer cancelled or timed out")
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > 1024**3:
                        raise NativeError("Media exceeds the one-gigabyte test limit")
                    output.write(chunk)
                if expected is not None and size != expected:
                    raise NativeError("Media transfer was truncated")
        except NativeError:
            raise
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                raise BatchStopError("Media server rate limit reached; retry the batch later") from None
            raise NativeError(f"Media transfer returned HTTP {exc.code}") from None
        except Exception:
            raise NativeError("Media transfer failed; the URL may have expired or access was denied") from None

    async def save_as(self, path):
        task = asyncio.create_task(asyncio.to_thread(self._save, path))
        try:
            await asyncio.shield(task)
            self.still_current()
        except asyncio.CancelledError:
            self.stop.set()
            try:
                await asyncio.shield(task)
            except Exception:
                pass
            raise

    async def cancel(self):
        self.stop.set()


class NativeBridge:
    def __init__(self, token, status_file=STATUS_FILE):
        self.token, self.status_file = token, status_file
        self.connection = None
        self.state = {"connected": False, "native": False, "session": False}
        self.ready = asyncio.Event()
        self.pending = {}
        self.epoch = 0
        self.request_lock = asyncio.Lock()
        self.stop_reason = None
        self.stop_error_type = BatchStopError
        self.rejected_session_key = None
        self.relaunch = None
        self.relaunch_interval = 60
        self._last_relaunch = 0.0

    def status(self, **updates):
        self.state.update(updates)
        write_json(self.status_file, self.state)

    async def handler(self, connection):
        accepted = False
        try:
            hello = json.loads(await asyncio.wait_for(connection.recv(), 5))
            supplied = hello.get("token") if isinstance(hello, dict) else None
            if hello.get("type") != "hello" or not isinstance(supplied, str) or not hmac.compare_digest(supplied, self.token):
                await connection.close(1008, "Pairing failed")
                return
            if self.connection is not None:
                await connection.close(1008, "Another test page is connected")
                return
            self.connection = connection
            accepted = True
            self.epoch += 1
            self.status(connected=True, native=False, session=False)
            print("Connected to the dedicated IMA page. Waiting for native support and login.", flush=True)
            async for raw in connection:
                message = json.loads(raw)
                if not isinstance(message, dict):
                    continue
                if message.get("type") == "state":
                    native, session = message.get("native") is True, message.get("session") is True
                    generation = message.get("generation")
                    if type(generation) is not int or generation < 0:
                        continue
                    # Older installed connectors keep advertising cached credentials
                    # after BUSINESS_41. A heartbeat is not evidence of fresh login.
                    if (self.epoch, generation) == self.rejected_session_key:
                        session = False
                    self.status(native=native, session=session, generation=generation,
                                version=str(message.get("version", "unknown"))[:32])
                    if native and session:
                        self.ready.set()
                    else:
                        self.ready.clear()
                elif message.get("type") == "result":
                    future = self.pending.get(message.get("id"))
                    if future is not None and not future.done():
                        future.set_result(message)
        except Exception:
            # Never log frames, pairing tokens, signed URLs, or browser responses.
            pass
        finally:
            if accepted:
                self.connection = None
                self.ready.clear()
                self.epoch += 1
                self.status(connected=False, native=False, session=False)
                for future in self.pending.values():
                    if not future.done():
                        future.set_exception(SessionUnavailableError("IMA connection closed"))

    def session_key(self):
        if self.connection is None:
            raise SessionUnavailableError("IMA connection closed")
        if not self.state.get("session") or (self.epoch, self.state.get("generation")) == self.rejected_session_key:
            raise SessionUnavailableError("IMA login/session is unavailable; reopen Knowledge Base or log in")
        if not self.ready.is_set() or not self.state.get("native"):
            raise SessionUnavailableError("IMA native interface is temporarily unavailable")
        return self.epoch, self.state["generation"]

    def assert_session(self, key):
        if self.session_key() != key:
            raise SessionUnavailableError("IMA session changed; access must be revalidated")

    def relaunch_if_idle(self):
        """Reopen the dedicated IMA app only while no page is connected at all."""
        if (self.connection is None and self.relaunch is not None
                and time.monotonic() - self._last_relaunch >= self.relaunch_interval):
            self._last_relaunch = time.monotonic()
            try:
                self.relaunch()
            except (NativeError, OSError) as exc:
                print(f"Relaunch failed: {exc}", flush=True)
            else:
                print("Relaunched the dedicated IMA window; waiting for it to connect.", flush=True)

    async def recover_session(self, kb, timeout):
        """Called with no active workers; kb is None before initial KB selection."""
        if self.stop_reason and self.stop_error_type is not SessionUnavailableError:
            raise BatchStopError(self.stop_reason)
        async def revalidate():
            while True:
                self.relaunch_if_idle()
                try:
                    await asyncio.wait_for(self.ready.wait(), self.relaunch_interval)
                except asyncio.TimeoutError:
                    continue
                try:
                    new_key = self.session_key()
                    self.stop_reason = None
                    bases = await list_knowledge_bases(self, new_key)
                    if kb is not None:
                        expected = kb.get("api_knowledge_base_id") or kb["id"]
                        if not any((base.get("api_knowledge_base_id") or base["id"]) == expected for base in bases):
                            raise BatchStopError("Selected knowledge base is unavailable in the recovered session")
                    self.assert_session(new_key)
                    return new_key
                except SessionUnavailableError:
                    # A page can reconnect before its native/login state settles.
                    # Remain inside the same bounded recovery window.
                    await asyncio.sleep(0.5)
        try:
            return await asyncio.wait_for(revalidate(), timeout)
        except asyncio.TimeoutError:
            raise BatchStopError("Session recovery timed out; log in and reopen Knowledge Base, then rerun the same command") from None

    async def request(self, request, session_key):
        # The installed connector accepts one native operation at a time. File
        # transfers overlap this lane; crypto-token updates never overlap each other.
        async with self.request_lock:
            if self.stop_reason:
                raise self.stop_error_type(self.stop_reason)
            try:
                return await self._request(request, session_key)
            except (BatchStopError, asyncio.TimeoutError) as exc:
                self.stop_reason = str(exc) if isinstance(exc, BatchStopError) else "Native request timed out"
                self.stop_error_type = SessionUnavailableError if isinstance(exc, SessionUnavailableError) else BatchStopError
                raise self.stop_error_type(self.stop_reason) from None

    async def _request(self, request, session_key):
        from websockets.exceptions import ConnectionClosed
        self.assert_session(session_key)
        if request.path not in ALLOWED_PATHS:
            raise NativeError("Request is outside the read-only test operations")
        await asyncio.sleep(0.75)
        self.assert_session(session_key)
        identity = secrets.token_hex(12)
        future = asyncio.get_running_loop().create_future()
        self.pending[identity] = future
        try:
            try:
                await self.connection.send(json.dumps({"type": "request", "id": identity,
                    "path": request.path, "payload": request.payload, "generation": session_key[1]}))
            except ConnectionClosed:
                raise SessionUnavailableError("IMA connection closed while sending a request") from None
            result = await asyncio.wait_for(future, 65)
            if result.get("ok") is not True:
                code = result.get("code", "OPERATION_FAILED")
                if not isinstance(code, str) or not re.fullmatch(r"[A-Z0-9_-]{1,64}", code):
                    code = "OPERATION_FAILED"
                # Installed IMA 5.12.8 defines LoginExpired=41 and TokenExpired=600001.
                # Handle raw BUSINESS codes too, without requiring a connector reinstall.
                if code in {"LOGIN_REQUIRED", "BUSINESS_41", "BUSINESS_600001"}:
                    self.rejected_session_key = session_key
                    if (self.epoch, self.state.get("generation")) == session_key:
                        self.ready.clear()
                        self.status(session=False, login_error=code)
                    raise SessionUnavailableError(
                        f"IMA login expired ({code}); log in in the dedicated IMA window and reopen Knowledge Base")
                error_type = NativeError if code == "PERMISSION_DENIED" else BatchStopError
                if code in {"SESSION_CHANGED", "NATIVE_UNAVAILABLE"}:
                    error_type = SessionUnavailableError
                raise error_type(f"IMA operation stopped: {code}")
            self.assert_session(session_key)
            return result["data"]
        finally:
            self.pending.pop(identity, None)


async def list_knowledge_bases(bridge, key):
    first = protocol.normalize_knowledge_bases(await bridge.request(protocol.catalog_home_request(), key))
    output = {item["id"]: item for item in first["knowledge_bases"]}
    pending = deque(first["pending_groups"])
    guards = {kind: protocol.CursorGuard() for kind in protocol.RELATIONS}
    for item in pending:
        guards[item["type"]].advance(None, item["cursor"])
    pages = 1
    while pending:
        if pages >= 1001 or len(output) > 10000:
            raise NativeError("Knowledge-base scan exceeded its test limit")
        entry = pending.popleft()
        page = protocol.normalize_knowledge_bases(await bridge.request(
            protocol.knowledge_base_page_request(entry["type"], entry["cursor"]), key))
        pages += 1
        output.update((item["id"], item) for item in page["knowledge_bases"])
        for continuation in page["pending_groups"]:
            if continuation["type"] != entry["type"]:
                raise NativeError("Knowledge-base continuation changed category")
            guards[entry["type"]].advance(entry["cursor"], continuation["cursor"])
            pending.append(continuation)
    return list(output.values())


async def scan_folder(bridge, key, kb, folder):
    cursor, result, guard = "", [], protocol.CursorGuard()
    for _ in range(100):
        value = await bridge.request(protocol.folder_request(kb["api_knowledge_base_id"] or kb["id"],
            root_folder_id=kb["root_folder_id"], folder_id=folder, cursor=cursor), key)
        page = protocol.normalize_catalog_page(value, folder)
        if not page["complete_page"]:
            raise NativeError("IMA returned unrecognized items; folder is incomplete")
        result.extend(page["nodes"])
        following = page["next_cursor"]
        guard.advance(cursor, following)
        if following is None:
            return list({(item["kind"], item["id"]): item for item in result}.values())
        cursor = following
    raise NativeError("Folder exceeded the 100-page test limit")


class ScanSession:
    """Carry the current session through serial catalog reads and recursive scans."""

    def __init__(self, bridge, key, timeout=600):
        self.bridge, self.key, self.timeout = bridge, key, timeout
        self.kb = None

    async def run(self, operation, *args):
        for attempt in range(4):
            try:
                result = await operation(self.bridge, self.key, *args)
                self.bridge.assert_session(self.key)
                return result
            except SessionUnavailableError as exc:
                if attempt == 3:
                    raise BatchStopError("Catalog session repeatedly changed; reopen IMA and resume") from None
                print(f"Catalog scan paused: {exc}. Waiting up to {self.timeout:g}s for IMA. "
                      "If needed, log in and reopen Knowledge Base.", flush=True)
                self.key = await self.bridge.recover_session(self.kb, self.timeout)
                print("IMA access revalidated. Retrying the interrupted catalog listing.", flush=True)
                # Retry the entire folder, with a fresh cursor and result list.
                # Already completed folders remain in the recursive caller.


def backup_path_parts(value):
    """Validate a user-supplied relative IMA folder path without resolving it locally."""
    if value is None or not value.strip():
        return []
    if re.match(r"^[a-zA-Z]:", value):
        raise NativeError("The IMA folder must be relative, not a local drive path")
    parts = value.replace("\\", "/").split("/")
    if any(not part.strip() or part.strip() in {".", ".."} for part in parts):
        raise NativeError("Use a relative IMA folder such as 2026-1月/1月4日")
    return [part.strip() for part in parts]


async def resolve_folder_path(bridge, key, kb, folder_path, *, scan_session=None):
    """Resolve a relative folder name path to the native folder ID."""
    parts = backup_path_parts(folder_path)
    folder = None
    for part in parts:
        listing = (await scan_session.run(scan_folder, kb, folder) if scan_session is not None
                   else await scan_folder(bridge, key, kb, folder))
        matches = [node for node in listing
                   if node["kind"] == "folder" and node["name"] == part]
        if not matches:
            raise NativeError(f"IMA folder not found: {folder_path}")
        if len(matches) > 1:
            raise NativeError(f"IMA folder path is ambiguous: {folder_path}")
        folder = matches[0]["id"]
    return folder, parts


async def collect_backup_nodes(bridge, key, kb, folder=None, folders=None, visited=None, *, scan_session=None):
    """Recursively collect PDFs and attach each file's preserved output folders."""
    folders = list(folders or [])
    visited = set() if visited is None else visited
    if folder is not None:
        if folder in visited:
            raise NativeError("Folder traversal cycle")
        visited.add(folder)
    label = "/".join(folders)
    if not label and isinstance(kb, dict):
        label = kb["name"]
    if bridge is not None and hasattr(bridge, "status"):
        bridge.status(stage="scanning", backup_folder=label)
    print(f"Scanning IMA folder: {label}", flush=True)
    listing = (await scan_session.run(scan_folder, kb, folder) if scan_session is not None
               else await scan_folder(bridge, key, kb, folder))
    print(f"Scanned {label}: {len(listing)} catalog items", flush=True)
    nodes = []
    for node in listing:
        if node["kind"] == "folder":
            nodes.extend(await collect_backup_nodes(bridge, key, kb, node["id"],
                folders + [node["name"]], visited, scan_session=scan_session))
        elif node["pdf_candidate"]:
            item = dict(node)
            item["_export_folders"] = folders
            nodes.append(item)
    return nodes


async def choose(items, label):
    if not items:
        raise NativeError(f"No {label} available")
    for number, item in enumerate(items, 1):
        print(f"{number}. {item['name']} [{item.get('kind', item.get('relation_type', ''))}]", flush=True)
    value = await storage.prompt(f"Select {label} number, or q to stop: ")
    if value.lower() == "q":
        raise NativeError("Stopped by user")
    try:
        number = int(value)
        if not 1 <= number <= len(items):
            raise ValueError
        return items[number - 1]
    except ValueError:
        raise NativeError("Invalid selection; rerun the test") from None


def parse_batch_selection(value, items):
    """A sole folder opens it; numbers/ranges or 'all' select PDFs in this folder."""
    value = value.strip().lower()
    if value == "q":
        raise NativeError("Stopped by user")
    if value == "all":
        selected = [item for item in items if item.get("pdf_candidate")]
    else:
        numbers = set()
        for part in value.split(","):
            match = re.fullmatch(r"\s*(\d+)\s*(?:-\s*(\d+)\s*)?", part)
            if not match:
                raise NativeError("Use a number, comma-separated numbers, a range such as 1-10, or all")
            first, last = int(match[1]), int(match[2] or match[1])
            if not 1 <= first <= last <= len(items):
                raise NativeError("Selection is outside the displayed list")
            numbers.update(range(first, last + 1))
        selected = [items[n - 1] for n in sorted(numbers)]
    if not selected:
        raise NativeError("No PDFs selected in this folder")
    if len(selected) == 1 and selected[0].get("kind") == "folder":
        return selected[0]
    if any(not item.get("pdf_candidate") for item in selected):
        raise NativeError("Open a folder by its number first; a batch can contain only PDFs")
    return selected


async def choose_batch(items):
    if not items:
        raise NativeError("No folders or PDFs available")
    for number, item in enumerate(items, 1):
        print(f"{number}. {item['name']} [{item['kind']}]", flush=True)
    while True:
        value = await storage.prompt("Folder number, PDF numbers (1,3,5-10), all PDFs here, or q: ")
        try:
            return parse_batch_selection(value, items)
        except NativeError as exc:
            if value.strip().lower() == "q":
                raise
            print(str(exc), flush=True)


async def _disk_operation(function, *args):
    """Keep native replies flowing; drain disk work before releasing output locks."""
    task = asyncio.create_task(asyncio.to_thread(function, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await asyncio.shield(task)
        except Exception:
            pass
        raise


async def _download_selected(bridge, key, kb, node, folders, root, manifest):
    """Caller holds the output lock and owns the shared manifest on this event loop."""
    kb_id = kb["api_knowledge_base_id"] or kb["id"]
    identity = storage.item_key(kb_id + ":" + node["media_id"])
    # Resuming thousands of files must not monopolize the event loop while other
    # workers wait for native replies. Give the reader only this item's snapshot.
    entry = manifest["items"].get(identity)
    snapshot = {"items": {identity: dict(entry)} if entry is not None else {}}
    existing = await _disk_operation(storage.verified_entry, root, snapshot, identity)
    if existing:
        return existing, True

    for attempt in range(1, MEDIA_TRANSFER_ATTEMPTS + 1):
        try:
            # Fetch permission and a fresh signed URL on every retry.  A URL
            # from a failed transfer must never be reused.
            permission = protocol._unwrap(await bridge.request(protocol.permission_request(node["media_id"]), key))
            audit = permission.get("media_audit_status")
            if audit is not None and (type(audit) is not int or not 0 <= audit <= 4 or audit == 4):
                raise NativeError("IMA audit status does not allow this download")
            media = await bridge.request(protocol.fresh_media_request(kb_id, node["media_id"],
                share_id=node["share_id"], source_knowledge_base_id=node["source_knowledge_base_id"]), key)
            download = MediaDownload(select_media_url(media), node["name"], lambda: bridge.assert_session(key))
            target = await storage.download_pdf(download, root=root,
                folders=[storage.safe_component(p) for p in folders], key=identity, manifest=manifest,
                timeout=MEDIA_DOWNLOAD_TIMEOUT, identity_source="ima-native", folder_source="ima-native")
            return target, False
        except (NativeError, storage.ExportError) as exc:
            if attempt == MEDIA_TRANSFER_ATTEMPTS or not _retryable_media_error(exc):
                raise
            await asyncio.sleep(MEDIA_RETRY_DELAY * attempt)


def _retryable_media_error(exc):
    """Return whether a failed transfer is safe to retry with a fresh URL."""
    message = str(exc)
    if re.fullmatch(r"Media transfer returned HTTP (500|502|503|504|520|521|522|523|524|525|526)", message):
        return True
    return message in {
        "Media transfer cancelled or timed out",
        "Media transfer was truncated",
        "Media transfer failed; the URL may have expired or access was denied",
        "Download did not finish within the timeout; no success was recorded.",
    }


async def download_selection(bridge, key, kb, node, folders, root):
    with storage.output_lock(root):
        manifest = await _disk_operation(storage.load_manifest, root / storage.MANIFEST_NAME)
        target, _ = await _download_selected(bridge, key, kb, node, folders, root, manifest)
        return target


async def download_batch(bridge, key, kb, nodes, folders, root, *, concurrency=3, report_dir=None, session_wait=600):
    if not 1 <= concurrency <= 3 or not nodes or any(not n.get("pdf_candidate") for n in nodes):
        raise NativeError("Select PDFs and use between one and three workers")
    nodes = list({n["media_id"]: n for n in nodes}.values())
    root = root.resolve()
    report_dir = report_dir or STATE_DIR / "batches"
    report_path = report_dir / (time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(4) + ".json")
    error_log = report_path.with_suffix(".errors.jsonl")
    report = {"version": 1, "knowledge_base": kb["name"], "folders": folders,
              "concurrency": concurrency, "stage": "running", "error_log": str(error_log), "items": [
                  {"media_id": n["media_id"], "name": n["name"], "status": "pending",
                   "folders": n.get("_export_folders", folders)} for n in nodes]}
    started, done, last_checkpoint = time.monotonic(), 0, 0.0
    stopped = asyncio.Event()
    terminal_stop = asyncio.Event()
    session_failed = set()
    checkpoint_lock = asyncio.Lock()
    queue = asyncio.Queue()
    for index in range(len(nodes)):
        queue.put_nowait(index)

    async def checkpoint(force=False):
        nonlocal last_checkpoint
        async with checkpoint_lock:
            # Check the throttle before scanning all rows. In particular, avoid
            # repeated writes while done == 0 and the first workers start.
            if not force and last_checkpoint and time.monotonic() - last_checkpoint < 2:
                return
            report["elapsed_seconds"] = round(time.monotonic() - started, 2)
            report["counts"] = {status: 0 for status in (
                "pending", "running", "downloaded", "skipped", "failed", "not_started", "cancelled")}
            for row in report["items"]:
                report["counts"][row["status"]] += 1
            # Workers may update rows while the disk write runs. Never serialize
            # their live mutable report, or let older writes replace newer ones.
            snapshot = {**report, "counts": dict(report["counts"]),
                        "items": [dict(row) for row in report["items"]]}
            for attempt in range(1, 6):
                try:
                    await _disk_operation(write_json, report_path, snapshot)
                    last_checkpoint = time.monotonic()
                    return
                except PermissionError as exc:
                    write_batch_error(error_log, "checkpoint", exc, report_path=report_path,
                                      attempt=attempt)
                    if attempt == 5:
                        raise
                    await asyncio.sleep(0.25 * attempt)

    with storage.output_lock(root):
        manifest = await _disk_operation(storage.load_manifest, root / storage.MANIFEST_NAME)
        await checkpoint()
        print(f"Selected {len(nodes)} PDFs; {concurrency} workers. Report: {report_path}", flush=True)

        async def worker():
            nonlocal done
            while not stopped.is_set():
                try:
                    index = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                row = report["items"][index]
                row["status"] = "running"
                try:
                    await checkpoint()
                    item_folders = nodes[index].get("_export_folders", folders)
                    target, skipped = await _download_selected(bridge, key, kb, nodes[index], item_folders, root, manifest)
                    row.update(status="skipped" if skipped else "downloaded", path=target.relative_to(root).as_posix())
                except asyncio.CancelledError:
                    row["status"] = "cancelled"
                    raise
                except SessionUnavailableError as exc:
                    stopped.set()
                    session_failed.add(index)
                    if not terminal_stop.is_set():
                        bridge.stop_reason = str(exc)
                        bridge.stop_error_type = SessionUnavailableError
                        report["stop_reason"] = str(exc)
                    row.update(status="failed", error=str(exc))
                except BatchStopError as exc:
                    stopped.set()
                    terminal_stop.set()
                    bridge.stop_reason = str(exc)
                    bridge.stop_error_type = BatchStopError
                    row.update(status="failed", error=str(exc))
                    report["stop_reason"] = str(exc)
                except (NativeError, storage.ExportError, protocol.ProtocolError) as exc:
                    row.update(status="failed", error=str(exc))
                except Exception as exc:
                    # Storage/unexpected failures stop new work. Raw exception text may carry URLs.
                    write_batch_error(error_log, "worker", exc, item=row["name"], media_id=row["media_id"])
                    stopped.set()
                    terminal_stop.set()
                    bridge.stop_reason = "Unexpected batch error"
                    bridge.stop_error_type = BatchStopError
                    row.update(status="failed", error=type(exc).__name__)
                    report["stop_reason"] = "Unexpected batch error: " + type(exc).__name__
                finally:
                    done += 1
                    queue.task_done()
                    await checkpoint()
                    detail = f" — {row['error']}" if row.get("error") else ""
                    print(f"[{done}/{len(nodes)}] {row['status']}: {row['name']}{detail}", flush=True)

        workers = []
        recovery_failures, last_progress = 0, -1
        try:
            while True:
                workers = [asyncio.create_task(worker()) for _ in range(min(concurrency, queue.qsize()))]
                await asyncio.gather(*workers)
                if not session_failed or terminal_stop.is_set():
                    break
                progress = sum(row["status"] in ("downloaded", "skipped") for row in report["items"])
                recovery_failures = recovery_failures + 1 if progress == last_progress else 1
                last_progress = progress
                if recovery_failures > 3:
                    report["stop_reason"] = "Session recovery repeatedly failed to make progress; reopen IMA and resume"
                    break
                report["stage"] = "waiting_for_session"
                incident = {"elapsed_seconds": round(time.monotonic() - started, 2),
                            "reason": report["stop_reason"], "affected_items": len(session_failed)}
                # Append immutable records so checkpoint snapshots remain stable.
                report["session_recoveries"] = report.get("session_recoveries", []) + [incident]
                await checkpoint(force=True)
                print(f"Paused: {report['stop_reason']}. Waiting up to {session_wait:g}s for IMA. "
                      "If needed, log in in the dedicated IMA window and reopen Knowledge Base. "
                      "The backup will continue after access is checked.", flush=True)
                try:
                    key = await bridge.recover_session(kb, session_wait)
                except (NativeError, protocol.ProtocolError) as exc:
                    report["stop_reason"] = str(exc)
                    break
                bridge.stop_reason = None
                stopped.clear()
                # Retry only session-interrupted files; preserve earlier transfer failures.
                remaining = list(sorted(session_failed))
                while not queue.empty():
                    remaining.append(queue.get_nowait())
                    queue.task_done()
                for index in remaining:
                    row = report["items"][index]
                    if index in session_failed:
                        done -= 1
                        row.update(status="pending")
                        row.pop("error", None)
                    queue.put_nowait(index)
                session_failed.clear()
                report.pop("stop_reason", None)
                report["stage"] = "running"
                await checkpoint(force=True)
                print("IMA session recovered and knowledge-base access checked. Resuming backup.", flush=True)
            report["stage"] = "stopped" if stopped.is_set() else "finished"
        except BaseException:
            stopped.set()
            for task in workers:
                task.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            report["stage"] = "interrupted"
            raise
        finally:
            for row in report["items"]:
                if row["status"] == "pending":
                    row["status"] = "not_started"
            report["complete"] = all(r["status"] in ("downloaded", "skipped") for r in report["items"])
            await checkpoint(force=True)
    return report_path, report


def launch_test_ima(executable):
    if not executable.is_file():
        raise NativeError("IMA executable not found")
    record = load_installation()
    if not connector_is_current(record):
        raise NativeError("The prepared IMA connector is stale; restore and prepare it again before testing")
    return subprocess.Popen([str(executable), "--user-data-dir=" + str(PROFILE),
        "--no-first-run", "--no-default-browser-check", "--new-window",
        ORIGIN + "/index.html?ima_python_run=" + secrets.token_hex(6)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).pid


async def connection_test(args):
    from websockets.asyncio.server import serve
    record = load_installation() if args.no_launch else refresh_connector()
    bridge = NativeBridge(record["token"])
    if not args.no_launch:
        bridge.relaunch = lambda: launch_test_ima(args.exe)
    bridge.status(stage="waiting_for_ima")
    launcher_pid = None
    async with serve(bridge.handler, "127.0.0.1", PORT, origins=[ORIGIN],
                     max_size=8 * 1024 * 1024, logger=__import__("logging").getLogger("ima-native-silent")):
        if not args.no_launch:
            if test_process_ids():
                raise NativeError("A previous test instance is still running. Run 'ima_desktop.py close', then retry.")
            launcher_pid = launch_test_ima(args.exe)
        print("Test listener ready. Log in manually in the dedicated IMA window, then open Knowledge Base.", flush=True)
        print("If Knowledge Base is already open but Python keeps waiting, press Ctrl+R once in the dedicated IMA window.", flush=True)
        try:
            await wait_for_initial_session(bridge, args.wait,
                reopen=None if args.no_launch else lambda: launch_test_ima(args.exe))
            key = bridge.session_key()
            scan_session = ScanSession(bridge, key, args.session_wait)
            bridge.status(stage="listing")
            bases = await scan_session.run(list_knowledge_bases)
            write_json(STATE_DIR / "knowledge_bases.json", {"source": "ima-native", "complete": True, "knowledge_bases": bases})
            bridge.status(stage="catalog_saved", knowledge_base_count=len(bases))
            print(f"Listed {len(bases)} knowledge bases. Saved .ima-native/knowledge_bases.json", flush=True)
            if args.list_only:
                for item in bases:
                    print(f"{item['name']} [{item['relation_type']}]", flush=True)
                return
            if args.backup and not args.knowledge_base:
                raise NativeError("--backup requires --knowledge-base with the exact IMA knowledge-base name")
            if not args.backup and (args.knowledge_base or args.folder):
                raise NativeError("--knowledge-base and --folder require --backup")
            if args.backup:
                matches = [item for item in bases if item["name"] == args.knowledge_base]
                if not matches:
                    raise NativeError(f"Knowledge base not found: {args.knowledge_base}")
                if len(matches) > 1:
                    raise NativeError(f"Knowledge base name is ambiguous: {args.knowledge_base}")
                kb = matches[0]
                scan_session.kb = kb
                folder_id, folder_parts = await resolve_folder_path(bridge, scan_session.key, kb, args.folder,
                                                                   scan_session=scan_session)
                folders = [kb["name"]] + folder_parts
                bridge.status(stage="scanning", backup_folder="/".join(folders))
                selection = await collect_backup_nodes(bridge, scan_session.key, kb, folder_id, folders,
                                                       scan_session=scan_session)
                if not selection:
                    raise NativeError("No PDFs found in the requested IMA folder")
                print(f"Recursive scan found {len(selection)} PDFs", flush=True)
                report_path, report = await download_batch(bridge, scan_session.key, kb, selection, folders,
                    args.output.resolve(), concurrency=args.concurrency, session_wait=args.session_wait)
                counts = report["counts"]
                bridge.status(stage="backup_complete" if report["complete"] else "backup_incomplete", batch_counts=counts)
                print(f"Backup: {counts['downloaded']} downloaded, {counts['skipped']} skipped, "
                      f"{counts['failed']} failed, {counts['not_started']} not started in {report['elapsed_seconds']}s.", flush=True)
                print(f"Report: {report_path}", flush=True)
                if not report["complete"]:
                    if report.get("stop_reason"):
                        print(f"Stop reason: {report['stop_reason']}", flush=True)
                    raise NativeError("Backup incomplete. Re-run the same command to resume verified files.")
                return

            kb = await choose(bases, "knowledge base")
            scan_session.kb = kb
            folders, folder, visited = [kb["name"]], None, set()
            for _ in range(50):
                nodes = await scan_session.run(scan_folder, kb, folder)
                choices = [n for n in nodes if n["kind"] == "folder" or n["pdf_candidate"]]
                selection = await choose_batch(choices) if args.batch else await choose(choices, "folder or PDF")
                if isinstance(selection, list):
                    report_path, report = await download_batch(bridge, scan_session.key, kb, selection, folders,
                        args.output.resolve(), concurrency=args.concurrency, session_wait=args.session_wait)
                    counts = report["counts"]
                    bridge.status(stage="batch_complete" if report["complete"] else "batch_incomplete", batch_counts=counts)
                    print(f"Batch: {counts['downloaded']} downloaded, {counts['skipped']} skipped, "
                          f"{counts['failed']} failed, {counts['not_started']} not started in {report['elapsed_seconds']}s.", flush=True)
                    print(f"Report: {report_path}", flush=True)
                    if not report["complete"]:
                        raise NativeError("Batch incomplete. Resolve the reported error, then reselect the same files to resume.")
                    return
                node = selection
                if node["kind"] == "folder":
                    if node["id"] in visited:
                        raise NativeError("Folder traversal cycle")
                    visited.add(node["id"])
                    folder = node["id"]
                    folders.append(node["name"])
                    continue
                target = await download_selection(bridge, scan_session.key, kb, node, folders, args.output.resolve())
                bridge.status(stage="pdf_saved")
                print(f"Saved and verified PDF: {target}", flush=True)
                return
            raise NativeError("Folder depth exceeds this connection test")
        except asyncio.TimeoutError:
            bridge.status(stage="waiting_timed_out")
            raise NativeError("No ready IMA session arrived. Check status and the dedicated IMA window; no live success is confirmed.") from None
        finally:
            if bridge.connection:
                try:
                    await bridge.connection.send(json.dumps({"type": "stop"}))
                except Exception:
                    pass
            if launcher_pid is not None:
                try:
                    await asyncio.to_thread(close_test_ima, launcher_pid)
                except NativeError:
                    print("The dedicated test window remains open; run 'ima_desktop.py close' when finished.", flush=True)


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument("command", choices=["prepare", "test", "close", "restore", "status"])
    result.add_argument("--exe", type=Path, default=Path(os.environ.get("LOCALAPPDATA", "")) / "ima.copilot/Application/ima.copilot.exe")
    result.add_argument("--wait", type=storage.positive, default=600)
    result.add_argument("--session-wait", type=storage.positive, default=600,
                        help="Seconds to wait for session recovery during a batch (default: 600)")
    result.add_argument("--list-only", action="store_true")
    result.add_argument("--batch", action="store_true", help="Select multiple PDFs or all PDFs in the current folder")
    result.add_argument("--backup", action="store_true",
                        help="Recursively back up PDFs from --knowledge-base/--folder to --output")
    result.add_argument("--knowledge-base", help="Exact IMA knowledge-base name for --backup")
    result.add_argument("--folder", help="Relative IMA folder under the knowledge base for --backup")
    result.add_argument("--concurrency", type=int, choices=range(1, 4), default=3, help="Batch workers, 1-3 (default: 3)")
    result.add_argument("--no-launch", action="store_true")
    result.add_argument("--output", type=Path, default=ROOT / "ima_export")
    return result


def main():
    args = parser().parse_args()
    # Silence library logging that could otherwise include untrusted frame contents.
    import logging
    logging.getLogger("ima-native-silent").addHandler(logging.NullHandler())
    logging.getLogger("ima-native-silent").propagate = False
    try:
        if PROFILE.resolve() != PROFILE.absolute() or STATE_DIR.resolve() != STATE_DIR.absolute():
            raise NativeError("A test directory was redirected; refusing to use it")
        if args.command == "prepare":
            ensure_stopped()
            info = install_connector()
            print(f"Prepared independent connector for IMA {info['version']} in the dedicated profile.")
        elif args.command == "restore":
            ensure_stopped()
            restore_connector()
            print("Restored the dedicated profile entry page. Normal IMA profile was not modified.")
        elif args.command == "status":
            print(STATUS_FILE.read_text(encoding="utf-8") if STATUS_FILE.exists() else '{"stage":"not_started"}')
        elif args.command == "close":
            close_test_ima()
            print("Closed exporter test instances only. The normal IMA profile was not targeted.")
        else:
            asyncio.run(connection_test(args))
        return 0
    except (NativeError, storage.ExportError, protocol.ProtocolError) as exc:
        print(f"Stopped: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Stopped. Close the dedicated IMA window when finished.", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"Test failed ({type(exc).__name__}); no live success is confirmed. See NATIVE_TEST.md.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
