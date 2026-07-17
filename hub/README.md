# Central Hub

The LAN receiver that makes the whole system work without internet on the
client machines. Runs on the **central desktop** (the one that hosts the
`limsDocs` share and *does* have internet, e.g. `192.168.1.172`).

```
60 clients ──POST over LAN──▶ HUB ──archives──▶ limsDocs\<device>\<YYYY-MM>\
                                 └──forwards──▶ Supabase (cloud LIMS, ms latency)
```

## What it does

- **Receives** every print job (PDF + Test + Registration number + device/user)
  at `POST /ingest/<token>`.
- **Archives** into `limsDocs\<device_name>\<YYYY-MM>\<reg>_<docname>_<jobid>.pdf`
  — the share keeps working exactly as before, now organized per device.
- **Holds pending** documents (missing Test or Reg#) under `<device>\_pending\`;
  complete them from the dashboard and they are renamed + forwarded.
- **Forwards** complete documents to the Supabase Edge Function (see
  `../supabase/README.md`) with retry/backoff forever — an internet blip loses
  nothing; the limsDocs copy is never deleted.
- **Shared Test list** for every client's print dialog (`GET/POST /tests`).
- **Device registry**: client installs claim a unique device name and register
  their PDF password. The **Devices** tab (super-admin password) is the
  "forgot password" lookup.

## Quick start (on the central desktop)

1. Copy this repository to the central desktop.
2. Double-click `hub\run.bat`.
   First run asks for the **super-admin password** and the **limsDocs path**,
   then prints the **ingest URL**:
   `http://<this-machine-ip>:8000/ingest/<token>` — paste that URL into every
   client's `install.bat` prompt.
3. Open the dashboard at `http://localhost:8000/` (tabs: Documents, Pending,
   Devices, Tests).
4. Allow inbound TCP 8000 in Windows Firewall for the LAN:
   `netsh advfirewall firewall add rule name="VCP Hub" dir=in action=allow protocol=TCP localport=8000`
5. To start automatically at boot: right-click `install-service.bat` → Run as
   administrator.
6. To push to the cloud LIMS, deploy `../supabase/` and put the function URL +
   secret into `hub\data\hub-config.json`:

```json
"supabase": {
  "function_url": "https://<project>.supabase.co/functions/v1/ingest-document",
  "ingest_secret": "<the secret you set with supabase secrets set>"
}
```

Restart the hub after editing the config.

## Notes

- `hub\data\` (config with secrets, hub.db) is git-ignored — never commit it.
- The hub listens on plain HTTP for the LAN. If you later want TLS, put the
  hub behind a reverse proxy (e.g. Caddy) and change only the client URLs.
- Development: `uv venv .venv && source .venv/bin/activate &&
  uv pip install -r hub/requirements.txt -r hub/requirements-dev.txt`,
  then `pytest tests/ -q` from the repo root.
