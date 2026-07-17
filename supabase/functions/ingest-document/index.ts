// ingest-document - Supabase Edge Function
// ==========================================
// Receives one printed PDF (multipart/form-data) from the on-prem Central Hub,
// stores it in the private 'lims-docs' bucket and inserts a row into
// public.documents (which Realtime pushes to the LIMS UI instantly).
//
// Auth: the hub sends the shared secret in the `x-ingest-secret` header.
//   supabase secrets set INGEST_SECRET=<long-random-string>
// SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY are injected automatically.
//
// Deploy:  supabase functions deploy ingest-document
// The hub's multipart fields (see hub/forwarder.py):
//   registration_number, test, device_name, printed_by, docname, printed_at
//   + file field "file" (the PDF, AES-256-encrypted by the client device).

import { createClient } from "npm:@supabase/supabase-js@2";

function sanitize(name: string, fallback = "document.pdf"): string {
  const safe = (name || "")
    .split("")
    .filter((c) => /[a-zA-Z0-9._\- ]/.test(c))
    .join("")
    .trim();
  return safe || fallback;
}

// Parse a printed_at value defensively into an ISO string, or null. The hub
// now forwards strict ISO-8601 ("...THH:MM:SSZ"), but tolerate the legacy
// space-separated hub form and never throw on a bad value (a RangeError here
// would 500 every forward and strand the already-uploaded object).
function parsePrintedAt(raw: string): string | null {
  if (!raw) return null;
  const normalized = raw.includes("T") ? raw : raw.replace(" ", "T") + "Z";
  const d = new Date(normalized);
  return isNaN(d.getTime()) ? null : d.toISOString();
}

Deno.serve(async (req: Request): Promise<Response> => {
  if (req.method !== "POST") {
    return new Response("method not allowed", { status: 405 });
  }

  const secret = Deno.env.get("INGEST_SECRET") ?? "";
  const given = req.headers.get("x-ingest-secret") ?? "";
  if (!secret || given !== secret) {
    return new Response(JSON.stringify({ error: "unauthorized" }), {
      status: 401,
      headers: { "Content-Type": "application/json" },
    });
  }

  let form: FormData;
  try {
    form = await req.formData();
  } catch {
    return new Response(JSON.stringify({ error: "expected multipart/form-data" }), {
      status: 400,
      headers: { "Content-Type": "application/json" },
    });
  }

  const file = form.get("file");
  if (!(file instanceof File)) {
    return new Response(JSON.stringify({ error: "missing file part" }), {
      status: 400,
      headers: { "Content-Type": "application/json" },
    });
  }
  const field = (k: string) => {
    const v = form.get(k);
    return typeof v === "string" ? v.trim() : "";
  };
  const registration_number = field("registration_number");
  const test = field("test");
  const device_name = field("device_name") || "UNKNOWN-DEVICE";
  if (!registration_number || !test) {
    // The hub only forwards complete documents; reject anything else so a
    // misconfigured client cannot create half-filled LIMS records.
    return new Response(
      JSON.stringify({ error: "registration_number and test are required" }),
      { status: 400, headers: { "Content-Type": "application/json" } },
    );
  }

  const supabase = createClient(
    Deno.env.get("SUPABASE_URL")!,
    Deno.env.get("SUPABASE_SERVICE_ROLE_KEY")!,
  );

  // <device>/<yyyy-mm>/<timestamp>_<original-name> - unique per upload.
  const now = new Date();
  const yyyymm = `${now.getUTCFullYear()}-${String(now.getUTCMonth() + 1).padStart(2, "0")}`;
  const stamp = now.toISOString().replace(/[:.]/g, "-");
  const objectKey = `${sanitize(device_name, "UNKNOWN-DEVICE")}/${yyyymm}/${stamp}_${sanitize(file.name)}`;

  // Parse metadata BEFORE the upload so a bad value can't strand an object.
  const printedAt = parsePrintedAt(field("printed_at"));

  const bytes = new Uint8Array(await file.arrayBuffer());
  const up = await supabase.storage
    .from("lims-docs")
    .upload(objectKey, bytes, { contentType: "application/pdf", upsert: false });
  if (up.error) {
    return new Response(JSON.stringify({ error: `storage: ${up.error.message}` }), {
      status: 500,
      headers: { "Content-Type": "application/json" },
    });
  }

  const ins = await supabase.from("documents").insert({
    registration_number,
    test,
    device_name,
    printed_by: field("printed_by"),
    docname: field("docname"),
    storage_path: objectKey,
    printed_at: printedAt,
  });
  if (ins.error) {
    // Roll the file back so a DB failure doesn't leave an orphan object;
    // the hub will retry the whole upload later.
    await supabase.storage.from("lims-docs").remove([objectKey]);
    return new Response(JSON.stringify({ error: `db: ${ins.error.message}` }), {
      status: 500,
      headers: { "Content-Type": "application/json" },
    });
  }

  return new Response(JSON.stringify({ ok: true, storage_path: objectKey }), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
});
