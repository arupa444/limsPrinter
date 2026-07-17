"""Central Hub - LAN receiver + limsDocs archiver + Supabase forwarder.

Runs on the central desktop (the machine that hosts the limsDocs share and has
internet). The 60 LAN-only clients POST print jobs here; the hub:

  1. archives each PDF into  <limsDocs>\\<device_name>\\<YYYY-MM>\\
         <registration>_<docname>_<jobid>.pdf
     (documents missing Test / Reg# go to <device>\\_pending\\ instead),
  2. queues complete documents for the Supabase Edge Function (forwarder.py),
  3. serves the shared "Test" dropdown list and the device-name/password
     registry used by the client installers,
  4. serves an admin dashboard (documents / pending / devices / tests).

Concurrency model is inherited from the simulator: async endpoints, blocking
DB/file work on the threadpool (ceiling 128), streamed writes, SQLite WAL.
"""

import asyncio
import os
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse
from starlette.concurrency import run_in_threadpool

from . import db, forwarder, hubconfig

THREADPOOL_TOKENS = 128
STREAM_CHUNK = 1 << 20  # 1 MiB


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def sanitize(name, default="document"):
    safe = "".join(c for c in (name or "") if c.isalnum() or c in "._- ").strip()
    safe = safe.strip(". ")
    return safe or default


def _stream_to_disk(upload_file, dest_path):
    total = 0
    upload_file.seek(0)
    with open(dest_path, "wb") as fh:
        while True:
            chunk = upload_file.read(STREAM_CHUNK)
            if not chunk:
                break
            fh.write(chunk)
            total += len(chunk)
    return total


def _unique_path(directory, filename):
    """Return a path in `directory` that does not exist yet (base, base_1, ...).
    Reserves the name by creating the file, so 60 simultaneous jobs with the
    same target name cannot race each other."""
    stem, ext = os.path.splitext(filename)
    for i in range(1000):
        candidate = os.path.join(
            directory, stem + ("" if i == 0 else "_%d" % i) + ext)
        try:
            fd = os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            return candidate
        except FileExistsError:
            continue
    raise RuntimeError("Could not find a free filename for %s" % filename)


def create_app(cfg):
    db.init_db(hubconfig.db_path(cfg))
    dbp = hubconfig.db_path(cfg)

    @asynccontextmanager
    async def lifespan(_app):
        try:
            import anyio
            anyio.to_thread.current_default_thread_limiter().total_tokens = THREADPOOL_TOKENS
        except Exception:
            pass
        task = None
        if cfg.get("forward_enabled"):
            task = asyncio.create_task(forwarder.run(cfg))
        yield
        if task:
            task.cancel()

    app = FastAPI(title="Virtual Cloud Printer - Central Hub", lifespan=lifespan)
    app.state.cfg = cfg

    def require_admin(header_value):
        pw = cfg.get("super_admin_password") or ""
        if not pw or not header_value or not secrets.compare_digest(header_value, pw):
            raise HTTPException(status_code=401, detail="Invalid admin password.")

    # ------------------------------------------------------------------ ingest
    @app.post("/ingest/{token}")
    async def ingest(token: str, request: Request):
        if not secrets.compare_digest(token, cfg["ingest_token"]):
            raise HTTPException(status_code=404, detail="Unknown ingest token.")

        form = await request.form()
        fields, upload = {}, None
        for key, value in form.multi_items():
            if isinstance(value, str):
                fields[key] = value.strip()
            else:
                upload = value
        if upload is None:
            raise HTTPException(status_code=400, detail="No file part in the upload.")

        device = sanitize(fields.get("device_name"), "UNKNOWN-DEVICE")
        docname = fields.get("docname") or (upload.filename or "document")
        reg = fields.get("registration_number", "")
        test = fields.get("test", "")
        job_id = sanitize(fields.get("job_id"), "0")
        complete = bool(reg and test)
        status = "queued" if complete else "pending"

        doc_stem = sanitize(os.path.splitext(docname)[0])
        if complete:
            subdir = datetime.now(timezone.utc).strftime("%Y-%m")
            fname = "%s_%s_%s.pdf" % (sanitize(reg), doc_stem, job_id)
        else:
            subdir = "_pending"
            fname = "%s_%s.pdf" % (job_id, doc_stem)
        dest_dir = os.path.join(cfg["limsdocs_path"], device, subdir)

        def _store():
            os.makedirs(dest_dir, exist_ok=True)
            dest = _unique_path(dest_dir, fname)
            size = _stream_to_disk(upload.file, dest)
            return dest, size

        dest, size = await run_in_threadpool(_store)

        def _insert(conn):
            if test:
                conn.execute(
                    "INSERT OR IGNORE INTO tests (name, created_at) VALUES (?, ?)",
                    (test, now_iso()))
            cur = conn.execute(
                "INSERT INTO documents (device_name, printed_by, printer, docname,"
                " registration_number, test, stored_path, size, status,"
                " printed_at, received_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (device, fields.get("printed_by", ""), fields.get("printer", ""),
                 docname, reg, test, dest, size, status,
                 fields.get("printed_at", "") or now_iso(), now_iso()))
            return cur.lastrowid

        doc_id = await db.run_db(dbp, _insert)
        return JSONResponse({"ok": True, "id": doc_id, "status": status})

    # ------------------------------------------------------------- shared tests
    @app.get("/tests")
    async def list_tests():
        rows = await db.run_db(dbp, lambda c: c.execute(
            "SELECT name FROM tests ORDER BY name COLLATE NOCASE").fetchall())
        return {"tests": [r["name"] for r in rows]}

    @app.post("/tests")
    async def add_test(request: Request):
        body = await request.json()
        name = str(body.get("name", "")).strip()
        if not name or len(name) > 100:
            raise HTTPException(status_code=400,
                                detail="Test name must be 1-100 characters.")
        await db.run_db(dbp, lambda c: c.execute(
            "INSERT OR IGNORE INTO tests (name, created_at) VALUES (?, ?)",
            (name, now_iso())))
        return {"ok": True}

    @app.delete("/tests")
    async def delete_test(name: str,
                          x_admin_password: str = Header(default="")):
        # Name comes via the query string (?name=...), NOT a path segment, so
        # test names containing '/' (legal - auto-added from the "Other..." box)
        # are removable instead of 404-ing on the decoded path.
        require_admin(x_admin_password)
        await db.run_db(dbp, lambda c: c.execute(
            "DELETE FROM tests WHERE name = ? COLLATE NOCASE", (name,)))
        return {"ok": True}

    # ----------------------------------------------------------------- devices
    @app.post("/devices/claim")
    async def claim_device(request: Request):
        body = await request.json()
        name = str(body.get("device_name", "")).strip()
        pw = str(body.get("password", ""))
        if not name or not pw:
            raise HTTPException(status_code=400,
                                detail="device_name and password are required.")
        row = await db.run_db(dbp, lambda c: c.execute(
            "SELECT password FROM devices WHERE device_name = ?", (name,)).fetchone())
        if row is None:
            await db.run_db(dbp, lambda c: c.execute(
                "INSERT INTO devices (device_name, password, registered_at, updated_at)"
                " VALUES (?,?,?,?)", (name, pw, now_iso(), now_iso())))
            return {"ok": True, "created": True}
        if secrets.compare_digest(row["password"], pw):
            return {"ok": True, "created": False}  # idempotent reinstall
        raise HTTPException(status_code=409,
                            detail="Device name already taken. Choose another name.")

    @app.post("/devices/password")
    async def change_device_password(request: Request):
        body = await request.json()
        name = str(body.get("device_name", "")).strip()
        old = str(body.get("old_password", ""))
        new = str(body.get("new_password", ""))
        if not name or not new:
            raise HTTPException(status_code=400,
                                detail="device_name and new_password are required.")
        row = await db.run_db(dbp, lambda c: c.execute(
            "SELECT password FROM devices WHERE device_name = ?", (name,)).fetchone())
        if row is None or not secrets.compare_digest(row["password"], old):
            raise HTTPException(status_code=403,
                                detail="Unknown device or wrong current password.")
        await db.run_db(dbp, lambda c: c.execute(
            "UPDATE devices SET password = ?, updated_at = ? WHERE device_name = ?",
            (new, now_iso(), name)))
        return {"ok": True}

    @app.get("/api/devices")
    async def admin_devices(x_admin_password: str = Header(default="")):
        require_admin(x_admin_password)
        rows = await db.run_db(dbp, lambda c: c.execute(
            "SELECT device_name, password, registered_at, updated_at FROM devices"
            " ORDER BY device_name").fetchall())
        return [dict(r) for r in rows]

    # --------------------------------------------------------------- documents
    @app.get("/api/documents")
    async def admin_documents(status: str = "",
                              x_admin_password: str = Header(default="")):
        require_admin(x_admin_password)
        if status:
            rows = await db.run_db(dbp, lambda c: c.execute(
                "SELECT * FROM documents WHERE status = ? ORDER BY id DESC",
                (status,)).fetchall())
        else:
            rows = await db.run_db(dbp, lambda c: c.execute(
                "SELECT * FROM documents ORDER BY id DESC").fetchall())
        return [dict(r) for r in rows]

    @app.post("/api/documents/{doc_id}/complete")
    async def complete_document(doc_id: int, request: Request,
                                x_admin_password: str = Header(default="")):
        require_admin(x_admin_password)
        body = await request.json()
        reg = str(body.get("registration_number", "")).strip()
        test = str(body.get("test", "")).strip()
        if not reg or not test:
            raise HTTPException(status_code=400,
                                detail="registration_number and test are required.")
        row = await db.run_db(dbp, lambda c: c.execute(
            "SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone())
        if row is None:
            raise HTTPException(status_code=404, detail="No such document.")
        if row["status"] != "pending":
            raise HTTPException(status_code=400, detail="Document is not pending.")

        doc_stem = sanitize(os.path.splitext(row["docname"] or "document")[0])
        job_id = None
        # Recover the job id from the pending filename "<jobid>_<doc>.pdf".
        base = os.path.basename(row["stored_path"])
        job_id = base.split("_", 1)[0] if "_" in base else "0"
        subdir = datetime.now(timezone.utc).strftime("%Y-%m")
        dest_dir = os.path.join(cfg["limsdocs_path"],
                                sanitize(row["device_name"], "UNKNOWN-DEVICE"), subdir)
        fname = "%s_%s_%s.pdf" % (sanitize(reg), doc_stem, job_id)

        def _move():
            os.makedirs(dest_dir, exist_ok=True)
            dest = _unique_path(dest_dir, fname)
            os.replace(row["stored_path"], dest)
            return dest

        dest = await run_in_threadpool(_move)

        def _update(conn):
            conn.execute("INSERT OR IGNORE INTO tests (name, created_at) VALUES (?,?)",
                         (test, now_iso()))
            conn.execute(
                "UPDATE documents SET registration_number=?, test=?, stored_path=?,"
                " status='queued', next_attempt=NULL WHERE id=?",
                (reg, test, dest, doc_id))

        await db.run_db(dbp, _update)
        return {"ok": True, "stored_path": dest}

    @app.get("/api/documents/{doc_id}/file")
    async def document_file(doc_id: int, x_admin_password: str = Header(default="")):
        require_admin(x_admin_password)
        row = await db.run_db(dbp, lambda c: c.execute(
            "SELECT stored_path, docname FROM documents WHERE id = ?",
            (doc_id,)).fetchone())
        if row is None or not os.path.isfile(row["stored_path"]):
            raise HTTPException(status_code=404, detail="Not found.")
        fname = os.path.basename(row["stored_path"])
        return FileResponse(row["stored_path"], media_type="application/pdf",
                            filename=fname)

    @app.get("/healthz")
    async def healthz():
        return PlainTextResponse("ok")

    @app.get("/", response_class=HTMLResponse)
    async def dashboard():
        return HTMLResponse(DASHBOARD)

    return app


# --------------------------------------------------------------------------- #
# Admin dashboard (single self-contained page; all data via the /api routes)
# --------------------------------------------------------------------------- #
DASHBOARD = """<!doctype html>
<html><head><meta charset="utf-8"><title>Virtual Cloud Printer - Central Hub</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
 :root{--bg:#0f1216;--card:#171c24;--line:#262d38;--fg:#e6edf3;--mut:#9aa7b4;--acc:#4c8dff;--ok:#2ea043;--warn:#d29922}
 *{box-sizing:border-box} body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.5 system-ui,Segoe UI,Roboto,sans-serif}
 header{padding:16px 24px;border-bottom:1px solid var(--line);display:flex;gap:14px;align-items:center;flex-wrap:wrap}
 h1{font-size:16px;margin:0;font-weight:600}
 nav button{background:#222b36;color:var(--fg);border:0;border-radius:7px;padding:7px 14px;cursor:pointer;margin-right:6px}
 nav button.active{background:var(--acc)}
 main{padding:24px;max-width:1100px;margin:0 auto}
 .card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px;margin-bottom:16px}
 input,select,button{font:inherit} input{background:#0d1117;border:1px solid var(--line);color:var(--fg);border-radius:7px;padding:7px 10px}
 button.pri{background:var(--acc);color:#fff;border:0;border-radius:7px;padding:7px 14px;cursor:pointer}
 table{width:100%;border-collapse:collapse;margin-top:8px} th,td{text-align:left;padding:7px;border-bottom:1px solid var(--line);vertical-align:top}
 th{color:var(--mut);font-weight:500;font-size:12px} code{background:#0d1117;padding:2px 6px;border-radius:5px;word-break:break-all}
 .muted{color:var(--mut)} .pill{border-radius:20px;padding:1px 10px;font-size:12px}
 .sent{background:#12341c;color:#4ade80}.queued{background:#332b12;color:#facc15}.pending{background:#3a1420;color:#fb7185}
 .del{cursor:pointer;color:#ff6b6b} a{color:var(--acc)}
</style></head><body>
<header>
  <h1>Central Hub</h1>
  <nav>
    <button id="b-docs" class="active" data-view="docs">Documents</button>
    <button id="b-pending" data-view="pending">Pending</button>
    <button id="b-devices" data-view="devices">Devices</button>
    <button id="b-tests" data-view="tests">Tests</button>
  </nav>
  <div style="flex:1"></div>
  <input id="admin" type="password" placeholder="super-admin password" size="24">
  <button class="pri" id="unlock">Unlock</button>
</header>
<main>
  <div class="card" id="v-docs">
    <b>All documents</b> <button class="pri" id="refresh-docs" style="float:right">Refresh</button>
    <table id="t-docs"><thead><tr><th>ID</th><th>Device</th><th>Reg #</th><th>Test</th><th>Document</th><th>By</th><th>Status</th><th>Received</th><th></th></tr></thead><tbody></tbody></table>
  </div>
  <div class="card" id="v-pending" style="display:none">
    <b>Pending - fill in the missing fields to send to LIMS</b>
    <table id="t-pending"><thead><tr><th>ID</th><th>Device</th><th>Document</th><th>By</th><th>Received</th><th>Reg #</th><th>Test</th><th></th></tr></thead><tbody></tbody></table>
  </div>
  <div class="card" id="v-devices" style="display:none">
    <b>Devices & PDF passwords</b> <span class="muted">(forgot-password lookup)</span>
    <table id="t-devices"><thead><tr><th>Device</th><th>PDF password</th><th>Registered</th><th>Updated</th></tr></thead><tbody></tbody></table>
  </div>
  <div class="card" id="v-tests" style="display:none">
    <b>Shared Test dropdown</b>
    <div style="margin:10px 0"><input id="newtest" placeholder="new test name">
    <button class="pri" id="addtest">Add</button></div>
    <table id="t-tests"><thead><tr><th>Name</th><th></th></tr></thead><tbody></tbody></table>
  </div>
</main>
<script>
 // All rows are built with createElement + textContent and handlers attached as
 // closures - NO innerHTML on data and NO inline onclick - so attacker-supplied
 // strings (e.g. a Test name added via the unauthenticated POST /tests) can
 // never execute as markup or script in this admin console.
 const tok=()=>sessionStorage.getItem('hub_admin')||'';
 function hdr(){return {'X-Admin-Password':tok(),'Content-Type':'application/json'};}
 let view='docs';
 // el(tag, props, children) - textContent/attrs only; children are nodes/strings.
 function el(tag, props, children){
   const n=document.createElement(tag);
   if(props) for(const k in props){
     if(k==='class') n.className=props[k];
     else if(k==='text') n.textContent=props[k];
     else n.setAttribute(k, props[k]);
   }
   for(const c of (children||[])) n.appendChild(typeof c==='string'?document.createTextNode(c):c);
   return n;
 }
 function td(text, className){ return el('td', className?{class:className, text:text}:{text:text}); }
 function msgRow(cols, text){ const tr=el('tr'); const c=td(text,'muted'); c.colSpan=cols; tr.appendChild(c); return tr; }
 function show(v){view=v;for(const x of ['docs','pending','devices','tests']){
   document.getElementById('v-'+x).style.display=x===v?'block':'none';
   document.getElementById('b-'+x).className=x===v?'active':'';}refresh();}
 async function refresh(){
   if(view==='docs'||view==='pending'){
     const q=view==='pending'?'?status=pending':'';
     const r=await fetch('/api/documents'+q,{headers:hdr()});
     const tb=document.querySelector(view==='docs'?'#t-docs tbody':'#t-pending tbody');tb.replaceChildren();
     if(!r.ok){tb.appendChild(msgRow(9,'Enter the super-admin password above.'));return;}
     for(const d of await r.json()){
       const tr=el('tr');
       if(view==='docs'){
         tr.appendChild(td(''+d.id));
         tr.appendChild(td(d.device_name));
         tr.appendChild(el('td',null,[el('code',{text:d.registration_number||'-'})]));
         tr.appendChild(td(d.test||'-'));
         tr.appendChild(td(d.docname));
         tr.appendChild(td(d.printed_by,'muted'));
         const st=el('td'); const pill=el('span',{class:'pill '+d.status,text:d.status}); st.appendChild(pill);
         if(d.last_error){ st.appendChild(document.createTextNode(' ')); st.appendChild(el('span',{class:'muted',title:d.last_error,text:'!'})); }
         tr.appendChild(st);
         tr.appendChild(td(d.received_at,'muted'));
         const act=el('td'); const a=el('a',{href:'#',text:'pdf'});
         a.addEventListener('click',(e)=>{e.preventDefault();dl(d.id);}); act.appendChild(a); tr.appendChild(act);
       }else{
         tr.appendChild(td(''+d.id));
         tr.appendChild(td(d.device_name));
         tr.appendChild(td(d.docname));
         tr.appendChild(td(d.printed_by,'muted'));
         tr.appendChild(td(d.received_at,'muted'));
         const regIn=el('input',{size:'12',value:d.registration_number||''});
         const testIn=el('input',{size:'12',value:d.test||''});
         tr.appendChild(el('td',null,[regIn]));
         tr.appendChild(el('td',null,[testIn]));
         const btn=el('button',{class:'pri',text:'Send to LIMS'});
         btn.addEventListener('click',()=>complete(d.id,regIn.value.trim(),testIn.value.trim()));
         tr.appendChild(el('td',null,[btn]));
       }
       tb.appendChild(tr);
     }
   }else if(view==='devices'){
     const r=await fetch('/api/devices',{headers:hdr()});
     const tb=document.querySelector('#t-devices tbody');tb.replaceChildren();
     if(!r.ok){tb.appendChild(msgRow(4,'Enter the super-admin password above.'));return;}
     for(const d of await r.json()){
       const tr=el('tr');
       tr.appendChild(td(d.device_name));
       tr.appendChild(el('td',null,[el('code',{text:d.password})]));
       tr.appendChild(td(d.registered_at,'muted'));
       tr.appendChild(td(d.updated_at,'muted'));
       tb.appendChild(tr);
     }
   }else{
     const r=await fetch('/tests');const tb=document.querySelector('#t-tests tbody');tb.replaceChildren();
     for(const t of (await r.json()).tests){
       const tr=el('tr'); tr.appendChild(td(t));
       const del=el('span',{class:'del',text:'[delete]'});
       del.addEventListener('click',()=>delTest(t));
       tr.appendChild(el('td',null,[del]));
       tb.appendChild(tr);
     }
   }
 }
 async function complete(id,reg,test){
   if(!reg||!test){alert('Both Reg # and Test are required.');return;}
   const r=await fetch('/api/documents/'+id+'/complete',{method:'POST',headers:hdr(),
     body:JSON.stringify({registration_number:reg,test:test})});
   if(!r.ok){alert('Failed: '+(await r.text()));return;}
   refresh();
 }
 async function addTest(){
   const name=document.getElementById('newtest').value.trim(); if(!name)return;
   await fetch('/tests',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name})});
   document.getElementById('newtest').value='';refresh();
 }
 async function delTest(name){
   if(!confirm('Remove "'+name+'" from the shared dropdown?'))return;
   const r=await fetch('/tests?name='+encodeURIComponent(name),{method:'DELETE',headers:hdr()});
   if(!r.ok){alert('Failed (admin password?)');return;} refresh();
 }
 async function dl(id){
   const r=await fetch('/api/documents/'+id+'/file',{headers:hdr()});
   if(!r.ok){alert('Download failed');return;}
   const b=await r.blob();const u=URL.createObjectURL(b);
   const a=document.createElement('a');a.href=u;a.download='document.pdf';a.click();URL.revokeObjectURL(u);
 }
 // Wire up controls (no inline handlers).
 for(const btn of document.querySelectorAll('nav button')) btn.addEventListener('click',()=>show(btn.dataset.view));
 document.getElementById('unlock').addEventListener('click',()=>{sessionStorage.setItem('hub_admin',document.getElementById('admin').value);refresh();});
 document.getElementById('refresh-docs').addEventListener('click',refresh);
 document.getElementById('addtest').addEventListener('click',addTest);
 refresh();
</script>
</body></html>"""


if __name__ == "__main__":
    import uvicorn

    cfg_path = os.environ.get(
        "HUB_CONFIG",
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "data",
                     "hub-config.json"))
    first_run = not os.path.isfile(cfg_path)
    cfg = hubconfig.load(cfg_path)
    if first_run or not cfg["super_admin_password"] or not cfg["limsdocs_path"]:
        print("=" * 70)
        print(" Central Hub - first-run setup")
        if not cfg["super_admin_password"]:
            cfg["super_admin_password"] = input(
                " Super-admin password (gates the Devices page + admin API): ").strip()
        if not cfg["limsdocs_path"]:
            cfg["limsdocs_path"] = input(
                r" limsDocs folder path (e.g. C:\limsDocs): ").strip()
        hubconfig.save(cfg_path, cfg)
    os.makedirs(cfg["limsdocs_path"], exist_ok=True)
    print("=" * 70)
    print(" Virtual Cloud Printer - Central Hub")
    print(" Dashboard  : http://localhost:%d/" % cfg["port"])
    print(" Ingest URL : http://<this-machine-lan-ip>:%d/ingest/%s"
          % (cfg["port"], cfg["ingest_token"]))
    print("   (paste that URL into every client install)")
    print(" limsDocs   :", cfg["limsdocs_path"])
    print(" Forwarding :", "ON" if (cfg["forward_enabled"] and
          cfg["supabase"]["function_url"]) else
          "OFF (set supabase.function_url + ingest_secret in %s)" % cfg_path)
    print("=" * 70)
    uvicorn.run(create_app(cfg), host=cfg["host"], port=cfg["port"])
