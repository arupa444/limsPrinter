-- Documents ingested from the print hub. One row per printed PDF.
-- The React LIMS UI subscribes to INSERTs on this table via Supabase Realtime,
-- so new prints appear in the UI within milliseconds of the hub forwarding them.

create table if not exists public.documents (
  id                  bigint generated always as identity primary key,
  registration_number text not null,
  test                text not null,
  device_name         text not null,
  printed_by          text,
  docname             text,
  storage_path        text not null,   -- object key in the 'lims-docs' bucket
  printed_at          timestamptz,
  received_at         timestamptz not null default now()
);

create index if not exists documents_registration_idx
  on public.documents (registration_number);
create index if not exists documents_device_idx
  on public.documents (device_name);
create index if not exists documents_test_idx
  on public.documents (test);

-- Realtime: let the UI receive INSERT events.
alter publication supabase_realtime add table public.documents;

-- RLS: signed-in LIMS users can read; nobody writes from the client side.
-- (The ingest edge function uses the service-role key, which bypasses RLS.)
alter table public.documents enable row level security;

create policy "documents are readable by authenticated users"
  on public.documents for select
  to authenticated
  using (true);

-- No insert/update/delete policies: client writes are denied by default.

-- Storage bucket for the PDFs (private; the UI opens files via signed URLs).
insert into storage.buckets (id, name, public)
values ('lims-docs', 'lims-docs', false)
on conflict (id) do nothing;

create policy "lims users can read documents bucket"
  on storage.objects for select
  to authenticated
  using (bucket_id = 'lims-docs');
