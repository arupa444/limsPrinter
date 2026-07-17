# LAN Hub → Cloud LIMS Delivery — Design

**Date:** 2026-07-17
**Status:** Approved by user

## Problem

60 client PCs have **no internet** (LAN only). The virtual printer currently POSTs
each printed PDF to an HTTPS URL, which the clients cannot reach. The central
desktop (`192.168.1.172`, hosting the existing `limsDocs` SMB share) **does** have
internet. Printed documents must:

1. reach the central desktop instantly and be archived in `limsDocs`,
2. be forwarded to the cloud LIMS (React frontend + Supabase backend) and appear
   in its UI within milliseconds,
3. carry two mandatory per-job fields — **Test** (shared dropdown) and
   **Registration number** — with documents missing either held centrally as
   *pending* until completed.

## Decision (Approach A)

Keep HTTP as the client transport — HTTP over LAN needs no internet. Clients are
unchanged in architecture; their printer URLs simply point at a **Central Hub**
service on `192.168.1.172`. The hub archives to `limsDocs` locally and forwards to
Supabase. Writing to the SMB share directly from clients was rejected: `upload.py`
runs as SYSTEM, which cannot authenticate to a share in a workgroup, and metadata
would need fragile sidecar files.

```
[60 clients, LAN only]          [Central desktop 192.168.1.172]          [Cloud]
print → Test▾ + Reg# dialog     CENTRAL HUB (FastAPI, evolved from      Supabase Storage
→ PS→PDF → AES-256 encrypt      simulator/):                            + documents table
→ upload.py POST over LAN  ───▶ • archive limsDocs\<device>\<YYYY-MM>\  + Realtime
                                • SQLite log + outbox queue        ───▶ Edge Function
                                • pending docs (missing fields)         `ingest-document`
                                • shared Test list API                       │
                                • device registry + passwords          React LIMS UI
                                • admin web UI                         (live Documents page)
```

## Job flow

1. User prints. A dialog asks **Test** (dropdown from the hub's shared list, with
   an "Other…" free-text entry) then **Registration number**.
2. `upload.py` converts PS→PDF, always AES-256-encrypts (qpdf), POSTs to
   `http://192.168.1.172:8000/ingest/<token>` with form fields:
   `device_name`, `test`, `registration_number`, user, printer, docname, file.
3. Hub streams the PDF to
   `limsDocs\<device_name>\<YYYY-MM>\<reg>_<sanitized-docname>_<jobid>.pdf`
   (registration number baked into the filename = the doc↔reg link).
4. Complete docs (both fields present) are queued and forwarded to the Supabase
   Edge Function immediately; Supabase Realtime makes them appear in the React
   UI in milliseconds.
5. Incomplete docs go to `limsDocs\<device_name>\_pending\` and show on the hub's
   **Pending** admin page; an operator fills in the missing fields → the file is
   renamed into place and forwarded. Printing is never blocked or lost.
6. A new Test typed under "Other…" is added to the hub's shared list; every
   device's next print shows it in the dropdown.

## Client-side changes (per device)

### Installer (`setup.ps1` install/add) — three new prompts
1. **Device name** (e.g. `LAB-PC-07`) — uniqueness enforced by the hub
   (`POST /devices/claim` → reject duplicates). Install **aborts** if the hub is
   unreachable. Stored in `config.json`; used as the `limsDocs` subfolder.
2. **PDF password** — **mandatory**; enables AES-256 for the device and registers
   the password with the hub's device registry.
3. Everything else (Ghostscript, qpdf, mfilemon, venv) installs as today.

### Password lifecycle
- **Change:** `set-password.bat` (existing) — now also updates the hub registry.
- **Forgot:** central hub **Devices** page, gated by a super-admin password
  (value supplied by the user; stored only in the hub's local config on the
  central desktop — never committed to this public repo).

### Print dialog (`prompt-id.ps1`)
Two fields, in order: **Test** (dropdown fetched from the hub at dialog-open,
~1 s timeout falling back to a locally cached copy; last item "Other…" reveals a
text box) then **Registration number**. Skipping/timeout never blocks the print —
the job uploads and lands in *pending*.

### New `test.bat`
Manages the shared dropdown (list/add/remove) via the hub API, from any LAN machine.

### `set-id.bat` / `print-register.bat`
Extended to carry both Test and Reg# per pre-set entry; the batch
write-then-consume serialization is unchanged.

### `upload.py`
Adds the new form fields, reads the Test answer via the same per-job answer-file
mechanism as Reg#, refreshes the local test-list cache. **Unchanged:** port-monitor
argv contract, stdlib-only rule, never-raise-to-spooler rule, `failed\`
preservation.

## Central Hub (evolves `simulator/`)

**API:** `POST /ingest/<token>` (existing contract + new fields);
`GET/POST/DELETE /tests`; `POST /devices/claim`;
`POST /devices/<name>/password`.

**Admin UI:** Documents (all jobs: device/test/reg#/status `sent|queued|pending`),
Pending (complete missing fields → forward), Devices (super-admin-gated password
viewer), Tests (same as `test.bat`).

**Forwarder:** background worker drains an SQLite outbox → Edge Function with a
shared-secret header; exponential backoff, retries forever; the `limsDocs` copy is
never deleted (on-prem archive). Hub runs as a Windows service / scheduled task.

**Concurrency (60 simultaneous prints):** async FastAPI already sized for ~100
concurrent uploads (streamed 1 MiB chunks, SQLite WAL, threadpool 128). Filename
collisions impossible (per-device folder + jobid suffix). Client-side per-job
answer files prevent Reg#/Test cross-talk between simultaneous jobs.

## Supabase (built as part of this work)

- Table `documents(id, registration_number, test, device_name, printed_by,
  docname, storage_path, printed_at, received_at)` — Realtime enabled.
- Private Storage bucket `lims-docs`.
- Edge Function `ingest-document`: verifies shared secret, stores PDF, inserts
  row (service-role key never leaves Supabase).
- RLS: LIMS users read; only the Edge Function writes.

## React LIMS page

`Documents` component: subscribes to `documents` inserts (ms latency), filters by
device / test / reg#, opens PDFs via signed URLs. PDFs remain AES-256-encrypted;
the reader enters the originating device's password (recoverable from the hub's
Devices page).

## Security notes

- Device passwords + super-admin password are stored plainly on the hub and travel
  over plain LAN HTTP — accepted for a trusted lab LAN; hub is structured so HTTPS
  can be enabled later without redesign.
- PDFs are encrypted before leaving the client → encrypted at rest in `limsDocs`,
  in Supabase Storage, and in transit.
- Existing invariants preserved: `$Base` ACL hardening, `-P` interpreter flag,
  spool/interpreter ACL grants, BOM-less config writes.

## Error handling

| Failure | Behavior |
|---|---|
| Hub unreachable from client | Existing retries → PDF preserved in client `failed\` (unchanged) |
| Internet down on central desktop | Docs safe in `limsDocs`; outbox retries until Supabase confirms |
| Duplicate device name at install | Install fails with a clear message |
| User skips Test/Reg# | Job uploads as *pending*; completed later on the admin page |
| Test-list fetch fails at dialog | Local cached list used |

## Testing

- Cross-platform contract tests (dev machine): drive `upload.py` multipart against
  the hub; verify file layout, pending flow, test-list growth, 60-way concurrent
  POST burst.
- Supabase pieces validated against a scratch project before production.
- Windows-only pieces (`setup.ps1` prompts, dialog): manual checklist on one
  client before rolling out to 60.

## Out of scope

- Watching `limsDocs` for manually dropped files (print jobs only — user decision).
- HTTPS on the LAN hub (structured for later enablement).
- Hashing/vaulting the device-password registry.
