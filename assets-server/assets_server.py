"""
assets_server.py — SunAndMoon Dashboard
Assets · Templates · Bot Control
"""

from __future__ import annotations

import ast
import json
import os
import re
from pathlib import Path
from datetime import datetime

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse

# ── paths ─────────────────────────────────────────────────────────────────────
_LOGOS_DIR        = Path("/data/logos")
_BACKGROUNDS_DIR  = Path("/data/backgrounds")
_OUTPUT_DIR       = Path("/data/output")
_ENV_FILE         = Path("/data/env")
_CONFIG_FILE      = Path("/data/bot_config.json")
_LOGO_REG_FILE    = Path("/data/logo_registry.py")
_BG_REG_FILE      = Path("/data/background_registry.py")
_CDN_BASE         = os.getenv("CDN_BASE_URL", "https://sunandmoon.infratudopara.com/slides")

_ALLOWED_EXTS = {".jpg", ".jpeg", ".png", ".webp"}

app = FastAPI(root_path="/assets", docs_url=None, redoc_url=None)


# ── helpers ───────────────────────────────────────────────────────────────────

def _slug(t: str) -> str:
    return re.sub(r"[^a-z0-9_]", "_", t.lower().strip("_"))

def _rjson(p: Path) -> dict:
    try: return json.loads(p.read_text()) if p.exists() else {}
    except: return {}

def _wjson(p: Path, d: dict) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(d, ensure_ascii=False, indent=2))

def _read_env_var(key: str) -> str:
    if not _ENV_FILE.exists(): return ""
    for line in _ENV_FILE.read_text().splitlines():
        if line.startswith(f"{key}="):
            return line.split("=", 1)[1].strip().strip('"')
    return ""

def _mask_token(t: str) -> str:
    if not t or len(t) < 10: return "—"
    return t[:6] + "•" * (len(t) - 10) + t[-4:]

def _file_info(f: Path) -> dict:
    stat = f.stat()
    return {"name": f.name, "size_kb": round(stat.st_size / 1024, 1),
            "modified": datetime.fromtimestamp(stat.st_mtime).strftime("%d/%m %H:%M")}

def _parse_registry(py_file: Path) -> dict:
    """Extrai o dict _REGISTRY de um arquivo .py via AST (sem executar o código)."""
    if not py_file.exists():
        return {}
    text = py_file.read_text()
    m = re.search(r"_REGISTRY\s*(?::\s*dict\[.*?\])?\s*=\s*(\{.*?\})\s*\n_FALLBACK", text, re.DOTALL)
    if not m:
        # fallback: pega o maior bloco { } que aparece após _REGISTRY =
        m = re.search(r"_REGISTRY\s*(?::\s*dict\[.*?\])?\s*=\s*(\{[^}]+\})", text, re.DOTALL)
    if not m:
        return {}
    try:
        return ast.literal_eval(m.group(1))
    except Exception:
        return {}

def _build_asset_view(directory: Path, reg_file: Path) -> dict:
    """Monta visão completa: registry + overrides + arquivos no disco."""
    registry  = _parse_registry(reg_file)
    overrides = _rjson(directory / "overrides.json")

    # arquivos físicos presentes
    disk_files: dict[str, dict] = {}
    if directory.exists():
        for f in directory.iterdir():
            if f.suffix.lower() in _ALLOWED_EXTS:
                disk_files[f.name] = _file_info(f)

    # mescla registry + overrides em entradas unificadas
    merged: dict[str, dict] = {}
    for tag, fname in registry.items():
        merged[tag] = {"tag": tag, "file": fname, "source": "registry",
                       "exists": fname in disk_files,
                       "size_kb": disk_files[fname]["size_kb"] if fname in disk_files else None,
                       "modified": disk_files[fname]["modified"] if fname in disk_files else None}
    for tag, fname in overrides.items():
        if tag in merged:
            # override sobrepõe o registry
            merged[tag].update({"file": fname, "source": "override",
                                 "exists": fname in disk_files,
                                 "size_kb": disk_files[fname]["size_kb"] if fname in disk_files else None,
                                 "modified": disk_files[fname]["modified"] if fname in disk_files else None})
        else:
            merged[tag] = {"tag": tag, "file": fname, "source": "override",
                           "exists": fname in disk_files,
                           "size_kb": disk_files[fname]["size_kb"] if fname in disk_files else None,
                           "modified": disk_files[fname]["modified"] if fname in disk_files else None}

    # arquivos no disco sem nenhuma tag
    tagged_files = {e["file"] for e in merged.values()}
    untagged = [_file_info(directory / n) for n in disk_files if n not in tagged_files
                and not n.endswith("overrides.json")]

    entries = sorted(merged.values(), key=lambda x: x["tag"])
    return {
        "entries": entries,
        "untagged": untagged,
        "stats": {
            "total_tags":    len(entries),
            "registry_tags": sum(1 for e in entries if e["source"] == "registry"),
            "override_tags": sum(1 for e in entries if e["source"] == "override"),
            "missing_files": sum(1 for e in entries if not e["exists"]),
            "untagged_files": len(untagged),
            "disk_files":    len(disk_files),
        },
        "overrides": overrides,
    }


# ── API — assets ──────────────────────────────────────────────────────────────

@app.get("/api/assets")
async def api_assets():
    logos = _build_asset_view(_LOGOS_DIR, _LOGO_REG_FILE)
    bgs   = _build_asset_view(_BACKGROUNDS_DIR, _BG_REG_FILE)
    return JSONResponse({"logos": logos, "backgrounds": bgs})


@app.post("/upload")
async def upload(
    file: UploadFile = File(...),
    asset_type: str  = Form(...),
    tag: str         = Form(...),
    extra_tags: str  = Form(""),
):
    if asset_type not in ("logo", "background"):
        raise HTTPException(400, "asset_type inválido")
    ext = Path(file.filename or "").suffix.lower()
    if ext not in _ALLOWED_EXTS:
        raise HTTPException(400, f"Extensão não suportada: {ext}")
    clean_tag = _slug(tag)
    if not clean_tag:
        raise HTTPException(400, "tag inválida")

    dest_dir = _LOGOS_DIR if asset_type == "logo" else _BACKGROUNDS_DIR
    ovr_path = dest_dir / "overrides.json"
    canonical = f"{'logo' if asset_type == 'logo' else 'bg'}_{clean_tag}{ext}"
    dest_dir.mkdir(parents=True, exist_ok=True)
    (dest_dir / canonical).write_bytes(await file.read())

    overrides = _rjson(ovr_path)
    overrides[clean_tag] = canonical
    for t in (extra_tags or "").split(","):
        t = _slug(t)
        if t: overrides[t] = canonical
    _wjson(ovr_path, overrides)

    return JSONResponse({"ok": True, "file": canonical, "tag": clean_tag,
                         "tags": list(overrides.keys())})


# ── API — templates ───────────────────────────────────────────────────────────

@app.get("/api/templates")
async def api_templates():
    if not _OUTPUT_DIR.exists():
        return JSONResponse({"templates": []})
    items = []
    for d in sorted(_OUTPUT_DIR.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
        if not d.is_dir(): continue
        slides = sorted([f.name for f in d.iterdir() if f.suffix == ".png"])
        if not slides: continue
        items.append({
            "slug": d.name,
            "slides": slides,
            "count": len(slides),
            "modified": datetime.fromtimestamp(d.stat().st_mtime).strftime("%d/%m %H:%M"),
            "urls": [f"{_CDN_BASE}/output/{d.name}/{s}" for s in slides],
        })
    return JSONResponse({"templates": items, "cdn_base": _CDN_BASE})


# ── API — bot config ──────────────────────────────────────────────────────────

@app.get("/api/config")
async def api_config():
    cfg = _rjson(_CONFIG_FILE)
    token_raw = _read_env_var("INSTAGRAM_ACCESS_TOKEN")
    ig_id     = _read_env_var("INSTAGRAM_ACCOUNT_ID")
    channel   = _read_env_var("DISCORD_CHANNEL_ID")
    return JSONResponse({
        "config": cfg,
        "instagram_token_masked": _mask_token(token_raw),
        "instagram_account_id": ig_id,
        "discord_channel_id": channel,
        "cdn_base": _CDN_BASE,
    })


@app.post("/api/config")
async def save_config(body: dict):
    allowed = {"schedule_default_time", "schedule_timezone", "notes"}
    current = _rjson(_CONFIG_FILE)
    for k, v in body.items():
        if k in allowed:
            current[k] = v
    _wjson(_CONFIG_FILE, current)
    return JSONResponse({"ok": True})


# ── UI ────────────────────────────────────────────────────────────────────────

_HTML = r"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
<base href="/assets/">
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>SunAndMoon Dashboard</title>
<style>
:root {
  --navy:       #070d1a;
  --navy-card:  #0d1628;
  --navy-2:     #111e35;
  --border:     #1a2d4a;
  --gold:       #c9a84c;
  --gold-light: #e8c96d;
  --gold-dim:   #7a6228;
  --white:      #e8e6df;
  --muted:      #4e6080;
  --success:    #3ecf8e;
  --danger:     #e05252;
  --font:       'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
}
*, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
html { scroll-behavior: smooth; }
body {
  font-family: var(--font);
  background: var(--navy);
  color: var(--white);
  min-height: 100vh;
  display: flex;
  flex-direction: column;
}

/* ── Topbar ── */
.topbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 0 40px;
  height: 64px;
  background: var(--navy-card);
  border-bottom: 1px solid var(--border);
  position: sticky;
  top: 0;
  z-index: 100;
}
.topbar-brand {
  display: flex;
  align-items: center;
  gap: 12px;
  font-size: 18px;
  font-weight: 700;
  letter-spacing: 0.04em;
  color: var(--white);
}
.topbar-brand span { color: var(--gold); }
.topbar-badge {
  font-size: 10px;
  font-weight: 600;
  background: var(--gold-dim);
  color: var(--gold-light);
  padding: 2px 8px;
  border-radius: 99px;
  letter-spacing: .08em;
  text-transform: uppercase;
}
.nav {
  display: flex;
  gap: 4px;
}
.nav-btn {
  background: transparent;
  border: none;
  color: var(--muted);
  font-size: 13px;
  font-weight: 500;
  padding: 8px 20px;
  border-radius: 8px;
  cursor: pointer;
  transition: all .15s;
  display: flex;
  align-items: center;
  gap: 7px;
  letter-spacing: .02em;
}
.nav-btn:hover { color: var(--white); background: var(--navy-2); }
.nav-btn.active { color: var(--gold); background: rgba(201,168,76,.1); }
.nav-btn .icon { font-size: 15px; }

/* ── Main ── */
.main { flex: 1; padding: 40px; max-width: 1200px; width: 100%; margin: 0 auto; }

/* ── Section ── */
.section { display: none; }
.section.active { display: block; }

.section-title {
  font-size: 22px;
  font-weight: 700;
  color: var(--white);
  margin-bottom: 4px;
}
.section-sub {
  font-size: 13px;
  color: var(--muted);
  margin-bottom: 32px;
}

/* ── Cards ── */
.card {
  background: var(--navy-card);
  border: 1px solid var(--border);
  border-radius: 16px;
  padding: 28px 32px;
  margin-bottom: 20px;
}
.card-title {
  font-size: 11px;
  font-weight: 600;
  color: var(--muted);
  text-transform: uppercase;
  letter-spacing: .1em;
  margin-bottom: 20px;
  display: flex;
  align-items: center;
  gap: 8px;
}
.card-title::after {
  content: '';
  flex: 1;
  height: 1px;
  background: var(--border);
}

/* ── Grid ── */
.grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 20px; }
@media (max-width: 720px) { .grid-2 { grid-template-columns: 1fr; } }

/* ── Upload zone ── */
.dropzone {
  border: 2px dashed var(--border);
  border-radius: 12px;
  padding: 48px 24px;
  text-align: center;
  cursor: pointer;
  transition: border-color .2s, background .2s;
  margin-bottom: 20px;
  position: relative;
}
.dropzone:hover, .dropzone.drag {
  border-color: var(--gold);
  background: rgba(201,168,76,.04);
}
.dropzone input { position: absolute; inset: 0; opacity: 0; cursor: pointer; }
.dz-icon { font-size: 40px; margin-bottom: 12px; }
.dz-label { font-size: 14px; color: var(--muted); }
.dz-label strong { color: var(--gold); }
.dz-name { margin-top: 10px; font-size: 12px; color: var(--gold); font-weight: 600; display: none; }

/* Progress bar */
.progress-wrap { margin: 16px 0; display: none; }
.progress-bar-bg {
  background: var(--navy-2);
  border-radius: 99px;
  height: 6px;
  overflow: hidden;
}
.progress-bar-fill {
  height: 100%;
  background: linear-gradient(90deg, var(--gold-dim), var(--gold));
  border-radius: 99px;
  width: 0%;
  transition: width .1s;
}
.progress-label { font-size: 11px; color: var(--muted); margin-top: 6px; }

/* ── Form fields ── */
.row { display: flex; gap: 14px; margin-bottom: 14px; flex-wrap: wrap; }
.field { flex: 1; min-width: 160px; }
label {
  display: block;
  font-size: 11px;
  color: var(--muted);
  font-weight: 600;
  text-transform: uppercase;
  letter-spacing: .07em;
  margin-bottom: 7px;
}
input[type=text], input[type=time], select, textarea {
  width: 100%;
  background: var(--navy-2);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 10px 14px;
  font-size: 14px;
  color: var(--white);
  outline: none;
  font-family: var(--font);
  transition: border-color .2s;
}
input:focus, select:focus, textarea:focus { border-color: var(--gold); }
textarea { resize: vertical; min-height: 80px; }
select option { background: var(--navy-card); }
.hint { font-size: 11px; color: var(--muted); margin-top: 5px; }

/* ── Buttons ── */
.btn {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  background: linear-gradient(135deg, #a07828, var(--gold));
  color: var(--navy);
  border: none;
  padding: 11px 24px;
  border-radius: 8px;
  font-size: 13px;
  font-weight: 700;
  cursor: pointer;
  letter-spacing: .03em;
  transition: opacity .15s, transform .1s;
}
.btn:hover { opacity: .9; transform: translateY(-1px); }
.btn:active { transform: translateY(0); }
.btn:disabled { opacity: .4; cursor: not-allowed; transform: none; }
.btn-ghost {
  background: transparent;
  border: 1px solid var(--border);
  color: var(--white);
  padding: 9px 20px;
}
.btn-ghost:hover { border-color: var(--gold); color: var(--gold); background: transparent; }

/* ── File table ── */
.file-table { width: 100%; border-collapse: collapse; font-size: 13px; }
.file-table th {
  text-align: left;
  padding: 0 12px 12px;
  font-size: 10px;
  text-transform: uppercase;
  letter-spacing: .1em;
  color: var(--muted);
  font-weight: 600;
  border-bottom: 1px solid var(--border);
}
.file-table td {
  padding: 12px;
  border-bottom: 1px solid rgba(26,45,74,.5);
  color: var(--white);
  vertical-align: middle;
}
.file-table tr:last-child td { border-bottom: none; }
.file-table tr:hover td { background: rgba(255,255,255,.02); }
.badge {
  display: inline-block;
  padding: 2px 8px;
  border-radius: 4px;
  font-size: 10px;
  font-weight: 600;
  letter-spacing: .06em;
}
.badge-gold    { background: rgba(201,168,76,.15); color: var(--gold); }
.badge-gray    { background: rgba(78,96,128,.2);  color: var(--muted); }
.badge-green   { background: rgba(62,207,142,.12); color: var(--success); }
.badge-red     { background: rgba(224,82,82,.15); color: var(--danger); }
.badge-blue    { background: rgba(82,130,224,.15); color: #7eb3f5; }
.filename { font-family: monospace; font-size: 12px; color: var(--white); }
.copy-url {
  background: none;
  border: 1px solid var(--border);
  color: var(--muted);
  padding: 4px 10px;
  border-radius: 5px;
  font-size: 11px;
  cursor: pointer;
  transition: all .15s;
}
.copy-url:hover { border-color: var(--gold); color: var(--gold); }

/* ── Templates grid ── */
.tpl-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(260px, 1fr)); gap: 16px; }
.tpl-card {
  background: var(--navy-2);
  border: 1px solid var(--border);
  border-radius: 12px;
  overflow: hidden;
  transition: border-color .2s, transform .15s;
}
.tpl-card:hover { border-color: var(--gold-dim); transform: translateY(-2px); }
.tpl-thumb {
  width: 100%;
  aspect-ratio: 4/5;
  object-fit: cover;
  display: block;
  background: var(--navy);
}
.tpl-thumb-placeholder {
  width: 100%;
  aspect-ratio: 4/5;
  background: var(--navy);
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 32px;
  color: var(--border);
}
.tpl-info { padding: 14px 16px; }
.tpl-slug { font-size: 11px; font-family: monospace; color: var(--muted); margin-bottom: 6px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.tpl-meta { display: flex; justify-content: space-between; align-items: center; }
.tpl-count { font-size: 12px; color: var(--gold); font-weight: 600; }
.tpl-date { font-size: 11px; color: var(--muted); }
.tpl-urls { padding: 0 16px 14px; display: flex; flex-direction: column; gap: 4px; }
.tpl-url-row { display: flex; align-items: center; gap: 6px; }
.tpl-url-label { font-size: 10px; color: var(--muted); width: 44px; flex-shrink: 0; }
.tpl-url-val { font-size: 10px; font-family: monospace; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; flex: 1; }

/* ── Bot Control ── */
.stat-row { display: flex; gap: 16px; margin-bottom: 20px; flex-wrap: wrap; }
.stat {
  flex: 1;
  min-width: 140px;
  background: var(--navy-2);
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 20px;
}
.stat-label { font-size: 10px; text-transform: uppercase; letter-spacing: .1em; color: var(--muted); margin-bottom: 8px; font-weight: 600; }
.stat-value { font-size: 20px; font-weight: 700; color: var(--white); }
.stat-value.gold { color: var(--gold); }
.stat-value.green { color: var(--success); }

.trigger-row {
  display: flex;
  align-items: center;
  gap: 16px;
  padding: 14px 0;
  border-bottom: 1px solid var(--border);
}
.trigger-row:last-child { border-bottom: none; }
.trigger-emoji { font-size: 24px; width: 36px; text-align: center; }
.trigger-info { flex: 1; }
.trigger-name { font-size: 14px; font-weight: 600; color: var(--white); }
.trigger-desc { font-size: 12px; color: var(--muted); margin-top: 2px; }
.trigger-badge { font-size: 11px; padding: 3px 10px; }

.token-display {
  display: flex;
  align-items: center;
  gap: 12px;
  background: var(--navy-2);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 12px 16px;
  font-family: monospace;
  font-size: 13px;
  color: var(--muted);
}
.token-display .status-dot {
  width: 8px; height: 8px;
  border-radius: 50%;
  background: var(--success);
  flex-shrink: 0;
}
.token-display .status-dot.empty { background: var(--danger); }

/* ── Toast ── */
#toast {
  position: fixed;
  bottom: 28px;
  right: 28px;
  background: var(--success);
  color: var(--navy);
  padding: 14px 22px;
  border-radius: 10px;
  font-weight: 700;
  font-size: 13px;
  display: none;
  z-index: 999;
  box-shadow: 0 8px 32px rgba(0,0,0,.5);
  max-width: 320px;
}
#toast.err { background: var(--danger); color: #fff; }

/* ── CDN badge ── */
.cdn-info {
  display: flex;
  align-items: center;
  gap: 10px;
  background: rgba(201,168,76,.06);
  border: 1px solid var(--gold-dim);
  border-radius: 8px;
  padding: 10px 16px;
  font-size: 12px;
  color: var(--gold);
  margin-bottom: 20px;
}
.cdn-info code { font-family: monospace; background: rgba(0,0,0,.3); padding: 2px 6px; border-radius: 4px; }

.empty-state {
  text-align: center;
  padding: 48px 24px;
  color: var(--muted);
  font-size: 14px;
}
.empty-state .icon { font-size: 40px; margin-bottom: 12px; }
</style>
</head>
<body>

<!-- Topbar -->
<div class="topbar">
  <div class="topbar-brand">
    ☀️🌙 <span>SunAndMoon</span>
    <span class="topbar-badge">Dashboard</span>
  </div>
  <nav class="nav">
    <button class="nav-btn active" onclick="showSection('assets')" id="tab-assets">
      <span class="icon">📤</span> Assets & CDN
    </button>
    <button class="nav-btn" onclick="showSection('templates')" id="tab-templates">
      <span class="icon">🎨</span> Templates
    </button>
    <button class="nav-btn" onclick="showSection('bot')" id="tab-bot">
      <span class="icon">⚙️</span> Bot Control
    </button>
  </nav>
</div>

<div class="main">

<!-- ══════════════════════════ ASSETS ══════════════════════════ -->
<div class="section active" id="sec-assets">
  <div class="section-title">Assets & CDN</div>
  <div class="section-sub">Upload de logos e backgrounds · URLs públicas para a API do Instagram</div>

  <div class="grid-2">
    <!-- Upload -->
    <div class="card">
      <div class="card-title">Upload de asset</div>

      <div class="dropzone" id="dz" ondragover="dz_over(event)" ondragleave="dz_leave()" ondrop="dz_drop(event)">
        <input type="file" id="fileInput" accept=".jpg,.jpeg,.png,.webp" onchange="onFile(this.files[0])">
        <div class="dz-icon">🖼️</div>
        <div class="dz-label">Arraste aqui ou <strong>clique para escolher</strong><br><span style="font-size:11px;opacity:.6">JPG · PNG · WEBP</span></div>
        <div class="dz-name" id="dzName"></div>
      </div>

      <div class="progress-wrap" id="progressWrap">
        <div class="progress-bar-bg"><div class="progress-bar-fill" id="progressFill"></div></div>
        <div class="progress-label" id="progressLabel">Enviando…</div>
      </div>

      <div class="row">
        <div class="field">
          <label>Tipo</label>
          <select id="assetType" onchange="updateHint()">
            <option value="logo">Logo do órgão</option>
            <option value="background">Background (slide 1)</option>
          </select>
        </div>
        <div class="field">
          <label>Tag / Slug</label>
          <input type="text" id="tagInput" placeholder="ex: sefaz_pb">
          <div class="hint" id="tagHint">Ex: <code>sefaz_pb</code>, <code>iss_recife</code>, <code>receita_federal</code></div>
        </div>
      </div>

      <div class="field" id="extraField" style="margin-bottom:16px;display:none">
        <label>Org-tags adicionais <span style="font-weight:400;text-transform:none">(opcional)</span></label>
        <input type="text" id="extraTags" placeholder="iss_porto_alegre, pref_porto_alegre">
        <div class="hint">Outros slugs que compartilham este background (vírgula).</div>
      </div>

      <button class="btn" id="uploadBtn" onclick="doUpload()">Fazer upload</button>
    </div>

    <!-- Stats -->
    <div>
      <div class="card" style="margin-bottom:16px">
        <div class="card-title">Registros ativos — Logos</div>
        <div style="display:flex;gap:20px;flex-wrap:wrap" id="logoStats">
          <div><div class="stat-label" style="font-size:10px;color:var(--muted);margin-bottom:4px">Total tags</div><div style="font-size:26px;font-weight:700;color:var(--gold)" id="logoTotal">—</div></div>
          <div><div class="stat-label" style="font-size:10px;color:var(--muted);margin-bottom:4px">Registry</div><div style="font-size:26px;font-weight:700;color:var(--white)" id="logoReg">—</div></div>
          <div><div class="stat-label" style="font-size:10px;color:var(--muted);margin-bottom:4px">Overrides</div><div style="font-size:26px;font-weight:700;color:#7eb3f5" id="logoOvr">—</div></div>
          <div><div class="stat-label" style="font-size:10px;color:var(--muted);margin-bottom:4px">Sem arquivo</div><div style="font-size:26px;font-weight:700;color:var(--danger)" id="logoMiss">—</div></div>
        </div>
      </div>
      <div class="card">
        <div class="card-title">Registros ativos — Backgrounds</div>
        <div style="display:flex;gap:20px;flex-wrap:wrap">
          <div><div class="stat-label" style="font-size:10px;color:var(--muted);margin-bottom:4px">Total tags</div><div style="font-size:26px;font-weight:700;color:var(--gold)" id="bgTotal">—</div></div>
          <div><div class="stat-label" style="font-size:10px;color:var(--muted);margin-bottom:4px">Registry</div><div style="font-size:26px;font-weight:700;color:var(--white)" id="bgReg">—</div></div>
          <div><div class="stat-label" style="font-size:10px;color:var(--muted);margin-bottom:4px">Overrides</div><div style="font-size:26px;font-weight:700;color:#7eb3f5" id="bgOvr">—</div></div>
          <div><div class="stat-label" style="font-size:10px;color:var(--muted);margin-bottom:4px">Sem arquivo</div><div style="font-size:26px;font-weight:700;color:var(--danger)" id="bgMiss">—</div></div>
        </div>
      </div>
    </div>
  </div>

  <!-- Logos -->
  <div class="card">
    <div class="card-title" style="margin-bottom:16px">
      Logos cadastradas
      <span style="margin-left:8px">
        <button class="btn-ghost btn" onclick="loadAssets()" style="padding:4px 12px;font-size:11px">↻ Atualizar</button>
      </span>
    </div>
    <div style="overflow-x:auto">
      <table class="file-table">
        <thead><tr><th>Tag</th><th>Arquivo</th><th>Fonte</th><th>Tamanho</th><th>Modificado</th><th>Status</th></tr></thead>
        <tbody id="logoTable"><tr><td colspan="6" style="color:var(--muted);padding:20px">Carregando…</td></tr></tbody>
      </table>
    </div>
  </div>

  <!-- Backgrounds -->
  <div class="card">
    <div class="card-title" style="margin-bottom:16px">Backgrounds cadastrados</div>
    <div style="overflow-x:auto">
      <table class="file-table">
        <thead><tr><th>Tag</th><th>Arquivo</th><th>Fonte</th><th>Tamanho</th><th>Modificado</th><th>Status</th></tr></thead>
        <tbody id="bgTable"><tr><td colspan="6" style="color:var(--muted);padding:20px">Carregando…</td></tr></tbody>
      </table>
    </div>
  </div>

  <!-- Não tagueados -->
  <div class="card" id="untaggedCard" style="display:none">
    <div class="card-title" style="margin-bottom:16px">⚠️ Arquivos sem tag</div>
    <div style="overflow-x:auto">
      <table class="file-table">
        <thead><tr><th>Arquivo</th><th>Tipo</th><th>Tamanho</th><th>Modificado</th></tr></thead>
        <tbody id="untaggedTable"></tbody>
      </table>
    </div>
  </div>
</div>


<!-- ══════════════════════════ TEMPLATES ══════════════════════════ -->
<div class="section" id="sec-templates">
  <div class="section-title">Template Manager</div>
  <div class="section-sub">Carrosséis gerados · URLs públicas para a API do Instagram</div>

  <div class="cdn-info" id="cdnInfo">
    🔗 CDN Base: <code id="cdnBase">…</code>
    <button class="copy-url" onclick="copyText(document.getElementById('cdnBase').textContent)">copiar</button>
  </div>

  <div id="tplGrid" class="tpl-grid">
    <div class="empty-state"><div class="icon">⏳</div>Carregando templates…</div>
  </div>
</div>


<!-- ══════════════════════════ BOT CONTROL ══════════════════════════ -->
<div class="section" id="sec-bot">
  <div class="section-title">Bot Control</div>
  <div class="section-sub">Configurações de tokens, triggers e parâmetros do bot</div>

  <!-- Stats -->
  <div class="stat-row">
    <div class="stat">
      <div class="stat-label">Instagram Account</div>
      <div class="stat-value gold" id="statIgId">—</div>
    </div>
    <div class="stat">
      <div class="stat-label">Discord Channel</div>
      <div class="stat-value gold" id="statChannel">—</div>
    </div>
    <div class="stat">
      <div class="stat-label">CDN</div>
      <div class="stat-value green" style="font-size:13px;margin-top:4px" id="statCdn">—</div>
    </div>
  </div>

  <div class="grid-2">
    <!-- Token -->
    <div class="card">
      <div class="card-title">Token Management</div>
      <label style="margin-bottom:8px">Instagram Long-lived Access Token</label>
      <div class="token-display">
        <div class="status-dot" id="tokenDot"></div>
        <span id="tokenMasked" style="flex:1">—</span>
      </div>
      <div class="hint" style="margin-top:10px">
        Para atualizar o token, edite <code>INSTAGRAM_ACCESS_TOKEN</code> no <code>.env</code> e reinicie o daemon.
      </div>
    </div>

    <!-- Schedule -->
    <div class="card">
      <div class="card-title">Agendamento padrão</div>
      <div class="row">
        <div class="field">
          <label>Horário padrão</label>
          <input type="time" id="cfgTime" value="10:00">
        </div>
        <div class="field">
          <label>Timezone</label>
          <select id="cfgTz">
            <option value="America/Sao_Paulo">São Paulo (BRT)</option>
            <option value="America/Manaus">Manaus (AMT)</option>
            <option value="America/Belem">Belém (BRT)</option>
            <option value="UTC">UTC</option>
          </select>
        </div>
      </div>
      <div class="field" style="margin-bottom:16px">
        <label>Notas internas</label>
        <textarea id="cfgNotes" placeholder="Observações sobre a operação…"></textarea>
      </div>
      <button class="btn" onclick="saveConfig()">Salvar configuração</button>
    </div>
  </div>

  <!-- Triggers -->
  <div class="card">
    <div class="card-title">Triggers de reação (Discord)</div>
    <div class="trigger-row">
      <div class="trigger-emoji">✅</div>
      <div class="trigger-info">
        <div class="trigger-name">Publicar agora</div>
        <div class="trigger-desc">Envia os slides para o Instagram imediatamente via Graph API</div>
      </div>
      <span class="badge badge-gold trigger-badge">ATIVO</span>
    </div>
    <div class="trigger-row">
      <div class="trigger-emoji">❗</div>
      <div class="trigger-info">
        <div class="trigger-name">Agendar</div>
        <div class="trigger-desc">Bot solicita data/hora · Publica via container agendado na Meta</div>
      </div>
      <span class="badge badge-gold trigger-badge">ATIVO</span>
    </div>
    <div class="trigger-row">
      <div class="trigger-emoji">❌</div>
      <div class="trigger-info">
        <div class="trigger-name">Refazer</div>
        <div class="trigger-desc">Menu de correções: headline · card · documento · background · CTA · visual · logo</div>
      </div>
      <span class="badge badge-gold trigger-badge">ATIVO</span>
    </div>
  </div>

</div>

</div><!-- /main -->

<div id="toast"></div>

<script>
// ── Navigation ─────────────────────────────────────────────────
function showSection(id) {
  document.querySelectorAll('.section').forEach(s => s.classList.remove('active'));
  document.querySelectorAll('.nav-btn').forEach(b => b.classList.remove('active'));
  document.getElementById('sec-' + id).classList.add('active');
  document.getElementById('tab-' + id).classList.add('active');
  if (id === 'assets') loadAssets();
  if (id === 'templates') loadTemplates();
  if (id === 'bot') loadConfig();
}

// ── Drop zone ──────────────────────────────────────────────────
const dz = document.getElementById('dz');
function dz_over(e) { e.preventDefault(); dz.classList.add('drag'); }
function dz_leave() { dz.classList.remove('drag'); }
function dz_drop(e) { e.preventDefault(); dz.classList.remove('drag'); if (e.dataTransfer.files[0]) onFile(e.dataTransfer.files[0]); }

function onFile(f) {
  document.getElementById('dzName').style.display = 'block';
  document.getElementById('dzName').textContent = f.name;
  const stem = f.name.replace(/\.[^.]+$/, '').toLowerCase();
  if (stem.startsWith('logo_')) { document.getElementById('assetType').value = 'logo'; document.getElementById('tagInput').value = stem.slice(5); }
  else if (stem.startsWith('bg_')) { document.getElementById('assetType').value = 'background'; document.getElementById('tagInput').value = stem.slice(3); }
  else { document.getElementById('tagInput').value = stem.replace(/[^a-z0-9_]/g,'_'); }
  updateHint();
}

function updateHint() {
  const t = document.getElementById('assetType').value;
  document.getElementById('extraField').style.display = t === 'background' ? 'block' : 'none';
  document.getElementById('tagHint').innerHTML = t === 'logo'
    ? 'Ex: <code>sefaz_pb</code>, <code>iss_recife</code>, <code>receita_federal</code>'
    : 'Chave do arquivo: <code>pb</code>, <code>recife</code> (sem prefixo bg_)';
}

// ── Upload ─────────────────────────────────────────────────────
async function doUpload() {
  const fi = document.getElementById('fileInput');
  const btn = document.getElementById('uploadBtn');
  const tag = document.getElementById('tagInput').value.trim();
  if (!fi.files[0]) { toast('Escolha um arquivo primeiro.', true); return; }
  if (!tag) { toast('Informe o slug/tag.', true); return; }
  btn.disabled = true;

  const fd = new FormData();
  fd.append('file', fi.files[0]);
  fd.append('asset_type', document.getElementById('assetType').value);
  fd.append('tag', tag);
  fd.append('extra_tags', document.getElementById('extraTags').value || '');

  // progress via XHR
  const wrap = document.getElementById('progressWrap');
  const fill = document.getElementById('progressFill');
  const lbl  = document.getElementById('progressLabel');
  wrap.style.display = 'block'; fill.style.width = '0%';

  await new Promise((resolve) => {
    const xhr = new XMLHttpRequest();
    xhr.open('POST', 'upload');
    xhr.upload.onprogress = e => {
      if (e.lengthComputable) {
        const pct = Math.round(e.loaded / e.total * 100);
        fill.style.width = pct + '%';
        lbl.textContent = `Enviando… ${pct}%`;
      }
    };
    xhr.onload = () => {
      fill.style.width = '100%';
      lbl.textContent = 'Concluído';
      setTimeout(() => { wrap.style.display = 'none'; }, 1200);
      try {
        const j = JSON.parse(xhr.responseText);
        if (xhr.status === 200 && j.ok) {
          toast(`✅ ${j.file} salvo · tags: ${j.tags.join(', ')}`);
          fi.value = ''; document.getElementById('dzName').style.display = 'none';
          document.getElementById('tagInput').value = '';
          loadAssets();
        } else { toast(j.detail || 'Erro no upload.', true); }
      } catch { toast('Erro inesperado.', true); }
      btn.disabled = false;
      resolve();
    };
    xhr.onerror = () => { toast('Falha de rede.', true); btn.disabled = false; resolve(); };
    xhr.send(fd);
  });
}

// ── Assets ────────────────────────────────────────────────────
async function loadAssets() {
  const j = await fetch('api/assets').then(r => r.json()).catch(() => null);
  if (!j) return;

  // Stats logos
  const ls = j.logos.stats;
  document.getElementById('logoTotal').textContent = ls.total_tags;
  document.getElementById('logoReg').textContent   = ls.registry_tags;
  document.getElementById('logoOvr').textContent   = ls.override_tags;
  document.getElementById('logoMiss').textContent  = ls.missing_files;

  // Stats backgrounds
  const bs = j.backgrounds.stats;
  document.getElementById('bgTotal').textContent = bs.total_tags;
  document.getElementById('bgReg').textContent   = bs.registry_tags;
  document.getElementById('bgOvr').textContent   = bs.override_tags;
  document.getElementById('bgMiss').textContent  = bs.missing_files;

  renderEntryTable('logoTable', j.logos.entries);
  renderEntryTable('bgTable',   j.backgrounds.entries);

  // Não tagueados
  const untagged = [...(j.logos.untagged||[]).map(f=>({...f,tipo:'logo'})),
                    ...(j.backgrounds.untagged||[]).map(f=>({...f,tipo:'background'}))];
  const uc = document.getElementById('untaggedCard');
  if (untagged.length) {
    uc.style.display = 'block';
    document.getElementById('untaggedTable').innerHTML = untagged.map(f => `
      <tr>
        <td class="filename">${f.name}</td>
        <td><span class="badge badge-gray">${f.tipo}</span></td>
        <td style="color:var(--muted)">${f.size_kb} KB</td>
        <td style="color:var(--muted)">${f.modified}</td>
      </tr>`).join('');
  } else { uc.style.display = 'none'; }
}

function renderEntryTable(id, entries) {
  const tb = document.getElementById(id);
  if (!entries.length) {
    tb.innerHTML = '<tr><td colspan="6"><div class="empty-state"><div class="icon">📂</div>Nenhum registro.</div></td></tr>';
    return;
  }
  tb.innerHTML = entries.map(e => `
    <tr>
      <td><code style="font-size:12px;color:var(--gold)">${e.tag}</code></td>
      <td class="filename">${e.file}</td>
      <td>${e.source === 'override'
        ? '<span class="badge badge-blue">override</span>'
        : '<span class="badge badge-gray">registry</span>'}</td>
      <td style="color:var(--muted)">${e.size_kb != null ? e.size_kb + ' KB' : '—'}</td>
      <td style="color:var(--muted)">${e.modified || '—'}</td>
      <td>${e.exists
        ? '<span class="badge badge-green">✓ ok</span>'
        : '<span class="badge badge-red">✗ faltando</span>'}</td>
    </tr>`).join('');
}

// ── Templates ──────────────────────────────────────────────────
async function loadTemplates() {
  const j = await fetch('api/templates').then(r => r.json()).catch(() => null);
  if (!j) return;
  document.getElementById('cdnBase').textContent = j.cdn_base;
  const grid = document.getElementById('tplGrid');
  if (!j.templates.length) {
    grid.innerHTML = '<div class="empty-state" style="grid-column:1/-1"><div class="icon">🎨</div>Nenhum carrossel gerado ainda.</div>';
    return;
  }
  grid.innerHTML = j.templates.map(t => `
    <div class="tpl-card">
      ${t.urls[0]
        ? `<img class="tpl-thumb" src="${t.urls[0]}" loading="lazy" onerror="this.style.display='none';this.nextElementSibling.style.display='flex'">`
        : ''}
      <div class="tpl-thumb-placeholder" ${t.urls[0] ? 'style="display:none"' : ''}>🖼️</div>
      <div class="tpl-info">
        <div class="tpl-slug" title="${t.slug}">${t.slug}</div>
        <div class="tpl-meta">
          <span class="tpl-count">${t.count} slide${t.count > 1 ? 's' : ''}</span>
          <span class="tpl-date">${t.modified}</span>
        </div>
      </div>
      <div class="tpl-urls">
        ${t.urls.map((u, i) => `
          <div class="tpl-url-row">
            <span class="tpl-url-label">slide ${i+1}</span>
            <span class="tpl-url-val" title="${u}">${u}</span>
            <button class="copy-url" onclick="copyText('${u}')">↗</button>
          </div>`).join('')}
      </div>
    </div>`).join('');
}

// ── Bot Config ─────────────────────────────────────────────────
async function loadConfig() {
  const j = await fetch('api/config').then(r => r.json()).catch(() => null);
  if (!j) return;
  document.getElementById('statIgId').textContent  = j.instagram_account_id || '—';
  document.getElementById('statChannel').textContent = j.discord_channel_id  || '—';
  document.getElementById('statCdn').textContent    = j.cdn_base || '—';
  const masked = j.instagram_token_masked || '—';
  document.getElementById('tokenMasked').textContent = masked;
  const dot = document.getElementById('tokenDot');
  dot.className = 'status-dot' + (masked === '—' ? ' empty' : '');
  const cfg = j.config || {};
  if (cfg.schedule_default_time) document.getElementById('cfgTime').value = cfg.schedule_default_time;
  if (cfg.schedule_timezone) document.getElementById('cfgTz').value = cfg.schedule_timezone;
  if (cfg.notes) document.getElementById('cfgNotes').value = cfg.notes;
}

async function saveConfig() {
  const body = {
    schedule_default_time: document.getElementById('cfgTime').value,
    schedule_timezone:     document.getElementById('cfgTz').value,
    notes:                 document.getElementById('cfgNotes').value,
  };
  const r = await fetch('api/config', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(body),
  });
  if (r.ok) toast('✅ Configuração salva!');
  else toast('Erro ao salvar.', true);
}

// ── Utils ──────────────────────────────────────────────────────
function copyText(t) {
  navigator.clipboard.writeText(t).then(() => toast('URL copiada!'));
}

function toast(msg, err) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.className = err ? 'err' : '';
  el.style.display = 'block';
  clearTimeout(el._t);
  el._t = setTimeout(() => el.style.display = 'none', 3500);
}

// Init
loadAssets();
</script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
@app.get("", response_class=HTMLResponse)
async def ui() -> HTMLResponse:
    return HTMLResponse(_HTML)
