/**
 * Documents — live list of printed documents for the LIMS web app.
 *
 * Subscribes to INSERTs on public.documents via Supabase Realtime, so a page
 * printed on any of the lab devices appears here within milliseconds of the
 * hub forwarding it. Filter by device / test / registration number; click a
 * row to open the PDF via a short-lived signed URL.
 *
 * The PDFs are AES-256-encrypted by the printing device — the reader's PDF
 * viewer will ask for that device's password (recoverable on the hub
 * dashboard → Devices, super-admin gated).
 *
 * Usage:
 *   import { Documents } from "./Documents";
 *   <Documents supabase={supabaseClient} />
 */

import { useEffect, useMemo, useState } from "react";
import type { SupabaseClient } from "@supabase/supabase-js";

export interface DocumentRow {
  id: number;
  registration_number: string;
  test: string;
  device_name: string;
  printed_by: string | null;
  docname: string | null;
  storage_path: string;
  printed_at: string | null;
  received_at: string;
}

const PAGE_SIZE = 200;

export function Documents({ supabase }: { supabase: SupabaseClient }) {
  const [rows, setRows] = useState<DocumentRow[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [fDevice, setFDevice] = useState("");
  const [fTest, setFTest] = useState("");
  const [fReg, setFReg] = useState("");

  useEffect(() => {
    let cancelled = false;

    (async () => {
      const { data, error } = await supabase
        .from("documents")
        .select("*")
        .order("id", { ascending: false })
        .limit(PAGE_SIZE);
      if (cancelled) return;
      if (error) setError(error.message);
      else setRows((data ?? []) as DocumentRow[]);
      setLoading(false);
    })();

    // Realtime: new prints appear instantly (ms after the hub forwards them).
    const channel = supabase
      .channel("documents-inserts")
      .on(
        "postgres_changes",
        { event: "INSERT", schema: "public", table: "documents" },
        (payload) => {
          const doc = payload.new as DocumentRow;
          setRows((prev) =>
            prev.some((r) => r.id === doc.id) ? prev : [doc, ...prev],
          );
        },
      )
      .subscribe();

    return () => {
      cancelled = true;
      supabase.removeChannel(channel);
    };
  }, [supabase]);

  const filtered = useMemo(() => {
    const d = fDevice.toLowerCase(), t = fTest.toLowerCase(), r = fReg.toLowerCase();
    return rows.filter(
      (x) =>
        (!d || x.device_name.toLowerCase().includes(d)) &&
        (!t || x.test.toLowerCase().includes(t)) &&
        (!r || x.registration_number.toLowerCase().includes(r)),
    );
  }, [rows, fDevice, fTest, fReg]);

  async function openPdf(doc: DocumentRow) {
    const { data, error } = await supabase.storage
      .from("lims-docs")
      .createSignedUrl(doc.storage_path, 3600);
    if (error || !data?.signedUrl) {
      alert(`Could not open the document: ${error?.message ?? "no URL"}`);
      return;
    }
    window.open(data.signedUrl, "_blank", "noopener");
  }

  if (loading) return <p>Loading documents…</p>;
  if (error) return <p role="alert">Failed to load documents: {error}</p>;

  return (
    <div>
      <div style={{ display: "flex", gap: 8, marginBottom: 12, flexWrap: "wrap" }}>
        <input placeholder="Filter: device" value={fDevice}
               onChange={(e) => setFDevice(e.target.value)} />
        <input placeholder="Filter: test" value={fTest}
               onChange={(e) => setFTest(e.target.value)} />
        <input placeholder="Filter: registration #" value={fReg}
               onChange={(e) => setFReg(e.target.value)} />
      </div>
      <table style={{ width: "100%", borderCollapse: "collapse" }}>
        <thead>
          <tr>
            <th align="left">Registration #</th>
            <th align="left">Test</th>
            <th align="left">Document</th>
            <th align="left">Device</th>
            <th align="left">Printed by</th>
            <th align="left">Received</th>
            <th />
          </tr>
        </thead>
        <tbody>
          {filtered.map((doc) => (
            <tr key={doc.id} style={{ borderTop: "1px solid #ddd" }}>
              <td><code>{doc.registration_number}</code></td>
              <td>{doc.test}</td>
              <td>{doc.docname}</td>
              <td>{doc.device_name}</td>
              <td>{doc.printed_by}</td>
              <td>{new Date(doc.received_at).toLocaleString()}</td>
              <td>
                <button onClick={() => openPdf(doc)}>Open PDF</button>
              </td>
            </tr>
          ))}
          {filtered.length === 0 && (
            <tr><td colSpan={7} style={{ padding: 16, color: "#888" }}>
              No documents match.
            </td></tr>
          )}
        </tbody>
      </table>
    </div>
  );
}
