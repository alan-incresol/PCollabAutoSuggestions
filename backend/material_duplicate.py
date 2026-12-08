import os
import sys
import time
from pathlib import Path

from dotenv import load_dotenv
from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from google import genai
from google.genai import types
from pydantic import BaseModel, Field
from pymongo import MongoClient

# override=True: reloaded workers inherit the old environment, so .env must win to pick up changes
load_dotenv(Path(__file__).with_name(".env"), override=True)

# Same lexical + vector + RRF retrieval as hybrid-backend. This process is the duplicate
# service only, so putting that folder first on the path does not clash with backend/config.py.
_HYBRID_ROOT = Path(__file__).resolve().parents[1] / "hybrid-backend"
if str(_HYBRID_ROOT) not in sys.path:
    sys.path.insert(0, str(_HYBRID_ROOT))

from entities import EntitySpec
from normalize import normalize_query
from retrieve import collect_strings, retrieve

client = MongoClient(os.environ["MONGO_URI1"], serverSelectionTimeoutMS=10000)
collection = client[os.environ["MONGO_DB1"]][os.environ["COLLECTION"]]
FIELD = os.environ["FIELD"]
MATERIAL_FIELD = os.environ["MATERIAL_FIELD"]
VECTOR_SEARCH_INDEX = os.environ["VECTOR_SEARCH_INDEX"]
LUCENE_SEARCH_INDEX = os.environ.get("LUCENE_SEARCH_INDEX", "material-master")
LEXICAL_LIMIT = int(os.environ.get("LEXICAL_LIMIT", "20"))
VECTOR_LIMIT = int(os.environ.get("VECTOR_LIMIT", "20"))
VECTOR_NUM_CANDIDATES = int(os.environ.get("VECTOR_NUM_CANDIDATES", "200"))
HYBRID_RESULT_LIMIT = int(os.environ.get("HYBRID_RESULT_LIMIT", "15"))
_LEXICAL_PLAN: tuple[float, tuple[str, tuple[tuple[str, bool], ...]]] | None = None
gemini = genai.Client(api_key=os.environ["API_KEY"])
LLM_MODEL = os.environ["LLM_MODEL"]

router = APIRouter()

# fixed rules -> Gemini system instruction; each request only sends the new description and the numbered list
DUPLICATE_RULES = """You are a material master data expert. Decide whether a NEW material description is a duplicate
of EXISTING material descriptions in an ERP material master.

A DUPLICATE is the SAME material: the same item type with identical specifications, only written differently.

These differences do NOT make it a different material:
- Abbreviation vs full form: SS = Stainless Steel, MS = Mild Steel, Hex = Hexagonal, AC = Air Conditioner,
  Assy = Assembly, Dia = Diameter, Thk = Thick / Thickness.
- Synonyms for the same item: Ruler = Rule, Multimeter = Multi Meter, Screwdriver = Screw Driver.
- Upper/lower case, spacing, punctuation, hyphens, brackets, word order, spelling mistakes, and text that is only
  joined or split differently (DELTA4WAY = DELTA 4WAY, PCB(F)SM112 = PCB (F) SM112, NONMAG = NON MAG).
- The same value in another unit: 30cm = 300mm, 0.5 Mtr = 500mm, 1 m = 1000mm, 2 inch = 50.8mm, 1 ft = 304.8mm.
- Words that add no specification: Make, Brand, Model No., M.No., P/N, Type, a repeated brand name,
  and unit-of-measure tags such as (PC), (NOS), (NO).

These differences DO make it a different material (NOT a duplicate):
- Any different specification number: size, length, diameter, thickness, capacity (1.0 vs 1.5 Ton), voltage,
  power, rating, pack quantity.
- Different grade or material: SS304 vs SS316, SSA2 vs SSA4, MS vs SS, Brass vs Copper, PVC vs MS.
- Different model, part or drawing number, even by one character: E5061B vs N5061B, WSD-81 vs WT-1014.
- Different version or finish: (M) vs (P) vs (F), Rev A vs Rev B, plated vs plain (SILVER PTD), ENAMELED, coated.
- Extra or missing specification words: WITH DUAL INVERTER, with wheels, 3 Star, docking station, set or kit vs single.
- Negation: with vs without / no / non.
- Different product type: Window AC vs Split AC, Clamp Meter vs Multimeter.
- If the NEW description is missing a specification that the existing one has (size, material, grade, model,
  rating), the match cannot be confirmed, so it is NOT a duplicate (list it as possible).

Answer with the numbers of the EXISTING list only:
- duplicate = true if at least one existing description is a duplicate; matches = the numbers of ALL duplicates,
  nothing else.
- duplicate = false otherwise; matches = the numbers of POSSIBLE duplicates (the same item type where one or two
  specifications differ or cannot be confirmed), most similar first. Leave out unrelated items; [] if none."""


class Verdict(BaseModel):
    duplicate: bool
    matches: list[int]  # numbers from the list above (not retyped text, so nothing can be invented)


def check_duplicates(query, hits):
    """Gemini decides: duplicate true -> only the matched descriptions, false -> only the possible ones."""
    numbered = "\n".join(f"{i}. {h['discription']}" for i, h in enumerate(hits, 1))
    response = gemini.models.generate_content(
        model=LLM_MODEL,
        contents=f"NEW: {query}\n\nEXISTING (most similar first):\n{numbered}",
        config=types.GenerateContentConfig(
            system_instruction=DUPLICATE_RULES,
            response_mime_type="application/json",
            response_schema=Verdict,
            temperature=0,
        ),
    )
    verdict = response.parsed
    usage = response.usage_metadata
    token_count = {
        "token_details": {
            "total_token_count": usage.total_token_count or 0,  # 0 when Gemini sends no count
            "prompt_token_count": usage.prompt_token_count or 0,
            "candidates_token_count": usage.candidates_token_count or 0,
        }
    }
    return {
        "isDuplicate": verdict.duplicate,
        "results": [hits[i - 1] for i in dict.fromkeys(verdict.matches) if 1 <= i <= len(hits)],
        "token_count": token_count
    }


class SearchRequest(BaseModel):
    org_id: str
    search_text: str = Field(min_length=2)


def _field_text(doc: dict, path: str) -> str:
    values = collect_strings(doc, path.split("."))
    unique: list[str] = []
    seen: set[str] = set()
    for value in values:
        key = value.lower()
        if key not in seen:
            seen.add(key)
            unique.append(value)
    return " · ".join(unique)


def _nested_field(fields: dict, path: str):
    node = fields
    parts = path.split(".")
    for index, part in enumerate(parts):
        if not isinstance(node, dict):
            return None
        node = node.get(part)
        if node is None:
            return None
        if index < len(parts) - 1 and isinstance(node, dict) and node.get("type") == "document":
            node = node.get("fields") or {}
    return node


def _field_types(field_def) -> set[str]:
    if isinstance(field_def, list):
        return {item.get("type") for item in field_def if isinstance(item, dict)}
    if isinstance(field_def, dict) and field_def.get("type"):
        return {field_def["type"]}
    return set()


def _lexical_plan() -> tuple[str, tuple[tuple[str, bool], ...]]:
    """Match hybrid material search to this collection's Atlas Search mapping.

    The duplicate cluster stores orgId as a token (queried with equals) and
    autocompletes only the description. The demo index uses a keyword string
    orgId and also autocompletes the material code. Query only mapped paths so
    one missing field does not drop the whole lexical leg.
    """
    global _LEXICAL_PLAN
    now = time.monotonic()
    if _LEXICAL_PLAN is not None and now - _LEXICAL_PLAN[0] < 30:
        return _LEXICAL_PLAN[1]
    fields: dict = {}
    try:
        indexes = list(collection.list_search_indexes())
        match = next((index for index in indexes if index.get("name") == LUCENE_SEARCH_INDEX), None)
        definition = (match or {}).get("latestDefinition") or (match or {}).get("definition") or {}
        fields = (definition.get("mappings") or {}).get("fields") or {}
    except Exception as exc:
        print(f"[materials/search] could not read {LUCENE_SEARCH_INDEX}: {exc}", flush=True)
    org_filter = "equals" if "token" in _field_types(_nested_field(fields, "orgId")) else "text"
    paths: list[tuple[str, bool]] = []
    if "autocomplete" in _field_types(_nested_field(fields, FIELD)):
        paths.append((FIELD, True))
    if "autocomplete" in _field_types(_nested_field(fields, MATERIAL_FIELD)):
        paths.append((MATERIAL_FIELD, False))
    if not paths:
        paths.append((FIELD, True))
    plan = (org_filter, tuple(paths))
    _LEXICAL_PLAN = (now, plan)
    return plan


def _material_spec(lexical_paths: tuple[tuple[str, bool], ...]) -> EntitySpec:
    return EntitySpec(
        id="material",
        label="Material",
        collection=os.environ["COLLECTION"],
        lucene_index=LUCENE_SEARCH_INDEX,
        vector_index=VECTOR_SEARCH_INDEX,
        requires_org_opu_id=False,
        vector_paths=(FIELD,),
        lexical_paths=lexical_paths,
        label_path=FIELD,
        detail_paths=(
            ("Material", MATERIAL_FIELD),
            ("HSN", "materialData.materialDetails.hsn"),
        ),
        projection={
            MATERIAL_FIELD: 1,
            "orgId": 1,
            FIELD: 1,
            "materialData.materialDetails.hsn": 1,
        },
    )


@router.post("/materials/search")
def search_materials(request: SearchRequest):
    org_id, search_text = request.org_id, request.search_text
    # 1. Same hybrid retrieval as hybrid-backend /match for materials:
    #    Lucene autocomplete on the mapped description (and material code, when the
    #    index has it), Voyage vector search on the description, then reciprocal rank
    #    fusion. Gemini judges that shortlist.
    vector_query = normalize_query(search_text, "material") or search_text
    org_filter, lexical_paths = _lexical_plan()
    candidates, _, _, errors, timing = retrieve(
        collection,
        _material_spec(lexical_paths),
        search_text,
        vector_query,
        org_id,
        "",
        LEXICAL_LIMIT,
        VECTOR_LIMIT,
        VECTOR_NUM_CANDIDATES,
        HYBRID_RESULT_LIMIT,
        HYBRID_RESULT_LIMIT,
        org_filter,
    )
    print(
        f"[materials/search] vector_query={vector_query!r} candidates={len(candidates)} "
        f"timing_ms={timing} errors={errors}",
        flush=True,
    )
    lexical_failed = any(error["source"] == "lexical" for error in errors)
    vector_failed = any(error["source"] != "lexical" for error in errors)
    if not candidates and lexical_failed and vector_failed:
        detail = "; ".join(f"{error['source']}: {error['message']}" for error in errors)
        raise HTTPException(status_code=502, detail=detail)
    hits = [
        {
            "material": _field_text(item["doc"], MATERIAL_FIELD),
            "discription": _field_text(item["doc"], FIELD),
        }
        for item in candidates
    ]
    # 2. Gemini: duplicate true/false + matched (true) or possible (false) descriptions
    response = check_duplicates(search_text, hits) if hits else {"isDuplicate": False, "results": []}
    token_count = response.pop("token_count", None)  # not there when no hits (Gemini not called)
    if token_count:
        print(token_count)
    return response


SEARCH_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Material Duplicate Check</title>
<style>
  :root {
    --bg:#f4f6fa; --surface:#ffffff; --surface-2:#f8f9fc; --text:#111827; --muted:#6b7280; --faint:#9ca3af;
    --border:#e5e7eb; --accent:#2563eb; --accent-2:#1d4ed8; --accent-soft:#eaf1ff; --ring:rgba(37,99,235,.18);
    --dup:#b42318; --dup-bg:#fef3f2; --dup-line:#fecdca;
    --pot:#b54708; --pot-bg:#fffaeb; --pot-line:#fedf89;
    --ok:#067647;  --ok-bg:#ecfdf3;  --ok-line:#abefc6;
    --shadow:0 1px 2px rgba(16,24,40,.05), 0 8px 24px rgba(16,24,40,.06);
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --bg:#0d1117; --surface:#161b22; --surface-2:#1c222b; --text:#e6edf3; --muted:#9aa4b2; --faint:#6e7681;
      --border:#2a313c; --accent:#5b9cff; --accent-2:#79adff; --accent-soft:#1a2a44; --ring:rgba(91,156,255,.25);
      --dup:#ff8a80; --dup-bg:#2a1615; --dup-line:#5c2320;
      --pot:#f5c26b; --pot-bg:#2a2112; --pot-line:#5a4417;
      --ok:#6fdc9c;  --ok-bg:#12261b;  --ok-line:#1f4d33;
      --shadow:0 1px 2px rgba(0,0,0,.3), 0 8px 24px rgba(0,0,0,.25);
    }
  }
  * { box-sizing:border-box; }
  html, body { height:100%; overflow:hidden; }   /* main page never scrolls, only the result list */
  body { margin:0; font:15px/1.5 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; background:var(--bg);
         color:var(--text); display:flex; flex-direction:column; }

  /* top bar */
  .topbar { flex:none; display:flex; align-items:center; gap:12px; padding:14px 24px; background:var(--surface);
            border-bottom:1px solid var(--border); }
  .logo { width:34px; height:34px; border-radius:9px; display:grid; place-items:center; color:#fff;
          background:linear-gradient(135deg, var(--accent), #7c3aed); }
  .topbar h1 { font-size:1.05rem; margin:0; line-height:1.2; }
  .topbar p { margin:0; font-size:.8rem; color:var(--muted); }

  /* two columns: form left, results right */
  main { flex:1; min-height:0; width:100%; max-width:1280px; margin:0 auto; padding:24px; display:grid;
         grid-template-columns:minmax(300px, 380px) 1fr; gap:24px; }
  .card { background:var(--surface); border:1px solid var(--border); border-radius:14px; box-shadow:var(--shadow); }
  .panel { padding:22px; align-self:start; min-width:0; max-height:100%; overflow-y:auto; }
  .panel h2 { font-size:1rem; margin:0 0 4px; }
  .hint { font-size:.82rem; color:var(--muted); margin:0; }
  label { display:block; font-size:.8rem; font-weight:600; color:var(--muted); margin:16px 0 6px; }
  input { width:100%; padding:11px 13px; font:inherit; color:var(--text); background:var(--surface-2);
          border:1px solid var(--border); border-radius:10px; outline:none; transition:border-color .15s, box-shadow .15s; }
  input::placeholder { color:var(--faint); }
  input:focus { border-color:var(--accent); box-shadow:0 0 0 4px var(--ring); background:var(--surface); }
  button { width:100%; margin-top:18px; padding:12px 20px; font:inherit; font-weight:600; color:#fff; border:none;
           border-radius:10px; background:var(--accent); cursor:pointer; display:flex; align-items:center;
           justify-content:center; gap:8px; transition:background .15s, transform .05s; }
  button:hover { background:var(--accent-2); }
  button:active { transform:translateY(1px); }
  button:disabled { opacity:.75; cursor:progress; }
  .spinner { width:16px; height:16px; border:2px solid rgba(255,255,255,.45); border-top-color:#fff; border-radius:50%;
             animation:spin .7s linear infinite; display:none; }
  button:disabled .spinner { display:block; }
  @keyframes spin { to { transform:rotate(360deg); } }
  .status { min-height:1.3em; margin-top:10px; font-size:.82rem; color:var(--dup); }

  /* results */
  .results { min-height:0; min-width:0; display:flex; flex-direction:column; overflow:hidden; }
  .results-head { display:flex; align-items:center; justify-content:space-between; padding:16px 20px;
                  border-bottom:1px solid var(--border); }
  .results-head h2 { font-size:1rem; margin:0; }
  .count { font-size:.8rem; color:var(--muted); }
  .verdict { display:flex; gap:12px; align-items:flex-start; margin:16px 20px 4px; padding:14px 16px;
             border:1px solid; border-radius:12px; }
  .verdict[hidden] { display:none; }
  .verdict svg { flex:none; margin-top:2px; }
  .verdict strong { display:block; font-size:.95rem; }
  .verdict span { font-size:.85rem; opacity:.9; }
  .verdict.dup { color:var(--dup); background:var(--dup-bg); border-color:var(--dup-line); }
  .verdict.pot { color:var(--pot); background:var(--pot-bg); border-color:var(--pot-line); }
  .verdict.ok  { color:var(--ok);  background:var(--ok-bg);  border-color:var(--ok-line); }
  .list-head { display:grid; grid-template-columns:2rem 9rem 1fr; gap:14px; padding:12px 20px 8px; font-size:.7rem;
               font-weight:700; letter-spacing:.06em; text-transform:uppercase; color:var(--faint); }
  .rows { flex:1; min-height:0; overflow-y:auto; overscroll-behavior:contain; padding:0 12px 12px; }
  .row { display:grid; grid-template-columns:2rem 9rem 1fr; gap:14px; align-items:center; padding:11px 8px;
         border-radius:10px; }
  .row + .row { border-top:1px solid var(--border); }
  .row:hover { background:var(--surface-2); }
  .num { color:var(--faint); font-size:.8rem; text-align:right; font-variant-numeric:tabular-nums; }
  .code { justify-self:start; font:600 .8rem/1 ui-monospace, SFMono-Regular, Consolas, monospace; color:var(--accent);
          background:var(--accent-soft); padding:5px 8px; border-radius:6px; white-space:nowrap; }
  .desc { overflow-wrap:anywhere; }
  mark { background:none; color:inherit; font-weight:700; text-decoration:underline; text-decoration-color:var(--accent);
         text-decoration-thickness:2px; text-underline-offset:3px; }
  .empty { height:100%; min-height:200px; display:grid; place-content:center; justify-items:center; gap:6px;
           text-align:center; color:var(--muted); padding:24px; }
  .empty svg { color:var(--faint); margin-bottom:6px; }
  .empty strong { color:var(--text); }
  .skeleton { height:44px; margin:8px; border-radius:10px;
              background:linear-gradient(90deg, var(--surface-2) 25%, var(--border) 50%, var(--surface-2) 75%);
              background-size:200% 100%; animation:shimmer 1.2s infinite; }
  @keyframes shimmer { to { background-position:-200% 0; } }

  @media (max-width: 760px) {                     /* phone: form on top, results below (last, so it wins) */
    html, body { height:auto; overflow:auto; }    /* small screens: the page scrolls normally */
    body { display:block; }
    .topbar { padding:12px 16px; }
    main { display:flex; flex-direction:column; padding:12px; gap:12px; }
    .panel { padding:16px; max-height:none; }
    .results, .rows { overflow:visible; }
    .panel .hint { display:none; }
    .list-head, .row { grid-template-columns:7rem 1fr; }
    .num, .list-head .n { display:none; }
  }
</style>
</head>
<body>
<header class="topbar">
  <div class="logo" aria-hidden="true">
    <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4"
         stroke-linecap="round" stroke-linejoin="round"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>
  </div>
  <div>
    <h1>Material Duplicate Check</h1>
    <p>Find existing materials before creating a new one</p>
  </div>
</header>
<main>
  <aside class="card panel">
    <h2>Check a material</h2>
    <p class="hint">Type a material description.</p>
    <form id="form">
      <label for="org">Org ID</label>
      <input id="org" placeholder="e4554eb7-9d14-4aef-be89-f67036dad827" autocomplete="off" spellcheck="false">
      <label for="q">Material description</label>
      <input id="q" placeholder="e.g. LG Split AC 1.5 Ton" autocomplete="off">
      <button id="btn" type="submit"><span class="spinner" aria-hidden="true"></span><span id="btn-text">Check for duplicates</span></button>
    </form>
    <div class="status" id="status" role="alert"></div>
  </aside>
  <section class="card results" aria-live="polite">
    <div class="results-head"><h2>Results</h2><span class="count" id="count"></span></div>
    <div class="verdict" id="verdict" hidden></div>
    <div class="list-head"><span class="n">#</span><span>Material code</span><span>Description</span></div>
    <div class="rows" id="rows"></div>
  </section>
</main>
<script>
const [org, q, btn, btnText, rows, statusEl, verdict, count] =
  ["org", "q", "btn", "btn-text", "rows", "status", "verdict", "count"].map(id => document.getElementById(id));

const ICONS = {
  dup: '<path d="M12 9v4"/><path d="M12 17h.01"/><path d="M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0Z"/>',
  pot: '<circle cx="12" cy="12" r="10"/><path d="M12 8v4"/><path d="M12 16h.01"/>',
  ok: '<circle cx="12" cy="12" r="10"/><path d="m9 12 2 2 4-4"/>',
  search: '<circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/>',
};
const icon = (name, size = 20) => `<svg width="${size}" height="${size}" viewBox="0 0 24 24" fill="none"
  stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${ICONS[name]}</svg>`;

// Org ID stays placeholder text. A ?org_id= link can still fill the box.
try {
  const fromLink = new URLSearchParams(location.search).get("org_id");
  if (fromLink) org.value = fromLink;
} catch (e) {}

function highlight(text, query) {
  const frag = document.createDocumentFragment();
  const words = query.trim().split(/\\s+/).filter(w => w.length > 1)
                     .map(w => w.replace(/[.*+?^${}()|[\\]\\\\]/g, "\\\\$&"));
  if (!words.length) { frag.append(text); return frag; }
  const re = new RegExp("(" + words.join("|") + ")", "ig");
  text.split(re).forEach((part, i) => {
    if (i % 2) { const m = document.createElement("mark"); m.textContent = part; frag.append(m); }
    else frag.append(part);
  });
  return frag;
}

// icon + title + text (text set with textContent, never as HTML)
function showEmpty(title, text, name = "search") {
  rows.innerHTML = `<div class="empty">${icon(name, 34)}<strong></strong><span></span></div>`;
  rows.querySelector("strong").textContent = title;
  rows.querySelector("span").textContent = text;
}

// Gemini verdict: duplicate (matched list) / not duplicate with possible matches / not duplicate
function showVerdict(data) {
  const n = data.results.length;
  const [cls, title, text] = data.isDuplicate
    ? ["dup", "Duplicate found", `${n} existing material${n > 1 ? "s match" : " matches"} this description. Use the existing code instead of creating a new one.`]
    : n ? ["pot", "No exact duplicate", `${n} similar material${n > 1 ? "s differ" : " differs"} in a specification. Review before creating.`]
        : ["ok", "No duplicate", "No similar material exists. Safe to create."];
  verdict.className = "verdict " + cls;
  verdict.innerHTML = icon(cls) + "<div><strong></strong><span></span></div>";
  verdict.querySelector("strong").textContent = title;
  verdict.querySelector("span").textContent = text;
  verdict.hidden = false;
}

function render(items, text) {
  count.textContent = items.length ? `${items.length} shown` : "";
  if (!items.length) return showEmpty("Nothing to review", "No similar materials were found.", "ok");
  rows.replaceChildren(...items.map((it, i) => {
    const row = document.createElement("div"); row.className = "row";
    const n = document.createElement("span"); n.className = "num"; n.textContent = i + 1;
    const c = document.createElement("span"); c.className = "code"; c.textContent = it.material || "-";
    const d = document.createElement("span"); d.className = "desc"; d.append(highlight(it.discription || "", text));
    row.append(n, c, d);
    return row;
  }));
  rows.scrollTop = 0;
}

function setLoading(on) {
  btn.disabled = on; btnText.textContent = on ? "Checking…" : "Check for duplicates";
  if (on) { verdict.hidden = true; count.textContent = ""; rows.innerHTML = '<div class="skeleton"></div>'.repeat(5); }
}

// one search per button click / Enter
document.getElementById("form").addEventListener("submit", async e => {
  e.preventDefault();
  const text = q.value.trim(), orgId = org.value.trim() || org.placeholder.trim();
  statusEl.textContent = "";
  if (!orgId) { statusEl.textContent = "Enter an Org ID first."; org.focus(); return; }
  if (text.length < 2) { statusEl.textContent = "Type at least 2 characters."; q.focus(); return; }
  setLoading(true);
  try {
    const res = await fetch("materials/search", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ org_id: orgId, search_text: text }),
    });
    if (!res.ok) throw new Error("HTTP " + res.status);
    const data = await res.json();
    showVerdict(data);
    render(data.results, text);
  } catch (err) {
    showEmpty("Search failed", err.message, "dup");
  } finally {
    setLoading(false);
  }
});

showEmpty("No search yet", "Enter a material description and click Check for duplicates.");
</script>
</body>
</html>"""


@router.get("/", response_class=HTMLResponse)
def search_page():
    return SEARCH_PAGE


app = FastAPI()
app.include_router(router)

# run from backend/: uvicorn material_duplicate:app --port 4001 --reload
