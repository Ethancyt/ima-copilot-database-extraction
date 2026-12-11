# IMA browser PDF exporter

**Native desktop test now works:** see [NATIVE_TEST.md](NATIVE_TEST.md).
It has listed real knowledge bases and downloaded one PDF through IMA 5.12.8.
Run `.\.venv\Scripts\python.exe .\ima_desktop.py test` for the interactive native path.
For multiple PDFs, run `.\.venv\Scripts\python.exe .\ima_desktop.py test --batch --concurrency 3`
and select numbers/ranges or `all` within a folder. See the batch section in
[NATIVE_TEST.md](NATIVE_TEST.md).

Implemented first slice of `PANDA_IMA_REPLICATION.md`: select one PDF manually,
capture its normal browser download, validate the bytes, and record it for resume.
This workspace did not contain the `IMA_export.py` mentioned in the reference.

Deeper inspection of the supplied installer is documented in
[PANDA_STATIC_ANALYSIS.md](PANDA_STATIC_ANALYSIS.md). Its native IMA session/crypto
dependency is distinct from the ordinary browser flow below. `ima_protocol.py`
provides request descriptions and catalog parsers; `ima_desktop.py` and
`native_connector.js` now supply the independently implemented native test connection.

## Run on Windows (PowerShell)

The project virtual environment and Playwright dependency have been installed in
this workspace. Microsoft Edge is used by default; no Chromium download is needed.

```powershell
.\.venv\Scripts\python.exe .\browser_export.py
```

1. In the terminal, enter a stable identity for the PDF. Prefer an IMA item ID
   qualified by knowledge base. Otherwise use `KB/folder/exact title`; different
   files must have different identities, even when their titles match. Reuse the
   same identity on subsequent runs. It is hashed before storage.
2. Enter its folder path, for example `My Knowledge Base/Macro/2026`. This first
   version uses your supplied folder path; it does not discover IMA's hierarchy.
3. In the dedicated Edge window, log in manually (including QR/2FA if requested),
   then navigate to the chosen PDF. Complete login only in the browser.
4. Return to the terminal and press Enter. Wait for **Capture armed**.
5. In that same browser session, click IMA's normal Download action for **one PDF**.
   Tabs/popups in that browser session are also monitored. Do not initiate other
   downloads during capture: the first event is associated with your entered ID.

The script exits after one PDF. Repeat for another item. Files are saved to
`ima_export/<your folder>/<filename>--<identity hash>.pdf`; the suffix prevents
same-name items overwriting one another. Resume verifies the saved size and SHA-256
before skipping. Changed remote files are not detected; use a new revision identity
to retain a newer copy. Missing/corrupt local files are downloaded again, preserving
any existing file. The manifest uses atomic replacement and the output directory
is locked against concurrent exporter runs.

```powershell
.\.venv\Scripts\python.exe .\browser_export.py --folder "My KB/Macro" --item-id "my-kb:item-123"
.\.venv\Scripts\python.exe .\browser_export.py --check
```

`--check` is local-only. It checks all recorded files; 0/0 means no downloads have
been recorded. PDF header/EOF checks detect obvious HTML error pages and truncated
downloads; they do not prove full PDF validity or IMA catalog completeness.

## Setup on another machine

With Python 3.10+ available:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Alternatively, with `uv`:

```powershell
uv --cache-dir .uv-cache venv --python "C:\Users\totoc\anaconda3\python.exe" .venv
uv --cache-dir .uv-cache pip install --python .venv\Scripts\python.exe -r requirements.txt
```

Use `--channel chrome` if Edge is unavailable. To use bundled Chromium, install it
first with `.\.venv\Scripts\python.exe -m playwright install chromium`, then use
`--channel chromium`. Close any prior exporter window before launching another run.

## Local state and troubleshooting

- `.ima-browser-profile/` is a new, dedicated browser profile. The browser keeps
  login state there; treat the directory as private. Do not upload it. The exporter
  never copies or reads another application's profile or prints cookies/tokens.
- Download URLs, page contents, QR codes, and authentication data are not logged.
  Folder/file names and hashes are stored locally in the manifest. Custom output
  locations should also be kept out of source control.
- If IMA only offers a preview or a desktop-app action, or the download times out,
  the browser download path has not been verified. Tell us what normal action the
  UI offers; do not send credentials. There is no private API/bridge fallback.
- Server denials, quotas, or login challenges must be handled through normal IMA
  controls for the single-file browser exporter; it has no automatic retries or
  background crawling.
- The native batch exporter allows up to ten minutes per large PDF and retries
  transient truncation, timeout, and expired-URL transfer failures with a fresh
  media URL. Re-selecting the same batch resumes from the checksum-verified
  manifest; successful files are skipped.
- A crash may leave `.ima-export.lock` in the output directory. Check that no
  exporter is running before deleting that lock. A crash between saving the PDF
  and updating the manifest can leave an unrecorded PDF; existing PDFs are never
  overwritten. Hidden `.download-*.part` files are not completed exports.
- Download persistence uses same-directory hard links (supported on NTFS). Choose
  a local NTFS output directory if the filesystem rejects this operation.
- Error details are intentionally limited because browser errors may contain
  signed URLs. Check browser installation, profile availability, filesystem access,
  and the visible IMA UI when troubleshooting.

## Validation and next slice

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

Tests use temporary local files and a loopback HTTP fixture with synthetic PDFs;
they do not contact IMA. They cover capture in a browser, PDF persistence,
integrity/resume, duplicate filenames, bad payloads, and traversal protection.
Local browser tests use installed Edge, or `IMA_TEST_CHANNEL=chrome`.

**A real authenticated IMA download still needs manual validation.** Once that
works, the next slice is to inspect the authenticated UI and implement visible
knowledge-base listing, folder scanning, and paced recursive export. Those functions
are deliberately not represented by guessed selectors or placeholder results.

Implementation references: [Playwright downloads](https://playwright.dev/python/docs/downloads)
and [persistent browser contexts](https://playwright.dev/python/docs/api/class-browsertype#browser-type-launch-persistent-context).
