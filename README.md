# PCollab Search Suggestions

Search and autosuggest for PCollab data on MongoDB Atlas Search. The repo holds three FastAPI services and two Next.js frontends:

| App | Folder | Port | What it does |
| --- | --- | --- | --- |
| Autosuggest backend | `backend/` (`main.py`) | 5000 | Atlas Search autocomplete (`/suggest`) and full results (`/search`), with optional Jev spelling correction |
| Duplicate check | `backend/` (`material_duplicate.py`) | 4001 | Checks whether a new material description already exists (hybrid lexical + vector retrieval, then Gemini) |
| Autosuggest frontend | `frontend/` | 4000 | Search UI for the autosuggest backend |
| Hybrid backend | `hybrid-backend/` | 5000 | Lexical + vector retrieval for vendor and material names, judged by Jev (`/match`) |
| Hybrid frontend | `hybrid-frontend/` | 4000 | UI for the hybrid backend |

The hybrid apps use the same ports as the autosuggest apps, so run one pair at a time.

More docs:
- [process_readme.md](process_readme.md): how the autosuggest app works, step by step
- [docs/AUTOSUGGEST_API.md](docs/AUTOSUGGEST_API.md): API doc for the DataLine-hosted autosuggest used in PCollab Advanced Filters
- [hybrid-backend/docs/HYBRID_RETRIEVAL.md](hybrid-backend/docs/HYBRID_RETRIEVAL.md): hybrid retrieval design

## Prerequisites

- Python 3.10+
- Node.js 18+
- A MongoDB Atlas cluster with the Atlas Search indexes described below

## Project Structure

```
├── backend/
│   ├── main.py                    # Autosuggest API (/health, /config, /suggest, /search)
│   ├── config.py                  # Settings loaded from backend/.env
│   ├── db.py                      # MongoDB client setup
│   ├── search_registry.py         # Known collections, their index and searchable fields
│   ├── correction.py              # Jev (TypeSafe AI) spelling correction
│   ├── material_duplicate.py      # Material duplicate check (hybrid retrieval + Gemini)
│   ├── tests/                     # Unit tests
│   ├── requirements.txt           # Python dependencies
│   └── .env.example               # Environment variable template
├── frontend/                      # Next.js autosuggest UI
│   ├── src/app/page.tsx           # Search UI (client component)
│   ├── src/lib/api.ts             # API client
│   └── .env.local.example         # Environment variable template
├── hybrid-backend/                # Hybrid retrieval API (/health, /config, /match)
├── hybrid-frontend/               # Next.js hybrid UI
└── docs/
```

## Getting Started

### 1. Python environment

One virtual environment at the repo root serves both backends (`backend/requirements.txt` includes everything `hybrid-backend` needs):

```bash
python -m venv .venv
.venv\Scripts\Activate.ps1          # Windows PowerShell
# source .venv/bin/activate         # macOS / Linux
pip install -r backend/requirements.txt
```

### 2. Autosuggest backend

```bash
cd backend
cp .env.example .env
```

Edit `backend/.env`. Changes are picked up without a restart.

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `MONGODB_URI` | Yes | — | MongoDB Atlas connection string |
| `MONGODB_DB` | No | `vendor_portal_qas` | Database name |
| `COLLECTION_NAME` | No | `PurRequisitions` | Collection to search (must be in `search_registry.py`) |
| `SEARCH_INDEX_NAME` | No | `pr` | Atlas Search index name |
| `CORS_ORIGINS` | No | `http://localhost:4000` | Comma-separated allowed origins |
| `SEARCH_RESULT_LIMIT` | No | `50` | Max results per search |
| `TYPESAFE_API_KEY` | No | empty | Jev spelling correction for vendor names; empty turns it off |
| `TYPESAFE_MODEL` | No | `jev-latest` | Jev model |
| `CORRECTION_TIMEOUT_SECONDS` | No | `5` | Jev call timeout |
| `CORRECTION_MIN_CONFIDENCE` | No | `0.6` | Minimum confidence to use a correction |

Start it:

```bash
uvicorn main:app --port 5000 --reload
```

Check `http://127.0.0.1:5000/health`.

Run the tests from `backend/`:

```bash
python -m unittest discover tests
```

### 3. Material duplicate check (optional)

`backend/material_duplicate.py` is a separate service that checks whether a new material description already exists in the material master. It uses the same hybrid retrieval as `hybrid-backend` for materials: Atlas Search on the description and material code, Atlas Vector Search on the description, then reciprocal rank fusion. Gemini decides which of the fused shortlist are duplicates or possible duplicates.

It reads these extra variables from `backend/.env`. All are required for this service, and none are used by `main.py`:

| Variable | Description |
| --- | --- |
| `MONGO_URI1` | MongoDB Atlas connection string for the material master cluster |
| `MONGO_DB1` | Database name |
| `COLLECTION` | Collection holding the materials |
| `FIELD` | Description field (fuzzy lexical path and the Atlas autoEmbed vector path) |
| `MATERIAL_FIELD` | Material code field (exact lexical path, and returned with each result) |
| `LUCENE_SEARCH_INDEX` | Atlas Search index for the lexical leg. Default `material-master` |
| `VECTOR_SEARCH_INDEX` | Atlas Vector Search index name on `FIELD` |
| `LEXICAL_LIMIT` | Max Lucene hits. Default `20` |
| `VECTOR_LIMIT` | Max vector hits. Default `20` |
| `VECTOR_NUM_CANDIDATES` | Atlas `numCandidates` for the vector leg. Default `200` |
| `HYBRID_RESULT_LIMIT` | Fused shortlist sent to Gemini. Default `15` |
| `API_KEY` | Gemini API key |
| `LLM_MODEL` | Gemini model name |

The collection needs the same two indexes hybrid material search uses: an Atlas Search index (`LUCENE_SEARCH_INDEX`) and an Atlas Vector Search index on `FIELD` with automatic embedding. Both filter on `orgId` and `markAsDelete`. The lexical leg follows the live mapping: it autocompletes `FIELD`, and `MATERIAL_FIELD` only when that path is mapped as autocomplete. An `orgId` stored as a token is filtered with `equals`; a keyword string `orgId` is filtered with `text`, which is what `hybrid-backend` uses.

Start it from `backend/`:

```bash
uvicorn material_duplicate:app --port 4001 --reload
```

Open `http://127.0.0.1:4001` for the built-in "Material Duplicate Check" page.

### 4. Autosuggest frontend

```bash
cd frontend
npm install
cp .env.local.example .env.local
npm run dev
```

Open `http://localhost:4000`. The browser calls the Next app, which proxies API calls to the backend.

| Variable | Default | Description |
| --- | --- | --- |
| `API_PROXY_TARGET` | `http://127.0.0.1:5000` | Backend the Next app proxies to |
| `NEXT_PUBLIC_API_URL` | not set | Set only if the browser should call the API directly |

### 5. Hybrid apps (optional)

```bash
cd hybrid-backend
cp .env.example .env              # MONGODB_URI, TYPESAFE_API_KEY, collections and indexes
uvicorn main:app --port 5000 --reload

cd hybrid-frontend
npm install
npm run dev
```

See [hybrid-backend/docs/HYBRID_RETRIEVAL.md](hybrid-backend/docs/HYBRID_RETRIEVAL.md) for the indexes and settings.

## MongoDB Atlas Search Indexes

The autosuggest backend needs an Atlas Search index (default `pr`) on the target collection with **autocomplete** mappings on the searchable fields listed in `search_registry.py`. Without it, searches fail.

See the [Atlas Search documentation](https://www.mongodb.com/docs/atlas/atlas-search/).

## API Reference

### Autosuggest backend (port 5000)

**`GET /health`** returns `{"status": "ok"}`.

**`GET /config`** returns the active collection, index, whether `orgOpuId` is required, and the searchable fields (`id`, `label`, `path`).

**`POST /suggest`** returns distinct values that contain the typed text.

```json
{
  "query": "acme",
  "fields": ["vendorName"],
  "orgId": "ORG_ID",
  "orgOpuId": "",
  "collectionName": null,
  "searchIndexName": null
}
```

- `fields`: field ids from `/config`; empty searches all.
- `orgOpuId`: required for collections where `/config` says `requiresOrgOpuId`.
- `collectionName`, `searchIndexName`: optional overrides of the `.env` defaults.

Response: `{"suggestions": ["Acme Corp", "Acme Industries"]}`

**`POST /search`** takes the same body and returns the full documents: `{"count": 2, "documents": [...]}`.

Unknown fields give `400`. Atlas errors give `502`.

### Duplicate check (port 4001)

**`POST /materials/search`** checks a new material description against the org's existing materials.

```json
{
  "org_id": "ORG_ID",
  "search_text": "LG Split AC 1.5 Ton"
}
```

`search_text` needs at least 2 characters.

Response:

```json
{
  "isDuplicate": true,
  "results": [
    { "material": "100234", "discription": "LG SPLIT AC 1.5TON" }
  ]
}
```

When `isDuplicate` is `true`, `results` holds only the duplicates. When it is `false`, `results` holds possible duplicates (the same item with one or two specifications that differ or can't be confirmed), most similar first, or `[]` if there are none. The description key is spelled `discription`.

**`GET /`** serves the duplicate check page.

### Hybrid backend (port 5000)

`GET /health`, `GET /config` and `POST /match`. See [hybrid-backend/docs/HYBRID_RETRIEVAL.md](hybrid-backend/docs/HYBRID_RETRIEVAL.md).
