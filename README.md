# Geni Family Tree Archiver

Export and permanently archive your [Geni.com](https://www.geni.com) family tree — direct ancestors, extended family, full biographies, multilingual notes, events, GPS coordinates, and original photos, documents, mugshots, and videos — via the official Geni REST API v1.

Built with **Python standard library only** (no third-party packages required). Produces a lossless raw JSON mirror, deduplicated original media files, a normalized `geni-tree.json`, and a **Gramps-ready UTF-8 GEDCOM 5.5.1** (`geni-tree.ged`) with local relative media links and SHA-256 checksums.

## Why this exists

Geni's built-in GEDCOM export has two major limits:
1. It caps exports at `4 × profiles you personally added` (so if you were invited into an existing family tree and added 0 profiles yourself, native export gives you **0 profiles**).
2. Native GEDCOM exports exclude photos, documents, mugshots, videos, and several biographical fields.

This tool walks your accessible tree politely through the official API using your own personal Geni OAuth app, saves every raw API response and media file to disk, and builds verified, offline-portable outputs.

## Features

- **Zero dependencies:** Python 3.10+ stdlib only (`tmux` optional, used by `run.sh` for unattended background runs).
- **Resumable & self-healing:** SQLite queue (`_state/geni.sqlite`), clean stop/resume (`./stop.sh` / `./run.sh`), automatic rate-limit pacing from `X-API-Rate-*` headers, HTTP `Range` resume for media downloads, and automatic batch-splitting on isolated private/403 profiles.
- **Works on Basic (unapproved) apps:** Automatically falls back from `/ancestors` to upward `/immediate-family` traversal when an unapproved app receives `403`, and caches immediate-family responses so later expansion costs zero extra family API calls.
- **Two-stage crawl:** Archive your direct ancestors, Max Family, and near side branches first (Run 1), then optionally expand side branches across *all* ancestor generations on top of the same archive (Run 2).
- **Verified outputs:** 5 completeness gates (`verify`) + SHA-256 manifest (`_meta/SHA256SUMS`) + strict GEDCOM 5.5.1 output (`export` rebuilds offline in ~1 second from `raw/`).
- **Privacy-conscious:** Credentials stay local (`0600`, gitignored), OAuth Bearer tokens are never sent to media CDN hosts, and external third-party avatar hosts (e.g. Facebook CDN) are skipped rather than contacted.

## Prerequisites

- **Python 3.10+**
- **bash** and **tmux** (for unattended runs via `./run.sh`; you can also run `python3 geni.py run` directly in any terminal)
- A **Geni.com account** (Basic, Plus, or Pro)

---

## Step-by-Step Guide

### Step 1: Clone and run setup

```bash
git clone <this-repo-url> geni-archiver
cd geni-archiver
./setup.sh
```

`./setup.sh` checks Python ≥ 3.10 and `tmux`, marks scripts executable, and prepares `_state/logs/`. It makes no system-wide changes and does not require `sudo`.

### Step 2: Register a free personal Geni API app

1. Log into Geni and open **<https://www.geni.com/platform/developer/apps>**.
2. Create a new app (pick any neutral name and description).
3. Under **Callback URL / Redirect URI**, add:
   ```text
   http://127.0.0.1:8765/callback
   ```
4. Copy both your **App Key** (`client_id`) and **App Secret** (`client_secret`).

### Step 3: Authenticate (`auth`)

Choose **Option A (recommended)** for long/unattended runs (auto-refreshes tokens for 90 days) or **Option B** for a quick one-off token:

#### Option A — Authorization Code + PKCE (auto-refreshing `oauth.json`)

```bash
python3 geni.py auth --pkce \
  --client-id YOUR_APP_KEY \
  --client-secret YOUR_APP_SECRET
```
*(Pass both `--client-id` and `--client-secret` as issued by Geni so both the initial code exchange and automatic token refreshes authenticate cleanly; only omit `--client-secret` if your app has no App Secret.)*

1. Open the printed authorization URL in your browser while logged into Geni and click **Allow**.
2. Your browser will redirect to `http://127.0.0.1:8765/callback?code=...&state=...` — a "connection refused" page is expected (nothing is listening on port 8765).
3. Copy the **entire URL** from your browser's address bar and paste it into the terminal prompt.
4. Credentials (`client_id`, `client_secret`, `access_token`, `expires_at`, and the 90-day rotating `refresh_token`) are saved to `oauth.json` (`0600`, gitignored). During long runs, `geni.py` refreshes the access token automatically before expiry.

> **Note on Geni's rotating refresh tokens:** Geni rotates refresh tokens on every refresh; reusing an old `oauth.json` revokes all tokens. Never run two machines concurrently with copies of the same `oauth.json`.

> **Firefox / CSP troubleshooting (Allow button does nothing):** Geni's `/platform/oauth/authorize` page currently ships a Content-Security-Policy nonce that blocks its own inline click handler in some browsers (notably Firefox). If clicking **Allow** does nothing:
> 1. Open your browser's **Web Console** (`F12` → Console) on the authorize tab.
> 2. Run `document.getElementById('auth_form').submit()` (if Firefox asks you to type `allow pasting` first, do so).
> 3. The form will submit and redirect to `http://127.0.0.1:8765/callback?code=...`; paste that URL into the terminal.

#### Option B — Desktop flow (`token.txt`, no auto-refresh)

```bash
python3 geni.py auth --client-id YOUR_APP_KEY
```
Open the printed URL, click **Allow**, and paste the redirected `.../auth_success#access_token=...` URL. Saves `token.txt` (`0600`). If the token expires mid-crawl, `./run.sh` stops cleanly with exit code `3`; re-run `auth` and `./run.sh` to resume where it left off.

### Step 4: Run the preflight check

```bash
./preflight.sh
```

This sends ~5 lightweight API requests to verify:
- Disk space above the safety reserve (default 2 GB)
- Valid OAuth credentials and your account's rate limit (unapproved apps typically get `1 req / 10 s`; approved apps get `40 req / 10 s`)
- Your root profile, `/ancestors` (or automatic `/immediate-family` upward fallback), `/user/max-family`, and media CDN reachability

If all checks pass, it writes `_state/PREFLIGHT_OK`.

### Step 5: Run 1 — archive your core tree

Start with a quick 10-item pilot to confirm everything looks right:

```bash
./run.sh --limit 10
./status.sh
```

Once the pilot looks clean, close the finished tmux window and launch the full Run 1 (all direct ancestors + Max Family + 1-hop immediate family of ancestors up to generation 6):

```bash
tmux kill-session -t geni 2>/dev/null
./run.sh
```

Monitor or control a running job at any time:

| Action | Command |
|---|---|
| Check progress (no network) | `./status.sh` |
| Attach to live tmux output | `tmux attach -t geni` *(detach with `Ctrl-b` then `d`)* |
| Stop cleanly (resumable) | `./stop.sh` |
| Resume after stopping | `./run.sh` |

*(At an unapproved app's `1 req / 10 s` rate limit, a tree of ~2,500–3,000 profiles takes roughly 5–8 hours unattended. Run it overnight or on an always-on machine.)*

### Step 6: Verify and export

When Run 1 finishes (`run exit 0`), close the tmux session, run the 5 completeness gates, and generate your final outputs:

```bash
tmux kill-session -t geni 2>/dev/null
python3 geni.py verify && python3 geni.py export
cat _meta/gates.geni.txt
```

Every gate should print `PASS`:
- **G1** — All queued items reached a terminal status
- **G2** — Every discovered profile is saved in `raw/profiles/` or explicitly `denied`/`missing`
- **G3** — Every discovered union is saved in `raw/unions/` or explicitly `denied`/`missing`
- **G4** — Every downloaded media file exists on disk with matching byte size & SHA-256, and every profile with media timestamps was queried
- **G5** — Lossless dry-run rebuild from `raw/` succeeds with 0 broken local media links

### Step 7 (optional): Run 2 — expand side branches to all generations

Run 1 already saved immediate-family JSON for every direct ancestor, so you can expand 1-hop side branches (siblings, additional spouses, and children) for *all* remaining ancestor generations with **zero extra `immediate-family` API calls**:

```bash
python3 geni.py expand --side-gens all
./run.sh
```

Once Run 2 finishes (`run exit 0`), re-verify and re-export:

```bash
tmux kill-session -t geni 2>/dev/null
python3 geni.py verify && python3 geni.py export
```

### Step 8: Explore your archive in Gramps

[Gramps](https://gramps-project.org/) is a free, open-source, offline genealogy desktop app (Linux, macOS, Windows):

1. Open Gramps → **Family Trees → Manage Family Trees → New** → **Load Family Tree**.
2. Set the media base path so photos and documents link automatically:
   **Edit → Preferences → General → Base path for relative media paths** → select your archive's `out/` folder.
3. **Family Trees → Import…** → select `out/geni-tree.ged`.
4. Find yourself in **People**, right-click → **Set as Home Person**.
5. Explore using **Charts → Fan Chart**, **Relationships**, **Geography** (uses exported `LATI`/`LONG` pins), and **Media** — or export a standalone offline HTML website via **Reports → Web Pages → Narrated Web Site…**.

---

## Output Layout

```text
out/
├── geni-tree.ged              # Gramps-ready UTF-8 GEDCOM 5.5.1 (relative OBJE/FILE paths)
├── geni-tree.json             # Normalized lossless archive (profiles, unions, media, provenance)
└── media/
    ├── photos/                # Highest-resolution (original) photos, deduplicated by media ID
    ├── documents/             # Archival scans & documents (linked as both OBJE and SOUR in GEDCOM)
    ├── mugshots/              # Profile portraits
    └── videos/                # Video binaries (omit with --no-videos)
raw/
├── profiles/                  # Verbatim Geni API JSON per profile (1 file per profile)
├── unions/                    # Verbatim Geni API JSON per union
├── immediate/                 # Cached /immediate-family JSON per ancestor
├── ancestors/                 # Cached /ancestors JSON (when permitted)
├── max_family/                # Paginated /user/max-family JSON
└── media_lists/               # Paginated /photos, /documents, /videos JSON
_meta/
├── gates.geni.txt             # Verification gate results (G1–G5)
├── manifest.geni.tsv          # Full ledger item manifest (id, status, size, sha256, path)
└── SHA256SUMS                 # Checksums for out/geni-tree.{json,ged} and all out/media/ files
_state/
├── geni.sqlite                # Resumable SQLite queue and graph metadata
└── logs/                      # fetch.log, console.log, exits.log
```

### Offline verification & re-export

Verify checksums of a copied archive at any time:
```bash
cd /path/to/your/archive && sha256sum -c _meta/SHA256SUMS
```

Rebuild `out/geni-tree.ged` and `out/geni-tree.json` offline from an existing archive directory without copying scripts into it (using `SCRAPER_ROOT`):
```bash
SCRAPER_ROOT=/path/to/your/archive python3 /path/to/geni-archiver/geni.py export
```

---

## Useful Options

Pass any of these to `./run.sh` or `python3 geni.py run`:

| Flag | Default | Description |
|---|---|---|
| `--root-profile ID` | authenticated user | Start from a specific `profile-<id>` instead of your own |
| `--side-gens N\|all` | `6` | Include 1-hop immediate family of ancestors up to generation `N` (or `all`) |
| `--max-ancestor-gens N` | `50` | Safety ceiling on upward ancestor recursion |
| `--batch-size N` | `25` | IDs per batched `/api/profile` and `/api/union` request |
| `--no-max-family` | off | Skip `/api/user/max-family` (direct ancestors + side branches only) |
| `--no-videos` | off | Save video metadata JSON without downloading video files |
| `--limit N` | `0` (unlimited) | Process at most `N` queue items (useful for pilots) |
| `--reserve-gb N` | `2.0` | Stop cleanly (exit `8`) before free disk space drops below `N` GB |
| `--retry` | off | Retry items that previously ended in `error` |

See `python3 geni.py -h` for the full list.

---

## Running the Offline Test Suite

The test suite runs completely offline against a local stub HTTP server (`127.0.0.1` only):

```bash
python3 tests/test_e2e.py
```

---

## Exit Codes

| Code | Meaning | What to do |
|---:|---|---|
| `0` | Done | Run `python3 geni.py verify && python3 geni.py export` |
| `1` | Config / usage error | Check flags or run `python3 geni.py auth` |
| `2` | Clean stop (`./stop.sh` / `Ctrl-C`) | `./run.sh` resumes |
| `3` | Session / token expired (`401`) | Re-run `python3 geni.py auth`, then `./run.sh` |
| `4` | Repeated `403`/`451` blocks | Wait or check network/VPN, then `./run.sh` |
| `5` | WAF / bot challenge detected | Pause before retrying |
| `6` | Server unhealthy past `--max-pause` | Try again later with `./run.sh` |
| `7` | Preflight failed | Inspect printed check failure and fix before `./run.sh` |
| `8` | Disk space below `--reserve-gb` | Free disk space or adjust `--reserve-gb`, then `./run.sh` |
| `9` | Privacy guard refused an outgoing request | Report/fix the offending header or URL |
| `10` | Unexpected API response shape | Inspect `_state/anomalies/*.txt` and `.bin` |
