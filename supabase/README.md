# Supabase (cloud LIMS backend) — ingest side

What the Central Hub forwards to, and what the React LIMS UI reads from.

```
hub/forwarder.py ──POST + x-ingest-secret──▶ Edge Function `ingest-document`
                                              ├─▶ Storage bucket `lims-docs` (private)
                                              └─▶ table `public.documents`  ──Realtime──▶ React UI (ms)
```

## One-time setup (with the [Supabase CLI](https://supabase.com/docs/guides/cli))

```bash
supabase link --project-ref <your-project-ref>

# 1. Table + indexes + RLS + Realtime + private storage bucket
supabase db push          # applies migrations/001_documents.sql

# 2. The shared secret the hub must present (pick a long random string)
supabase secrets set INGEST_SECRET=<long-random-string>

# 3. Deploy the ingest endpoint
supabase functions deploy ingest-document
```

Then wire the hub to it — on the central desktop edit `hub\data\hub-config.json`:

```json
"supabase": {
  "function_url": "https://<project-ref>.supabase.co/functions/v1/ingest-document",
  "ingest_secret": "<the same long random string>"
}
```

and restart the hub. Queued documents (status `queued` in the hub dashboard)
start flowing immediately; each shows up in the LIMS UI in milliseconds.

## Quick smoke test

```bash
curl -X POST "https://<project-ref>.supabase.co/functions/v1/ingest-document" \
  -H "x-ingest-secret: <secret>" \
  -F registration_number=TEST-1 -F test=CBC -F device_name=DEV-TEST \
  -F printed_by=me -F docname=smoke -F file=@some.pdf
# → {"ok":true,"storage_path":"DEV-TEST/2026-07/..."}
```

## Notes

- The Edge Function **requires** `registration_number` and `test` — the hub
  only forwards complete documents, incomplete ones are completed on the hub's
  Pending page first.
- Client apps never write to `documents` or the bucket (RLS denies by
  default); only the function's service-role key does.
- PDFs arrive **already AES-256-encrypted** by the printing device. Readers
  need that device's password — look it up on the hub dashboard → Devices.
- On a DB insert failure the function removes the uploaded object and returns
  500, so the hub retries the whole document later (no orphans, no dupes).
