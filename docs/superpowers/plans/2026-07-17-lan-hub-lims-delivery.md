# LAN Hub → Cloud LIMS Delivery Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 60 offline clients print → PDFs + Test + Registration number reach a Central Hub on 192.168.1.172 over LAN → archived in `limsDocs\<device>\<YYYY-MM>\` → forwarded to Supabase → live in the React LIMS UI.

**Architecture:** Clients keep POSTing multipart over HTTP (LAN, no internet needed); a new `hub/` FastAPI service (built on `simulator/`'s async patterns, which stays as the pure-dev tool) archives, holds pending docs, manages the shared Test list and device registry, and drains an outbox to a Supabase Edge Function. Client-side scripts gain a Test dropdown, device names, and install-time passwords.

**Tech Stack:** Python 3.12 (stdlib-only for `upload.py`; FastAPI/uvicorn for `hub/`), PowerShell 5.1 + WinForms, SQLite WAL, Supabase (Postgres + Storage + Edge Function/Deno + Realtime), React.

## Global Constraints

- `upload.py` and `test_server.py` remain **standard-library only**; never raise out to the spooler; preserve failed jobs in `failed\`.
- The port-monitor → `upload.py` argv contract (`"%f" "%j" "%r" "%u" "%t"`, docname = tail-join of argv[5:]) is **unchanged**.
- `config.json` written BOM-less UTF-8; read with `utf-8-sig`.
- Python/venv provisioning via **uv only** (`uv venv`, `uv pip install` inside an activated venv).
- `$Base` ACL invariants unchanged: only `ids\` and `spool\` are user-writable; user-session scripts read only user-readable paths (so hub URL + test cache live under `ids\`).
- The super-admin password value is **never committed** to this public repo (hub generates/asks locally).
- Filenames embed the registration number: `<reg>_<docname>_<jobid>.pdf`.
- Missing Test **or** Reg# ⇒ document status `pending`, stored under `_pending\`, never blocks or loses a print.

## File Structure

```
hub/                      NEW  central hub service (FastAPI, runs on 192.168.1.172)
  app.py                       routes: ingest, tests, devices, documents/pending, admin UI
  db.py                        SQLite schema + async helpers (WAL, threadpool)
  hubconfig.py                 hub-config.json load/create (token + paths + supabase)
  forwarder.py                 background outbox → Supabase Edge Function, backoff
  requirements.txt / requirements-dev.txt
  run.bat / install-service.bat / README.md
tests/                    NEW  pytest suite for hub + client contract
  conftest.py, test_ingest.py, test_tests_api.py, test_devices.py,
  test_forwarder.py, test_pending.py, test_upload_client.py
upload.py                 MOD  device_name/test/printed_by/printer/job_id fields,
                               two-field prompt result, tests-cache refresh
prompt-id.ps1             MOD  Test dropdown (+Other…) + Reg# textbox
set-id.ps1                MOD  add Test dropdown; JSON {id,test,once}
print-register.ps1        MOD  add per-batch Test dropdown
setup.ps1                 MOD  device-name claim, mandatory password, ids\hub.json,
                               set-password syncs hub, test.bat shortcut
test.bat / test-manager.ps1 NEW manage the shared Test list from any LAN machine
config.template.json      MOD  device_name, hub_base_url keys
supabase/                 NEW  migrations/001_documents.sql,
                               functions/ingest-document/index.ts, README.md
lims-ui/                  NEW  Documents.tsx + README.md (React integration)
CLAUDE.md / README.md / SETUP.md  MOD  document the new architecture
```

## Interfaces (single source of truth)

- **Ingest POST** `POST /ingest/{token}` multipart fields: `docname`, `registration_number`, `test`, `device_name`, `printed_by`, `printer`, `job_id`, file part `file`. Response `{"ok": true, "id": <int>, "status": "queued"|"pending"}`.
- **Tests** `GET /tests` → `{"tests": ["CBC", ...]}` (public, LAN). `POST /tests {"name": str}` (public — dialogs add via ingest too). `DELETE /tests/{name}` admin-gated.
- **Devices** `POST /devices/claim {"device_name","password"}` → 200 (new, or same password) | 409 (name taken, different password). `POST /devices/password {"device_name","old_password","new_password"}` → 200 | 403.
- **Admin** (header `X-Admin-Password` must equal hub's super-admin password): `GET /api/documents?status=`, `GET /api/devices`, `POST /api/documents/{id}/complete {"registration_number","test"}`, `DELETE /tests/{name}`, `GET /api/documents/{id}/file`.
- **Hub → Supabase**: POST multipart to `supabase.function_url` with header `x-ingest-secret`; fields `registration_number,test,device_name,printed_by,docname,printed_at`; file `file`. 2xx = sent.
- **Client-side files**: `ids\hub.json` = `{"hub_base_url": "http://192.168.1.172:8000"}` (written by setup.ps1, world-readable); `ids\tests-cache.json` = `{"tests":[...]}` (written by upload.py); prompt answer file JSON = `{"id": str, "test": str}`; pending id file JSON = `{"id": str, "test": str, "once": bool}`.
- **upload.py**: `read_pending_fields(user_name) -> (reg_id|None, test|None)` (replaces `read_pending_id`); `get_job_fields(config, user_name, job_id, doc_name) -> (reg_id|None, test|None)` (replaces `get_registration_id`); `refresh_tests_cache(config)` best-effort GET `{hub_base_url}/tests` → `ids\tests-cache.json`.
- **hub/db.py**: `init_db(path)`, `run_db(fn)` (same pattern as simulator), tables:

```sql
CREATE TABLE IF NOT EXISTS documents (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  device_name TEXT NOT NULL, printed_by TEXT, printer TEXT, docname TEXT,
  registration_number TEXT, test TEXT,
  stored_path TEXT NOT NULL, size INTEGER,
  status TEXT NOT NULL DEFAULT 'pending',   -- pending | queued | sent
  attempts INTEGER NOT NULL DEFAULT 0, next_attempt TEXT, last_error TEXT,
  printed_at TEXT, received_at TEXT NOT NULL, sent_at TEXT);
CREATE TABLE IF NOT EXISTS devices (
  device_name TEXT PRIMARY KEY, password TEXT NOT NULL,
  registered_at TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS tests (
  name TEXT PRIMARY KEY COLLATE NOCASE, created_at TEXT);
```

- **hub-config.json** (auto-created next to `hub/` data on first run, never committed):

```json
{ "host": "0.0.0.0", "port": 8000, "ingest_token": "<generated>",
  "limsdocs_path": "C:\\limsDocs", "super_admin_password": "<asked-on-first-run>",
  "supabase": { "function_url": "", "ingest_secret": "" },
  "forward_enabled": true, "data_dir": "" }
```

Storage layout: complete → `<limsdocs>/<device>/<YYYY-MM>/<reg>_<docname>_<jobid>.pdf`; incomplete → `<limsdocs>/<device>/_pending/<jobid>_<docname>.pdf` (renamed into place on completion). All names sanitized with the simulator's alnum/`._- ` rule.

---

### Task 1: Hub package — config + db + pytest scaffold

**Files:** Create `hub/__init__.py` (empty), `hub/hubconfig.py`, `hub/db.py`, `hub/requirements.txt` (`fastapi`, `uvicorn`, `python-multipart`), `hub/requirements-dev.txt` (`pytest`, `httpx`), `tests/conftest.py`, `tests/test_db.py`.

- [ ] Step 1: `uv venv .venv` (if absent) then activate and `uv pip install -r hub/requirements.txt -r hub/requirements-dev.txt`.
- [ ] Step 2: failing test `tests/test_db.py`:

```python
def test_init_db_creates_tables(tmp_path):
    from hub import db
    conn = db.connect(str(tmp_path / "hub.db"))
    db.init_db(str(tmp_path / "hub.db"))
    names = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"documents", "devices", "tests"} <= names

def test_config_autocreates(tmp_path, monkeypatch):
    from hub import hubconfig
    cfg = hubconfig.load(str(tmp_path / "hub-config.json"),
                         defaults={"super_admin_password": "x"})
    assert cfg["ingest_token"] and cfg["port"] == 8000
```

- [ ] Step 3: implement. `hub/db.py` mirrors simulator's `db()/_run/run_db` (WAL, busy_timeout 30 s, threadpool) but takes the db path from `hubconfig`; `init_db` runs the schema above. `hub/hubconfig.py.load(path, defaults=None)`: read JSON if present; else create with `secrets.token_urlsafe(18)` ingest token and provided/`""` super-admin password, write BOM-less, return dict. `data_dir` default = directory of the config file.
- [ ] Step 4: `pytest tests/test_db.py -q` → pass. Commit `feat(hub): config + sqlite schema`.

### Task 2: Ingest endpoint + archive layout + concurrency

**Files:** Create `hub/app.py` (FastAPI app factory `create_app(cfg)`), `tests/test_ingest.py`. Consumes Task 1. Produces route used by every later task.

- [ ] Step 1: failing tests — complete doc lands in `<lims>/DEV1/<YYYY-MM>/REG9_report_42.pdf` with db row `status='queued'`; missing test ⇒ `_pending/42_report.pdf`, `status='pending'`; wrong token ⇒ 404; 60 concurrent posts (threads) ⇒ 60 rows, 60 distinct files:

```python
def _post(client, tok, **over):
    data = {"docname": "report", "registration_number": "REG9", "test": "CBC",
            "device_name": "DEV1", "printed_by": "alice", "printer": "P",
            "job_id": "42"} | over
    return client.post(f"/ingest/{tok}", data={k: v for k, v in data.items() if v},
                       files={"file": ("r.pdf", b"%PDF-1.4 x", "application/pdf")})

def test_complete_job_archived_and_queued(client, cfg): ...
def test_missing_test_goes_pending(client, cfg): ...
def test_bad_token_404(client): ...
def test_60_concurrent_jobs_all_stored(client, cfg): ...  # ThreadPoolExecutor(60)
```

- [ ] Step 2: implement `POST /ingest/{token}`: verify token (`secrets.compare_digest` vs `cfg["ingest_token"]`); collect string fields/file exactly like simulator's `multi_items()` loop; `sanitize()` = simulator's rule; route complete vs pending; stream to disk in 1 MiB chunks off-loop; insert row; **if `test` non-empty, upsert into `tests`** (`INSERT OR IGNORE`) so "Other…" values join the shared list; return `{"ok", "id", "status"}`. Reuse `lifespan` threadpool bump (128). Append `_1`, `_2`… on filename collision.
- [ ] Step 3: `pytest tests/test_ingest.py -q` → pass. Commit `feat(hub): ingest endpoint with limsDocs archive + pending routing`.

### Task 3: Shared Test list API

**Files:** Modify `hub/app.py`; create `tests/test_tests_api.py`.

- [ ] Step 1: failing tests: GET returns sorted `{"tests": [...]}`; POST adds (case-insensitive dedupe); DELETE requires `X-Admin-Password`; ingest with new test name auto-adds it.
- [ ] Step 2: implement `GET /tests`, `POST /tests` (body `{"name"}`; strip; ≤100 chars; reject empty), `DELETE /tests/{name}` gated by `require_admin(cfg, header)` (`compare_digest` vs `super_admin_password`, 401 otherwise).
- [ ] Step 3: pytest → pass. Commit `feat(hub): shared Test dropdown API`.

### Task 4: Device registry

**Files:** Modify `hub/app.py`; create `tests/test_devices.py`.

- [ ] Step 1: failing tests: first claim 200; re-claim same name+password 200 (idempotent reinstall); same name different password 409; `POST /devices/password` with correct old 200 and updates; wrong old 403; `GET /api/devices` admin-gated returns names+passwords.
- [ ] Step 2: implement per the Interfaces block (upsert timestamps; `now_iso()` like simulator).
- [ ] Step 3: pytest → pass. Commit `feat(hub): device name claim + password registry`.

### Task 5: Forwarder (outbox → Supabase) 

**Files:** Create `hub/forwarder.py`, `tests/test_forwarder.py`. Modify `hub/app.py` lifespan to start/stop the loop.

- [ ] Step 1: failing tests drive `forward_once(cfg)` against a local `http.server` stub: queued doc + 2xx stub ⇒ `status='sent'`, `sent_at` set; 500 stub ⇒ attempts+1, `next_attempt` in future, stays `queued`; `forward_enabled=false` or empty `function_url` ⇒ no-op.
- [ ] Step 2: implement: `async def run(cfg)` loop — every 2 s pick rows `status='queued' AND (next_attempt IS NULL OR next_attempt<=now)` (limit 8), for each build multipart (reuse `upload.py:build_multipart` via import? **No** — hub is separate; copy the 25-line builder into `forwarder.py`) and POST with `urllib.request` in threadpool, header `x-ingest-secret`; success ⇒ `sent`; failure ⇒ backoff `min(600, 5*2**attempts)` seconds, `last_error` saved. `forward_once(cfg)` = one pass (testable sync entry used by the loop).
- [ ] Step 3: pytest → pass. Commit `feat(hub): supabase forwarder with persistent backoff outbox`.

### Task 6: Pending completion + documents API + admin UI

**Files:** Modify `hub/app.py`; create `tests/test_pending.py`.

- [ ] Step 1: failing tests: `POST /api/documents/{id}/complete {"registration_number","test"}` (admin) renames `_pending/42_report.pdf` → `<YYYY-MM>/REG7_report_42.pdf`, sets fields, `status='queued'`; 404 unknown id; 400 if doc not pending or fields blank; `GET /api/documents?status=pending` filters; `GET /api/documents/{id}/file` serves the PDF.
- [ ] Step 2: implement; then add the **admin dashboard** `GET /` — one self-contained HTML page in the simulator's visual style with four tabs (Documents, Pending w/ inline complete-form, Devices w/ password-reveal after entering the admin password, Tests w/ add+delete). All fetches send `X-Admin-Password` from a login box stored in `localStorage`. (UI is exercised manually; endpoints are the tested surface.)
- [ ] Step 3: pytest all → pass; `python -m hub.app` boots and serves `/healthz`. Commit `feat(hub): pending completion + admin dashboard`.

### Task 7: Hub runtime packaging

**Files:** Create `hub/run.bat` (venv bootstrap via uv + `python -m hub.app`), `hub/install-service.bat` (`schtasks /Create /SC ONSTART /RU SYSTEM /TN VirtualCloudPrinterHub` pointing at run.bat, `/F`), `hub/README.md` (first-run: asks super-admin password + limsDocs path, prints ingest URL to paste into client installs; HTTPS note). Modify `hub/app.py` `__main__`: on missing config prompt for super-admin password + limsDocs path, then print `http://<lan-ip>:8000/ingest/<token>`.

- [ ] Step 1: write files; `python -m hub.app` on dev machine with env `HUB_CONFIG` pointing at scratch config boots cleanly.
- [ ] Step 2: Commit `feat(hub): first-run setup + windows service wrappers`.

### Task 8: upload.py — new fields, two-field prompt, tests cache

**Files:** Modify `upload.py` (functions listed in Interfaces; `main()` lines ~601-654), `config.template.json` (+`"device_name": ""`, `"hub_base_url": ""`, template comment). Create `tests/test_upload_client.py`.

- [ ] Step 1: failing tests (import `upload` cross-platform): `read_pending_fields` parses `{"id","test","once"}` and legacy `{"id","once"}`/plain-string files, consumes when once; `build_multipart` unchanged golden check; `main`-level field assembly tested via a fake hub (reuse Task 2 client): drive `post_pdf` with a printer_cfg pointing at the test hub and assert the row got `device_name/test/printed_by/printer/job_id`.
- [ ] Step 2: implement: `read_pending_fields`/`get_job_fields` per Interfaces (prompt answer JSON gains `test`; fall back to pending file for either missing field); in `main()` attach `test` + `device_name` + `printed_by` + `printer` + `job_id` into `extra_fields` next to the existing reg-field block (lines 628-635); after a successful upload call `refresh_tests_cache(config)` (3 s timeout, silent failure, writes `ids\tests-cache.json` BOM-less); pass `-TestsUrl "<hub>/tests" -CacheFile "<ids>\tests-cache.json"` on the prompt-id.ps1 cmdline (line ~240).
- [ ] Step 3: `python3 -m py_compile upload.py` + pytest → pass. Commit `feat(client): send device/test/job fields + shared-test cache`.

### Task 9: prompt-id.ps1 — Test dropdown + Reg#

**Files:** Rewrite dialog body of `prompt-id.ps1` (keep header/params/try-catch shell; add `[string]$TestsUrl='', [string]$CacheFile=''`).

- [ ] Step 1: implement: form 470×300. Row 1 label `Test:` + `ComboBox` (`DropDownList`) filled from `Invoke-RestMethod -Uri $TestsUrl -TimeoutSec 1` → `.tests`, fallback `Get-Content $CacheFile | ConvertFrom-Json`, always append `'Other…'`; hidden `TextBox` shown when `Other…` selected (`Add_SelectedIndexChanged`). Row 2 = existing Reg# textbox + New UUID button. `Attach & print` resolves `$test` (dropdown or other-text, trimmed) and writes `{"id": $val, "test": $test}` compressed JSON BOM-less. Skip unchanged (writes nothing ⇒ pending).
- [ ] Step 2: syntax check `pwsh -NoProfile -Command "[void][System.Management.Automation.Language.Parser]::ParseFile('prompt-id.ps1',[ref]$null,[ref]$e); $e.Count"` → 0 (macOS pwsh ok; WinForms only at runtime). Commit `feat(client): two-field print dialog (Test + Reg#)`.

### Task 10: set-id.ps1 + print-register.ps1 carry Test

**Files:** Modify both (same dropdown/`hub.json`/cache pattern as Task 9 — read `ids\hub.json` for `$TestsUrl` since these run standalone).

- [ ] Step 1: `set-id.ps1`: add Test combo above the id textbox; save writes `{id, test, once}`. `print-register.ps1`: one batch-level Test combo; each per-file pending write includes `test`. Parser syntax check as Task 9.
- [ ] Step 2: Commit `feat(client): pre-set Test in set-id / print-register`.

### Task 11: setup.ps1 — device claim, mandatory password, hub sync

**Files:** Modify `setup.ps1`: param block (`+[string]$DeviceName`, `[string]$PdfPassword`), `Read-PrinterAndUrl` (install: also read DeviceName + password, non-empty), new `Get-HubBase([string]$Url)` (regex `'^(https?://[^/]+)'`), new `Register-Device($hub,$name,$pw)` (`Invoke-RestMethod POST /devices/claim`; 409 ⇒ throw "device name already taken"; connection error ⇒ throw "hub unreachable — install aborted"), `Update-Config` (+`device_name`, `hub_base_url` top-level params), `Do-Install` (call claim BEFORE creating anything; enable `pdf_encryption{enabled=true,password}`; write `ids\hub.json` BOM-less; shortcut `New-DesktopShortcut 'Manage Tests' 'test.bat' '...'`), `Do-SetPassword` (after config write, POST `/devices/password` with old+new; warn on failure), `Do-Add` (reuse stored device/hub values).

- [ ] Step 1: implement all; parser syntax check (as Task 9) → 0 errors.
- [ ] Step 2: Commit `feat(setup): device name claim + install-time mandatory PDF password`.

### Task 12: test.bat + test-manager.ps1

**Files:** Create `test.bat` (same non-elevating pattern as `set-id.bat`) and `test-manager.ps1`: WinForms list of tests (from `ids\hub.json` → `GET /tests`), Add box (`POST /tests`), Delete button prompting for the admin password (`DELETE /tests/{name}` with header). Parser syntax check.

- [ ] Step 1: implement + check + commit `feat(client): shared Test list manager`.

### Task 13: Supabase migration + Edge Function

**Files:** Create `supabase/migrations/001_documents.sql` (table per spec + `alter publication supabase_realtime add table documents;` + RLS: authenticated `select`, no client writes), `supabase/functions/ingest-document/index.ts` (Deno: check `x-ingest-secret` vs `Deno.env.get('INGEST_SECRET')`; `req.formData()`; upload file to bucket `lims-docs` path `<device>/<yyyy-mm>/<ts>_<name>`; insert row via service-role client; 401/400/500 paths), `supabase/README.md` (bucket creation, `supabase functions deploy`, `supabase secrets set INGEST_SECRET`, wiring the URL+secret into hub-config.json).

- [ ] Step 1: write all three; `deno check` if available else careful review. Commit `feat(supabase): documents schema + ingest edge function`.

### Task 14: React Documents component

**Files:** Create `lims-ui/Documents.tsx` (supabase-js v2: initial `select` ordered desc, `.channel().on('postgres_changes', {event:'INSERT', table:'documents'})` prepend, filter inputs for device/test/reg, row click → `createSignedUrl(storage_path, 3600)` open), `lims-ui/README.md` (props: supabase client; note PDFs are AES-256 encrypted — password from hub Devices page).

- [ ] Step 1: write both; `npx tsc --noEmit` if practical else review. Commit `feat(lims-ui): realtime Documents component`.

### Task 15: End-to-end local verification + docs

**Files:** Create `tests/test_e2e_local.py`; modify `CLAUDE.md`, `README.md`, `SETUP.md`.

- [ ] Step 1: e2e test: boot hub app (TestClient), stub "supabase" http server, drive `upload.py.post_pdf` twice (complete + missing-test), run `forwarder.forward_once` — assert file layout, statuses (`sent`, `pending`), stub received the multipart with all fields, completing the pending doc queues+forwards it.
- [ ] Step 2: full `pytest -q` green; `python3 -m py_compile upload.py test_server.py`.
- [ ] Step 3: update docs: CLAUDE.md (new hub section, new coupling contracts: ingest fields, ids\hub.json, prompt JSON), README/SETUP (install now asks device name + password; hub deployment steps; Windows manual checklist for one client before the 60-device rollout).
- [ ] Step 4: Commit `test+docs: end-to-end hub flow and rollout guide`.

---

## Self-Review Notes

- Spec coverage: ingest/archive (T2), pending-hold (T2/T6), shared Test list incl. auto-add from "Other…" (T2/T3/T9/T12), device names + uniqueness + folder layout (T2/T4/T11), install-time mandatory password + change + central forgot-password page (T4/T6/T11), ms-latency LIMS (T5/T13/T14 Realtime), doc↔reg filename link (T2), 60-concurrent safety (T2 test), error handling table (T2/T5/T8 keep existing failed\ path), testing plan (T15). No gaps found.
- Type consistency: `read_pending_fields`/`get_job_fields` tuple returns used consistently in T8; ingest field names identical in T2/T5/T8/T13.
- simulator/ intentionally left untouched as the dev HTTP tool; hub/ is the production evolution (noted vs spec wording).
