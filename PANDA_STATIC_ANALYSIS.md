# Panda IMA: deeper static analysis

**Implementation update:** the subsequent independent connector successfully listed
two real knowledge bases and downloaded one PDF on IMA 5.12.8. See
[NATIVE_TEST.md](NATIVE_TEST.md) for live evidence and run instructions. The static
findings and then-unresolved dependencies below describe the earlier inspection.

Inspected on 2026-09-12. This describes code packaged in the supplied installer,
not a verified live IMA API. Panda was not launched, and IMA was not closed,
signed out, patched, or connected to during this inspection.

## Evidence and reproducibility

- Installer: `C:\Users\totoc\Downloads\Panda-IMA-0.1.0-beta.86-x64.exe`
- Installer SHA-256: `06d29a24a760b136c564cdef4f2100eeea98714c733c15d1c4fa4769d76e1ddc`
- Extracted member: `resources/app.asar`, 39,693,158 bytes.
- ASAR SHA-256: `295c3e6d4b88de5facc6d353073e111a5403c6b834c075ec00aae0642e272e46`
- Package: `@panda-ima/desktop`, `0.1.0-beta.86`.
- Declared Windows mode: `direct_profile_hook`; required extension version: `5.10.7`.

Windows `tar` successfully extracted the requested ASAR member from the executable
without running it. It also reported an unrelated empty/unreadable archive filename;
therefore its overall archive warning is retained, not treated as a clean full
extraction. The extracted ASAR matches the previously unpacked copy byte-for-byte
by SHA-256. Its JSON index and the inspected member offsets were readable.

The ASAR is stored locally under `.panda-analysis/resources/app.asar`, ignored by
source control. The independent Python inspector prints file names or selected
source lines without executing packaged JavaScript:

```powershell
.\.venv\Scripts\python.exe .\tools\inspect_asar.py .\.panda-analysis\resources\app.asar --file dist/main/connector/payload.js --start 232 --end 265
```

Source references below are archive member paths and one-based source lines,
reproducible with `--file`, `--start`, and `--end`. No live credentials, browser
databases, Panda deployment secrets, or license material were extracted.

## Why IMA must exit and reopen

Panda locates IMA's extension profile, prepares its own JavaScript connector,
and changes extension page assets while IMA is stopped. It then restarts IMA.
This is a desktop integration, not just automation of the public website.

Evidence:

- `dist/main/connector/direct-profile-discovery.js:6-15` identifies the target
  extension, connector asset, and `chrome_url_overrides.allknowledge` entry page.
- `dist/main/connector/direct-profile-manager.js:373-448` resolves the profile,
  waits for IMA to stop, revalidates the target, deploys the connector, and invokes
  the process lifecycle controller.
- `dist/main/connector/direct-profile-installer.js:669-674` tracks both the
  injected script and the modified HTML entry, retaining baseline information.
- `dist/main/connector/payload.js:54-56,75` uses
  `chrome.imaFrame.invokeWithCallback`, an IMA native interface.
- `dist/main/connector/payload.js:83-110` observes authenticated IMA fetch traffic
  and updates its in-memory session. `direct-profile-manager.js:594-608` separates
  native readiness, waiting for a page/session, and ready states.

**Confirmed:** exit/restart is part of connector deployment. **Inference:** opening
a knowledge-base page after restart generates traffic that establishes the session;
signing out/in may also refresh it. The inspected code does not establish that an
account logout is always required. Closing the app and signing out are different.

## Recovered discovery and download sequence

1. Wait for IMA native support and authenticated page traffic.
2. Read session identity/generation; bind the catalog and job to that session.
3. List knowledge bases across owned, shared, and subscribed categories.
4. Resolve catalog ID, API knowledge-base ID, and root-folder ID separately.
5. Scan root and child folders page by page, storing nodes and continuation state.
6. Classify attachments, folders, IMA notes, web pages, and links.
7. Check permission for each selected media item.
8. Ask IMA for a fresh original-media URL immediately before downloading.
9. Download the bytes with partial-file checkpoints and response validation.
10. Record the result; pause or fail when the account changes or access is denied.

### Concrete request map

These are observed private desktop-service paths on `https://ima.qq.com`, not the
API-key `/openapi/` endpoints. All listed operations use POST in the inspected code.
`ima_protocol.py` builds descriptions only; it does not send requests.

| Purpose | Observed path | Important fields / behavior |
|---|---|---|
| Initial KB list | `/cgi-bin/knowledge_tab_reader/get_home_page_data` | `knowledge_base_list_req.params` has categories 1001, 1002, 1004, 1005; initial limits 20, 20, 20, 50 |
| More KBs | `/cgi-bin/knowledge_tab_reader/get_knowledge_base_list` | Category `type`, its `cursor`, limit 10; each category has separate continuation |
| Folder contents | `/cgi-bin/knowledge_tab_reader/get_knowledge_list` | `knowledge_base_id`, `folder_id`, `cursor`, `limit`, `sort_type`; use explicit root-folder ID when available |
| Initial root snapshot | `/cgi-bin/knowledge_tab_reader/get_knowledge_base_home_page` | KB ID plus nested `knowledge_list_req`; root list and update metadata |
| Permission check | `/cgi-bin/file_manager/check_media_access_perm` | `media_id`; listing an item alone does not authorize its download |
| Fresh original media | `/cgi-bin/s/file_manager/get_media` | `media_id`, `knowledge_base_id`; optional `share_id`, `source_knowledge_base_id` |
| Note content | `/cgi-bin/notebook/logic/get_share_know_doc` | Notebook document locator; notes are a separate content path |

Evidence: `dist/main/connector/payload.js:232-276`. The file also contains older
compatibility builders; this table follows its main current payload, not a claim
that every branch or current IMA installation uses identical behavior.

### Pagination and metadata details that matter

- Group types 1001/1002 map to owned/shared; 1004/1005 map to subscribed.
- A KB's displayed catalog `id` may differ from `knowledge_base_id` and its root
  folder. Replacing all three with one ID can scan the wrong root or fail.
- The folder request uses child folder ID, else explicit root ID, else KB ID.
- The main payload defaults to 50 rows. Larger sizes depend on compatibility
  capabilities; the Python request descriptions conservatively use 50.
- `media_type` 0 indicates a folder; 11 a notebook; 6 a web item; 2 a link.
  Explicit folder metadata also identifies folders. Other items are attachments;
  attachment does not automatically mean PDF.
- Nested snake_case/camelCase fields occur. File name and MIME type identify PDF
  candidates; the actual response bytes still require validation.
- Preserve shared-item context and parent IDs. Keep download access `unverified`
  until a permission/media operation succeeds.
- Reject stalled/cyclic cursors. Count malformed/omitted nodes explicitly.
  The Python parser is stricter than the inspected mapper when pagination says
  there are more rows but supplies no usable cursor: it raises an error.

Evidence: `payload.js:211-244,251-265`,
`catalog/knowledge-base-catalog-service.js:174-203,235-251`,
`catalog/catalog-scanner.js:123-179`.

## The part that cannot be reproduced by URL copying

The main media path prefers an encrypted request. Panda asks IMA's native interface
to `encryptData`, sends the resulting envelope, and calls `decryptData` for the
response. Crypto-token refresh is also delegated to IMA. It does not implement
these operations as a standalone Python-compatible algorithm in the inspected
connector source.

Its ordinary requests also depend on IMA-specific session headers, including
`x-ima-cookie`, `x-ima-bkn`, and the runtime extension version. The names alone do
not supply a usable authenticated session.

Evidence: `payload.js:119,139-161,170-196`. The compatibility layer can switch
between plain and secure transport on protocol/shape errors; that does not establish
that plain requests work for the user's installation, and it does not override
permission or login errors.

The earlier ordinary-browser exporter remains useful if IMA exposes a normal web
download. **It does not recreate this native desktop connector.** A normal Edge
profile does not itself provide IMA's `chrome.imaFrame` implementation.

For a comparable Python-controlled exporter, the unresolved component is an
independently implemented, user-authorized integration with the authenticated IMA
runtime, or an available supported API/export interface. Python can own catalog
state, traversal, naming, validation, and downloads while IMA handles its native
session operations. No connection to Panda's authenticated bridge has been made.

## Download reliability logic

`dist/main/download/downloader.js` separates obtaining a fresh address from
transferring file bytes. It uses `.part` state, HTTP Range/If-Range, ETag or
Last-Modified validators, and size checks. If a range request receives a full
response or inconsistent range metadata, it restarts rather than appending
incompatible bytes. It rejects a supposedly refreshed URL that was already rejected.

The inspected limits include three URL reauthorization attempts for media HTTP 403,
three rate-limit retries, two network retries, and up to three simultaneous file
downloads. These are observations of Panda, not recommended settings for an
unverified new integration. A permission denial is distinct from an expired signed
media URL.

Evidence: `download/downloader.js:11-24,95-177,252-274,303-306,387-404`;
`archive/archive-runner.js:954-988` performs the separate permission check.

## Python work completed and remaining

Implemented and tested in `ima_protocol.py`:

- Read-request descriptions for KB discovery, continuation, folder pages,
  permission checks, and fresh media.
- KB/node normalization, independent IDs, folder parents, PDF candidacy,
  shared-item context, explicit partial-page counts, and cursor guards.
- No network calls, session-header harvesting, native patching, or crypto code.

Ten new tests use synthetic metadata to validate those mechanics. They do not prove
live discovery or downloading. The previous browser-download tests cover a local
fixture only. The user has not yet supplied an authenticated IMA observation.

Next integration decision requires confirming whether Panda's prompt means closing
IMA or account logout, and whether the user uses the IMA desktop knowledge-base
interface. No manual steps were needed for this static analysis. No logout or
profile changes should be performed merely to run the Python parser tests.

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p test_ima_protocol.py -v
```
