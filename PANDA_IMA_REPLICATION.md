# Panda IMA Replication Notes

## Goal

Build an independent, read-only exporter for PDFs in an IMA knowledge base using the user's authenticated IMA session. Preserve the knowledge-base folder structure and save original PDF files locally.

This document records observed behavior from `Panda-IMA-0.1.0-beta.86-x64.exe` and a safe implementation direction. It does not contain credentials, cookies, session tokens, or bridge secrets.

## Verified Panda Architecture

The supplied executable is an unsigned NSIS installer. It extracts an Electron application named `熊猫下载器.exe`.

Observed runtime layout:

```text
Panda-IMA installer
  -> NSIS extraction
  -> Electron application
  -> Chromium renderer/GPU/network processes
  -> IMA profile integration
  -> localhost WebSocket bridge
  -> knowledge-base catalog and media download workflow
```

Observed temporary extraction path:

```text
%LOCALAPPDATA%\Temp\nspEDBC.tmp\app\
```

The Electron archive is:

```text
resources\app.asar
```

The application package declares:

```json
{
  "name": "@panda-ima/desktop",
  "version": "0.1.0-beta.86",
  "description": "IMA knowledge-base offline archiver for controlled desktop releases",
  "pandaImaCompatibility": {
    "windowsConnectionMode": "direct_profile_hook",
    "requiredExtensionVersions": ["5.10.7"]
  }
}
```

## Direct Profile Hook

Panda does not rely only on the public OpenAPI client ID/API key. Its Windows connector locates the authenticated IMA profile and communicates with an installed connector extension.

Observed connector extension ID:

```text
nkohmbngmopdajidckglcoehlaeepeoi
```

Observed local bridge characteristics:

```text
Address: 127.0.0.1
Port: 48271
WebSocket protocol: panda-ima.v6
```

The bridge uses challenge-response authentication and deployment identities. Do not copy or bypass the bridge authentication, extract secrets, or reuse Panda's private extension as an unauthorized replacement.

Observed RPC method names:

```text
getSessionState
listKnowledgeBases
scanKnowledgePage
getKnowledgeBaseSnapshot
authorizeItem
getFreshMedia
getNotebookContent
```

These names establish the high-level workflow:

1. Confirm the authenticated IMA session.
2. List knowledge bases.
3. Scan a knowledge-base page or folder.
4. Build a snapshot of the knowledge base.
5. Authorize a selected item for access.
6. Obtain fresh media information/download data.
7. Fetch notebook content where the item is an IMA note.

## Existing API Exporter

`IMA_export.py` uses the public API-key path:

```text
/openapi/wiki/v1/search_knowledge_base
/openapi/wiki/v1/get_knowledge_list
/openapi/wiki/v1/get_media_info
/openapi/note/v1/get_doc_content
```

That exporter is useful when the API credentials and quota are available, but it is independent of Panda's authenticated desktop-profile path. It can encounter IMA API errors such as:

```text
200001: request frequency exceeded
220021: retrieval quota reached
220030: file retrieval failed
```

The exporter now has basic rate-limit protection and a local download manifest, but it cannot share Panda's browser session automatically.

## Safe Future Implementation

Prefer a separate browser-based exporter rather than cloning Panda's private hook.

### Option A: Playwright browser exporter

Use a persistent browser profile controlled by the user:

1. Launch Chromium with a dedicated persistent profile directory.
2. Open `https://ima.qq.com`.
3. Let the user complete login and any QR/2FA step manually.
4. Navigate to the knowledge-base interface.
5. Enumerate visible knowledge bases and folders through the UI.
6. Identify PDF rows/cards.
7. Trigger the normal UI download action.
8. Capture the download event and save the file under the matching local folder.
9. Maintain a manifest keyed by stable item ID or source URL.
10. Pause between actions and resume from the manifest.

Advantages:

- Uses the user's own authenticated browser session.
- Does not require putting API keys in the exporter.
- Uses normal user-visible UI actions.

Limitations:

- UI selectors may change.
- The browser page may show metadata while the original PDF is downloaded separately.
- The user must log in interactively.
- IMA server limits still apply.

### Option B: Desktop UI automation

Use Windows UI automation only if the desktop app exposes a reliable export/download action. Candidate tools include `pywinauto` or Playwright where the desktop app embeds Chromium.

This is less stable than a browser exporter because window structure and localized labels may change.

### Option C: Public API exporter

Continue improving `IMA_export.py` when API access is acceptable:

- Target one known knowledge-base ID to avoid discovery calls.
- Skip non-PDF entries from list metadata.
- Cache successful downloads in `.ima_export_manifest.json`.
- Use conservative request pacing.
- Retry only after server-provided cooldowns.
- Never print or commit credentials.

## Proposed File Layout

```text
IMA Extraction/
  IMA_export.py                 # public API exporter
  browser_export.py             # future Playwright exporter
  PANDA_IMA_REPLICATION.md      # this reference
  .env                          # local secrets; never commit
  ima_export/                   # downloaded PDFs and manifest
```

## Recommended Next Build Slice

Implement `browser_export.py` with these functions:

```python
launch_persistent_browser()
wait_for_manual_login(page)
list_knowledge_bases(page)
scan_folder(page, folder_path)
download_pdf(page, item, destination)
load_manifest(path)
save_manifest(path, manifest)
```

Start with one manually selected knowledge-base page and one PDF download. Validate the download event before adding recursive folder traversal.

## Security Boundaries

- Do not run or modify the supplied Panda executable while analyzing it.
- Do not collect passwords, QR codes, API keys, cookies, or browser profile databases.
- Do not bypass Panda licensing or bridge authentication.
- Do not expose `.env` contents in logs or commits.
- Only export knowledge bases and files the user is authorized to access.
- Keep browser automation read-only and use normal download controls.

## Evidence Collected

- Panda process: `Panda-IMA-0.1.0-beta.86-x64.exe`
- Child application: `熊猫下载器.exe`
- Electron archive: `resources\app.asar`
- Connector modules: `direct-profile-discovery`, `direct-profile-manager`, `production-connector`, `bridge`, `protocol`
- Archive modules: `web-snapshot-service`, `electron-web-fetcher`, `support-exporter`
- Download modules: `download/downloader`, `download/fetch-transport`
