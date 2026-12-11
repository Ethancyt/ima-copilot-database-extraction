# Native IMA Python test

## Batch downloads

Select several PDFs and process them in one run:

```powershell
.\.venv\Scripts\python.exe .\ima_desktop.py test --batch --concurrency 3
```

Choose a knowledge base by number. At each folder listing:

- Enter a folder's number to open it.
- Enter PDF numbers such as `1,3,5-10` to download those files.
- Enter `all` to download every PDF directly in the current folder.
- Enter `q` to stop.

`all` excludes subfolders. Mixed folder/PDF selections are rejected; navigate into
the desired folder first. A selection starts the batch immediately. Duplicate
numbers are collapsed, and completed files are verified and skipped on later runs.
To resume, run the same command and select the same files or `all` again.

For an unattended recursive backup after the normal IMA login/session is ready,
provide the exact knowledge-base name, an optional relative folder, and a local
output directory:

```powershell
.\.venv\Scripts\python.exe .\ima_desktop.py test --backup `
  --knowledge-base "外资投行研报" --folder "2026-1月/1月4日" `
  --output "D:\IMA-Backup" --concurrency 3
```

Omit `--folder` to back up every PDF in the knowledge base. The original IMA
folder hierarchy is retained below `--output`; re-running the command skips
checksum-verified files and retries only incomplete items. The program still
requires a normal IMA login/session and does not bypass access controls.

Three workers overlap file transfers while one serialized native-request lane
handles permissions and fresh media URLs. The existing 0.75-second native request
pacing remains. This prevents concurrent IMA crypto-token operations. It can reduce
time spent waiting for file transfers, but small files may remain limited by IMA
request latency; a threefold speedup is not guaranteed. Use `--concurrency 1` for
sequential operation or `2` for two workers. The supported maximum is three.

Resume verification and batch checkpoint writes run in disk threads so native
replies and heartbeats can continue during long stretches of skipped files.
Checkpoint writes are serialized from snapshots, at most once every two seconds
plus initial/final saves; cancellation waits for an active disk operation to end.
This fixes a reproduced event-loop blockage that could trigger `Native request
timed out` while checking existing PDFs. Genuine bridge timeouts still stop the
batch. The fix needs no connector reinstall: rerun the same Python command with
the same output directory to resume.

Large PDFs have a ten-minute transfer window. A truncated, timed-out, or expired
media transfer, or a temporary HTTP server error (including 522/525), is retried
up to two times; every retry rechecks permission and requests a new signed media
URL. These transfer retries never apply to audit/permission failures, invalid PDFs,
or rate limits. If a batch remains incomplete, rerun the same
selection: verified files are skipped and only failed files need work.

During a batch, lost login state, page disconnection, a session change, or a
temporarily unavailable native interface pauses new work. Active workers drain,
then the exporter waits up to ten minutes for a ready IMA session. Keep the
dedicated IMA window open; if login is requested, log in there and reopen Knowledge
Base. If the dedicated window was closed entirely, the exporter relaunches it
with the same prepared profile during that wait, at most once per minute; the
`--no-launch` flag disables this. A relaunched window reuses the profile's stored
login, but an expired IMA login still requires you to sign in. Windows reopened
this way are covered by the profile-filtered `close` command. Once ready, the
exporter lists accessible knowledge bases again and verifies
the selected base by its stable ID before retrying interrupted files with fresh
permissions and URLs. It does not renew credentials itself. Earlier completed
files remain saved. Use `--session-wait 1800` to allow a 30-minute recovery window.
Three consecutive recovery attempts without progress stop the run; recovery
timeouts, rate limits, lost knowledge-base access, and other terminal errors still
leave an incomplete report. No connector reinstall is needed for this change.

The same session recovery also covers initial knowledge-base listing, resolving
`--folder`, interactive folder navigation, and the recursive scan before downloads.
If a session changes partway through a folder's pagination, access is revalidated
and that folder is retried from its first page with a fresh cursor. Completed
folders remain in memory and subsequent folders/downloads use the recovered session.
Each interrupted listing allows at most three recoveries; rate limits, denied
access, and other terminal errors are not retried. Scan progress is not persisted
across process exits, so a run that has already stopped must scan again when
restarted; previously downloaded PDFs still resume from the existing manifest.

`BUSINESS_41` specifically means **LoginExpired** in the installed IMA 5.12.8
application (`assets/ai-chat-ui-B_YaXF23.js` defines `LoginExpired=41` and
`TokenExpired=600001`). Python recognizes both codes, including responses from
the already-installed connector. Login expiry now pauses for normal IMA login
instead of terminating immediately. Heartbeats advertising the same rejected
session cannot make it ready again; a new observed session or page connection
must pass a fresh catalog/access check. Rerun the command, sign in in the dedicated
IMA window if needed, and reopen Knowledge Base. Reconnecting the local socket
alone cannot guarantee renewal of the IMA login. No connector reinstall is needed.

Implementation uses asyncio workers and a shared native-request lock; the existing
blocking streaming downloader runs in bounded worker threads via `asyncio.to_thread`.
It does not load entire PDFs into memory. See Python's
[asyncio lock](https://docs.python.org/3/library/asyncio-sync.html#asyncio.Lock) and
[thread offloading](https://docs.python.org/3/library/asyncio-task.html#asyncio.to_thread) documentation.

Each run writes a report under `.ima-native/batches/` containing per-file status,
saved path, counts, and elapsed time. An adjacent `.errors.jsonl` diagnostic log
is created for unexpected storage/checkpoint errors; expected native errors are
recorded directly in the JSON report's item errors and `stop_reason`.
Completed files remain in the checksum-verified
manifest. Invalid/denied individual files are reported while other files continue.
Rate limits and non-session bridge failures stop the batch. Session loss pauses
new work for the bounded recovery described above; already-running transfers may
finish if their session remains valid. Reports retain session recovery incidents
and a specific final stop reason when recovery fails.
Ctrl+C drains active workers and leaves an interrupted report; a forcibly killed
process may leave the last checkpoint marked running. Resume trusts the verified
PDF manifest, not an unfinished batch report.

Batch concurrency, simultaneous manifest writes, resume, partial failures,
cancellation, and rate-limit stopping were tested with local fixtures. Live batch
throughput has not been measured, and no new real files were downloaded for those tests.

The native connection has been tested successfully against installed IMA 5.12.8.
It uses a separate profile inside this project, an independently written connector,
and a Python listener on `127.0.0.1:49377`. It does not connect to Panda's bridge.

## Run it

From this project folder in PowerShell:

```powershell
.\.venv\Scripts\python.exe .\ima_desktop.py test
```

Setup has already been completed on this machine. The command launches the
dedicated IMA profile, lists knowledge bases, and asks you to select a knowledge
base, then folders, then one PDF. Enter the displayed number at each prompt.
The test downloads that one file and exits, closing the test instance it launched.
Your normal IMA application is not targeted by that cleanup.

If login is requested, complete it yourself in IMA, then open Knowledge Base. In
the verified run, IMA supplied the session automatically; no additional logout/login
was needed. Logging out of your normal IMA account is not a prerequisite.

For discovery only:

```powershell
.\.venv\Scripts\python.exe .\ima_desktop.py test --list-only
```

## Verified live result

- Listed two real knowledge bases: **Ethan的知识库** (owned) and **外资投行研报** (shared).
- Navigated `外资投行研报 / 2026-9月 / 9月12日`.
- Listed 109 PDF candidates in that day folder, including pagination.
- Checked access and used IMA's native encryption/decryption to obtain an original
  media URL for one selected file.
- Downloaded **摩根士丹利-我们对 DeepSeek V4.1 Flash-260910.pdf**.
- Saved bytes: **296,767**. SHA-256:
  `4bb16381ed25521e92284110d380679119a6bca7f64dcce6e26517250c8448af`.
- Local manifest verification passed: **1/1**.

The saved filename includes an identity hash for collision protection. Downloads
are under `ima_export/` with the selected knowledge-base/folder path preserved.
This verifies one real download, not a full knowledge-base export or the accuracy
of the report's contents. Repeating the same selection skips an intact saved file.

```powershell
.\.venv\Scripts\python.exe .\browser_export.py --check
```

## Recovery and cleanup

If a prior test was interrupted or left a test instance open:

```powershell
.\.venv\Scripts\python.exe .\ima_desktop.py close
.\.venv\Scripts\python.exe .\ima_desktop.py test
```

`close` only targets IMA processes whose command line identifies this project's
dedicated profile. It force-closes those test processes, so use that profile only
for export testing, not document editing. It does not target the normal IMA profile.

To remove this connector from the dedicated profile:

```powershell
.\.venv\Scripts\python.exe .\ima_desktop.py close
.\.venv\Scripts\python.exe .\ima_desktop.py restore
```

Restore checks the original and installed file hashes and refuses to overwrite
unexpected changes. To prepare the initialized test profile again after restore:

```powershell
.\.venv\Scripts\python.exe .\ima_desktop.py prepare
```

The existing normal IMA profile already had Panda installed during inspection.
That profile and its connector were not modified. Changes are confined to
`.ima-desktop-profile/Default/Extensions/.../index.html` and the new
`assets/ima-python-test.js` within the workspace test profile. The original HTML
backup and our generated local pairing token are in `.ima-native/`.

The dedicated profile may contain login state. Keep `.ima-desktop-profile/` and
`.ima-native/` local; both are ignored by source control. The connector holds IMA
session headers in the page's memory and does not send them to Python. Native
encryption stays inside IMA. Signed media URLs are used transiently for download,
not recorded in the manifest or terminal output.

## Diagnostics and limits

If a run reports that the prepared connector is stale after an IMA update, close
the dedicated exporter window and rerun the same command:

```powershell
.\.venv\Scripts\python.exe .\ima_desktop.py close
.\.venv\Scripts\python.exe .\ima_desktop.py test --backup --knowledge-base "外资投行研报" --output "D:\Research Reports" --concurrency 3
```

The normal `test` launch now refreshes a stale connector automatically. It selects
the extension registered in the dedicated profile; newer directories may contain
staged updates. If no registered version is available, it selects the newest
installed version numerically. IMA can also restore clean extension files during
startup. While waiting for the initial connection, the exporter checks for this,
reattaches its connector with the listener's existing pairing token, and reopens
Knowledge Base. Startup reattachment is limited to two attempts and leaves a
connected page alone. Sign in normally if IMA requests login.

If Knowledge Base is already visible but Python still says it is waiting, press
**Ctrl+R once in the dedicated IMA window**. IMA can keep the page loaded before
the startup repair; reopening its existing window does not always reload that
page. Reloading picks up the repaired connector. On IMA 5.20.2 this was verified
live: the bridge connected, native/session readiness became true, two knowledge
bases were listed, and the requested backup entered its recursive scan. This
confirms startup recovery and scanning, not completion of that backup.

Restoration still verifies known file hashes and refuses unknown edits. Only this
project's dedicated profile is modified. `--no-launch` leaves preparation and
launching to the caller and does not perform automatic startup repair. Existing
verified PDF downloads remain resumable from the same output directory.

```powershell
.\.venv\Scripts\python.exe .\ima_desktop.py status
```

The status file is the last recorded state; it is not a live health endpoint.
`native=true` and `session=true` indicate the native interface and session were
observed. `catalog_saved` and `pdf_saved` distinguish successful operations.
Errors stop the test without automatic retries or fallbacks around access denial.

The default remains an interactive one-PDF test; `--batch` processes selected PDFs
concurrently. Automatic recursive export, incremental remote revision checks, and
partial-file download resume are not implemented. Completed PDFs resume through
the existing manifest.

Automated checks:

The original native test passed 34 Python tests, the JavaScript connector fixture,
and a live catalog run with automatic start/cleanup. Batch-mode validation adds
selection, concurrency, cancellation, resume, and serialized-request tests.

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
node .\tests\native_connector.test.cjs
```

The tests use synthetic metadata, local browser fixtures, and an emulated native
interface. They cover pairing/origin checks, read-only operation restrictions,
session changes, exact restore, safe output paths, and download integrity. The
real IMA result above is separate live evidence.

The initial Chromium debugging approach did not expose an endpoint in this IMA
installation. The successful connector uses the native extension page instead.
For context, ordinary Chrome recommends isolated profiles for debugging:
[Chrome debugging changes](https://developer.chrome.com/blog/remote-debugging-port).
