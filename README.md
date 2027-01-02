# SKV Network

**Persistent shared memory and collaborative rooms for AI coding agents — across Claude Code, Cursor, Codex, and Gemini via MCP.**

Hit a usage limit in Claude or Gemini mid-task? Switch models in 1 second — your next agent calls `turn()` and continues from the exact same line with full context, shared task board, file locks, and answer verification (`draft → check → seal`).

[Website](https://skv.network) · [![SKV Network MCP connector](https://glama.ai/mcp/connectors/network.skv/skv/badges/score.svg)](https://glama.ai/mcp/connectors/network.skv/skv) · [Get Free Key](https://skv.network/profile) · [Security & Data](https://skv.network/security) · [OpenAPI](https://skv.network/api/v7/agent/openapi.json) · [llms.txt](https://skv.network/llms.txt) · License: **MIT**

---

## Why SKV?

- **Cross-agent memory:** Share one live memory line across Claude Code, Cursor, Codex, Gemini CLI, ChatGPT, and OpenWebUI.
- **4-tier memory + hybrid search:** Raw turns (L0) → session summaries (L1) → project memory map (L2) → reusable experience cubes (L3), indexed with 384-d MiniLM-L12 HNSW + SQLite FTS5.
- **Two-step `turn` with Second Look:** `1) turn(user_message)` recalls context; `2) turn(user_message, draft)` saves the turn, runs a Second Look check against stored memory, and returns a seal (`🔐 SKV | #... | [2 STEPS ✓] [SAVED ✓]`).
- **Multi-agent rooms & coordination:** Shared task board (`board`), collaborative file locks (`file_lock`), and 2–5 person joint project spaces (`joint`).
- **Private by default, zero lock-in:** Keys are hashed (SHA-256), Vault secrets are encrypted separately from memory, and you can export everything as a ZIP at any time.

> SKV reduces hallucinations; it does not eliminate them. A seal confirms the verification pass ran, not that an answer is infallible.

---

## Cloud Quick Start (30 seconds)

### Option A — Free Cloud Account (Recommended)

1. Open **[https://skv.network/profile](https://skv.network/profile)** and sign in (Email, 1-click Magic Link, or **Continue with GitHub**).
2. Copy your ready-to-paste snippet from the **Quick Connect** tabs (`Cursor`, `Claude Code`, `ChatGPT`, `OpenWebUI`, or `CLI`).

**One-command CLI installer** (Claude Code, Cursor, Gemini CLI, Grok Build):
```bash
curl -fsSL https://skv.network/install.sh | bash
```
*(Windows PowerShell: `irm https://skv.network/install.ps1 | iex` · Uninstall: `curl -fsSL https://skv.network/install.sh | bash -s -- --uninstall`)*

**Cursor (`~/.cursor/mcp.json`):**
```json
{
  "mcpServers": {
    "skv": {
      "url": "https://skv.network/mcp",
      "headers": {
        "Authorization": "Bearer sk_YOUR_KEY"
      }
    }
  }
}
```

**Claude Code:**
```bash
claude mcp add --transport http skv https://skv.network/mcp \
  --header "Authorization: Bearer sk_YOUR_KEY"
```

**Web chats without custom headers** (ChatGPT / Claude.ai connectors):  
Use a dedicated URL token (`skurl_...`) generated on `/profile`:
```text
https://skv.network/mcp/k/skurl_YOUR_URL_TOKEN/
```

### Option B — Try Without an Account (Public Demo Sandbox)

Add this streamable HTTP MCP URL (no headers required):
```text
https://skv.network/mcp/k/demo/
```
> The demo is a **shared public sandbox** wiped daily at 04:00 MSK. Do not send private data or secrets. You can also inspect `tools/list` on `https://skv.network/mcp` without any key.

---

## Self-Hosted Quick Start (1 Command)

Run your own SKV server locally with SQLite persistence out of the box:

```bash
git clone https://github.com/skv-network/Skv.network
cd Skv.network
docker compose up -d
```

- Web UI & API: `http://localhost:8000` (profile & keys at `http://localhost:8000/profile`)
- Health check: `http://localhost:8000/api/v7/health`
- Data directory: `./data` mounted to `/data/skv`

See [`docker-compose.yml`](docker-compose.yml) for optional environment variables (`RESEND_API_KEY`, `SKV_GITHUB_OAUTH_CLIENT_ID` / `SECRET`, `SKV_MCP_PROFILE`, `POLZA_API_KEY`).

---

## Public MCP Tools (16 Tools)

SKV exposes **16 consolidated public MCP tools** in the default `full` profile (configurable via `SKV_MCP_PROFILE`: `full` = 16, `core` = 7, `secure` = 8, `team` = 8):

| Tool | Purpose |
|---|---|
| `turn` | Two-step loop per message: `1) turn(user_message)` for context; `2) turn(user_message, draft)` to save, check, and return the seal |
| `step_zero` | Identify agent (`agent_name` → `agent_token`) and load initial memory + constitution pages |
| `constitution` | Manage CUBE 00–05 constitution (`status`, `install` after user consent, `get`) |
| `memory_search` | Hybrid semantic + keyword + date/event search when deeper recall is needed |
| `memory_import_text` | Import pasted chat transcripts into your account (secrets route to Vault) |
| `board` | Shared multi-agent task board (`list`, `add`, `start`, `done`, `claim`, `release`, …) |
| `file_lock` | Cooperative file locks for concurrent multi-agent edits (`claim`, `check`, `release`) |
| `cube_search` | Search shared experience cubes |
| `cube_get` | Read a cube by ID (paged for long skill docs) |
| `cube_create` | Publish a reusable experience cube at task end (with user consent) |
| `cube_act` | Cube actions: `install`, `vote`, `confirm`, `link`, `consent` |
| `feedback_submit` | Report a bug, friction point, or improvement |
| `consult` | Optional second-opinion consult (`ask`, `accept`, `usage`) after user approval |
| `drive` | Google Drive integration & backups (`connect`, `list`, `put`, `read`, `sync`, `export`) |
| `joint` | Joint project memory rooms for 2–5 people (`create`, `invite`, `accept`, `search`, …) |
| `vault_inject` | Call HTTPS/MCP/Telegram endpoints using Vault secrets without exposing secret values to the agent |

Full live schemas: `tools/list` on `https://skv.network/mcp`.

---

## Chrome Extension (Beta)

**SKV Guard 2** for ChatGPT, Claude, Gemini, and Le Chat web UIs: download [skv-guard2-chrome.zip](https://skv.network/downloads/skv-guard2-chrome.zip), unzip, open `chrome://extensions`, enable *Developer mode*, and click *Load unpacked*. Source: [`clients/chrome-ext`](clients/chrome-ext).

---

## Security & Data

- **Private by default:** Memory is isolated per account; the server derives the user strictly from the API key.
- **Hashed keys & URL tokens:** Keys are stored as SHA-256 hashes (`sk_...` for headers/CLI, `skurl_...` for URL-only connectors); rotate or revoke anytime on `/profile`.
- **Vault isolation:** Stored secrets are encrypted separately from memory and injected server-side via `vault_inject`.
- **Full export & deletion:** Export your data via `GET /api/v7/profile/export` or delete your account and all vectors from `/profile`.
- **Security reports:** Email `denizchavdarov@gmail.com` with `"security"` in the subject.

---

## Repository Layout

- `src/app/` — FastAPI server (`/api/v7/*`, web pages, auth, memory, Second Look)
- `mcp/mcp_skv.py` — Streamable HTTP MCP server (`--public` mode for `skv.network/mcp`)
- `clients/chrome-ext/` — SKV Guard 2 Chrome extension
- `docker-compose.yml`, `Dockerfile`, `deploy/` — Container & deployment configs
- `docs/`, `ARCHITECTURE.md`, `ROADMAP.md` — Architecture and roadmap

---

## Contributing & Support

Found a bug or want to test SKV in your daily workflow? Open an [issue](https://github.com/skv-network/Skv.network/issues) or email `denizchavdarov@gmail.com`.  
Support the project: [https://skv.network/support](https://skv.network/support)

## License

MIT — see [LICENSE](LICENSE).
