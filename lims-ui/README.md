# LIMS UI — live Documents component (React + Supabase)

Drop-in component for your existing React LIMS web app. Shows every printed
document the moment the hub forwards it (Supabase Realtime → milliseconds),
with filters and one-click PDF viewing.

## Install

Copy `Documents.tsx` into your app and render it with your existing Supabase
client (`@supabase/supabase-js` v2):

```tsx
import { createClient } from "@supabase/supabase-js";
import { Documents } from "./Documents";

const supabase = createClient(SUPABASE_URL, SUPABASE_ANON_KEY);

export function DocumentsPage() {
  return <Documents supabase={supabase} />;
}
```

Requirements (from `../supabase/README.md`, one-time):
- migration `001_documents.sql` applied (table + Realtime + RLS + bucket),
- users are **signed in** (RLS grants `select` to `authenticated`),
- Realtime is enabled for the project (default on).

## Linking to your LIMS records

Rows carry `registration_number` — join it against your own tables to attach
documents to a patient/sample record, e.g.:

```sql
select * from documents where registration_number = :reg order by id desc;
```

## About the PDFs

Files open via 1-hour signed URLs from the private `lims-docs` bucket. They
are **AES-256-encrypted** by the device that printed them; the browser's PDF
viewer prompts for the password. Forgot it? Hub dashboard → **Devices**
(super-admin password) lists every device's current password.
