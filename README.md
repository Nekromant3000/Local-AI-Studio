# Local AI Studio

**English** | [Русский](./README.ru.md)

> *Unofficial local web UI compatible with Google AI Studio JSON format. Built with FastAPI and React for local LLMs. Not affiliated with Google.*

**Local AI Studio** is a fully offline desktop-style web workspace for your chats. It reads — and edits **in place** — the original JSON chats exported by Google AI Studio (GAS), so your existing library stays the single source of truth: no import, no export, no lock-in, no format translation. Generation is delegated to any **OpenAI-compatible local API** (Strata, LM Studio, Ollama, llama.cpp, …), and every added feature is written back as GAS-compatible JSON — so a chat touched by Local AI Studio still opens perfectly in the original Google AI Studio.

---

## Key features

### Native GAS JSON compatibility

- **Native GAS JSON + `_localAsset`** — chats are parsed, edited and saved in the original format (`chunkedPrompt`, `runSettings`, thoughts, attachments) **without ever modifying the original files' structure**: inline base64 never travels to the browser; it is swapped for a lightweight `_localAsset` descriptor and rehydrated on save. Untouched chunks stay byte-for-byte identical.
- **Total control over every message and attachment** — edit, delete, duplicate or regenerate any frame (user prompt, model reply, thought block, image/file slot) through an optimistic composer.
- **Direct `.docx` uploads** — drop a Word document straight into the composer; headings, lists and tables are converted to readable Markdown, the original file is kept locally, and only the extracted text is stored in the chat (full GAS compatibility).
- **Cacheable URL Context** — links in your prompts are fetched, cleaned with `trafilatura` and cached; their text is injected into the model context at runtime only. Per-link chips show domain, title and token cost, and one click excludes a link — all stored outside the chat JSON.
- **Real-time token counting** — tiktoken-based estimation (with graceful fallback) of the exact outgoing request, attachments and URL context included, with context-window progress and truncation warnings.
- **Fullscreen history search** — an instant full-screen overview of the whole chat library (100+ chats indexed with an mtime cache), with search, create, rename and delete.

### Smart reasoning control (Thinking Levels & Steering)

- **Dynamic thinking levels per model family** — the selector adapts to the local model: for the **Qwen4 family (`Qwen4-35B-A3B`)** it offers native `reasoning_effort` levels **`Off / Low / High / XHigh`** (no software imitation needed); other reasoning models (Qwen3 & co.) get `Off / Low / Medium / High / XHigh` with a software `XHigh` mode. On `High`/`XHigh` the **Temperature control is hidden automatically** and **Max Output Tokens is fixed at 65536** so the model can think at full depth.
- **Response density regulator** — a `По делу` (to the point, default) / `1–3 фразы` (1–3 sentences, output capped at 350 tokens) / `Подробно` (detailed) toggle protects you from verbose, water-filled answers.
- **Mid-Generation Steering** — interrupt and redirect the model on the fly with quick chips: **⚡ «Хватит думать, отвечай»** (stop thinking, answer now), **🐍 «Проверь через Python»** (verify with Python), **✂️ «Короче, без воды»** (shorter, no fluff).
- **Inline Thinking Thread** — a built-in **mini-dialogue inside the model's thoughts**: ask a clarifying question mid-stream, get a Blitz-mode answer (1–2 sentences) without losing the main task, which then continues. The exchange is persisted in the chunk's `thinkingThread` field.

### Web search with clickable citations

- **Built-in web search** — DuckDuckGo (`ddgs`), SearXNG, Brave or Tavily providers, plus a keyless fallback (DuckDuckGo HTML + Wikipedia API). Search modes: `auto` (LLM decides when to search), `always`, and `deep` (multi-round Deep Research with a token budget).
- Results are fetched, cleaned and injected as context with **clickable footnotes/citations** — every claim in the answer links back to its source.

### Local RAG memory (vector store of your chats)

- **Hybrid retrieval, fully local** — SQLite FTS5 (BM25) + CPU embeddings via `fastembed`: your entire chat library is indexed and the most relevant fragments from *other* chats are pulled into the model context automatically.
- Per-chat exclusion list and manual chat selection; the index rebuilds incrementally by file `mtime`.

### Isolated Python sandbox

- **Safe local execution** — model-written Python runs in an isolated subprocess with a per-chat workspace (`data/sandbox/{chat_id}/`), a 20-second timeout and UTF-8 I/O; workspace file edits are backed up automatically (`.las_backup/`, restorable).
- **Chart visualization** — `matplotlib` is auto-configured headless: `plt.show()` silently saves `__chart_NNN.png` files that are rendered inline in the chat.
- **`.docx` preview** — Word documents produced by the sandbox (or uploaded) open in a built-in preview modal with page count and structure inspection.

### YouTube & media

- **YouTube / Shorts parser** — transcripts and subtitles for `youtubeVideo` chunks and plain links, injected as timecoded text context, with an embedded player modal.

### Secure storage & Trash manager

- **Atomic saves with backups** — every write is atomic and preceded by a backup (`backend/data/backups/`); nothing is ever written half-way.
- **Trash manager** — deleted chats are moved to `data/trash/` (never hard-deleted), and a built-in **Trash modal** in the UI lets you **restore** a chat, **delete it permanently with confirmation**, or **empty the trash** entirely.
- **Embedding-model auto-filtering** — models with `embed`/`embedding` in their ID are automatically hidden from the chat-model dropdown (they are not chat models).

### Network access (LAN / Tailscale) & mobile mode

- **Bind to `0.0.0.0:8000`** — enable network access in settings to reach the app from your phone or other machines over LAN or Tailscale.
- **PIN protection** — remote access is guarded by a PIN; the session cookie is signed with HMAC-SHA256 over the PIN + `pinEpoch`, so **changing the PIN instantly revokes all old sessions**.
- **Trusted devices** — each device gets an ID; trust is granted explicitly (never auto-trusted on PIN verify) and can be **revoked** from the device list. Guests are strictly blocked from changing PIN/network settings or viewing the device list.
- **Built-in web folder browser** — browse your PC's folders from the browser (Documents / Desktop / Downloads quick links) and **upload files from your phone or laptop** straight into the app's working directory.
- **Adaptive mobile layout** — the whole UI is responsive: drawers, hidden chat DOM while a drawer is open for smooth performance, and touch-friendly controls.

## Screenshots

> Screenshots are on their way — the images below will live in [`docs/screenshots/`](docs/screenshots/).

| Chat workspace | Model & context panel | History search |
|---|---|---|
| ![Main chat view](docs/screenshots/chat-workspace.png) | ![Right panel: model, thinking level, tokens](docs/screenshots/context-panel.png) | ![Fullscreen chat history](docs/screenshots/history-search.png) |

## Quick Start

**Prerequisites:** Windows 10/11 and **Python 3.10+** (3.12–3.14 tested). That's all — `start.bat` is fully self-bootstrapping: on the first run it creates the `backend\.venv` virtual environment, installs every Python dependency from `backend\requirements.txt`, downloads a **portable Node.js** into `.tools\node` (no system Node.js needed) and builds the frontend.

1. **Clone the repository**

   ```bat
   git clone https://github.com/Nekromant3000/Local-AI-Studio.git
   cd Local-AI-Studio
   ```

2. **Point the app at your chat folder** *(optional)* — a folder containing Google AI Studio JSON chats:

   ```bat
   setx GAS_CHAT_DIR "D:\MyChats\Google AI Studio"
   ```

   (or set it in the current session with `set GAS_CHAT_DIR=...`; without it, a built-in default is used)

3. **Launch**

   ```bat
   start.bat
   ```

    On the first run `start.bat` sets everything up automatically (venv + dependencies, portable Node.js, frontend build), then starts the backend, waits for it to come up and opens **http://127.0.0.1:8000** in your default browser. The backend runs in a minimized window — close it to stop the app. Re-running `start.bat` while the server is already up simply opens the browser (no duplicate processes); pass `--rebuild` to force a frontend rebuild.

4. **Connect a local model** — in the right panel, pick a preset (**Strata** `:47831`, **LM Studio** `:1234`, **Ollama** `:11434`, **llama.cpp** `:8080`) or enter any OpenAI-compatible Base URL, then choose a model from the dropdown (fetched live from `/v1/models`; embedding models are hidden automatically).

### Configuration

| Variable | Purpose | Default |
|---|---|---|
| `GAS_CHAT_DIR` | folder with your GAS JSON chats | built-in default path |
| `LOCAL_AI_STUDIO_HOST` / `LOCAL_AI_STUDIO_PORT` | bind address (`0.0.0.0` for LAN/Tailscale) | `127.0.0.1` / `8000` |
| `LOCAL_AI_STUDIO_RELOAD` | dev auto-reload (`1`/`0`) | `0` |
| `LOCAL_AI_STUDIO_DATA` | app data dir (settings, backups, cache, trash, sandbox) | `backend/data` |

Interactive API docs: **http://127.0.0.1:8000/api/docs** · Dev server: `.tools\node\npm.cmd run dev` in `frontend/` (Vite on `:5173`, proxied to the backend).

## Roadmap

The originally planned features — **Web Search**, **Python sandbox**, **YouTube parser** and **hybrid RAG memory** — are all implemented (see the feature list above and [docs/PLAN.md](docs/PLAN.md) for the full architecture and status).

## Data safety

Your chat folder is edited in place — but carefully: every save is **atomic** and preceded by a **backup** (`backend/data/backups/`), deletions are moved to `backend/data/trash/` (with a restore-capable Trash manager in the UI), and all runtime extras (URL cache, link exclusions, uploads, sandbox workspaces) live **outside** your chat JSON. Still — keep your own backups.

## License

Released under the [MIT License](LICENSE).
