# TGScanner

A powerful Telegram scanning tool that finds newspapers (TOI/DC) and magazines using an OpenAI-compatible AI API.

## Features
- **TOI Search**: Find "Times of India" Hyderabad edition links.
- **TOI Search (Any City)**: Find "Times of India" links for any city edition (today by default).
- **DC Search**: Find "Deccan Chronicle" Hyderabad edition links.
- **Magazine Search**: Find any English magazine by keywords using AI for smart classification.
- **Deep Links**: Results include direct clickable links to Telegram messages.
- **Premium GUI**: Built with `customtkinter` for a modern look.

## Setup

1. **Install UV**: If you don't have it, install [uv](https://github.com/astral-sh/uv).
2. **Setup Environment**:
   - Create a `.env` file in the root directory.
   - Add your credentials:
     ```env
     TG_API_ID=your_api_id
     TG_API_HASH=your_api_hash
     OPENAI_MODEL=gpt-4o-mini
     OPENAI_API_KEY=your_openai_api_key
     MAGAZINE_MAX_AGE_DAYS=90
     ```
   - For any OpenAI-compatible server (Ollama, LM Studio, vLLM, OpenRouter, etc.), set a base URL. `OPENAI_API_KEY` is optional for local servers that ignore auth:
     ```env
     OPENAI_BASE_URL=http://127.0.0.1:11434/v1
     OPENAI_MODEL=llama3.2
     # OPENAI_API_KEY can be omitted; a placeholder is used automatically
     ```
   - `OPENAI_MODEL` is required whenever AI features run (magazine evaluation or TOI `--ai-query`).
3. **Install Dependencies**:
   ```bash
   uv sync
   ```
4. **Telegram login**:
   Just launch the app. On first run it shows a sign-in screen — enter your
   API ID/hash (from my.telegram.org), then your phone number, the login code
   Telegram sends you, and a two-step password if your account has one. The
   authorised session is saved and reused on every later launch. Use the
   **Telegram account** button in the sidebar to sign out or switch accounts.

   A pre-existing `toi_session.session` in the project root (or config dir) is
   picked up automatically and skips the sign-in screen.

   > If you launch the packaged `TelegramTOI.exe` (including via a desktop
   > shortcut), config is loaded in this order:
   > 1) `.env` in the app's user config folder (`%APPDATA%\TelegramTOI` on
   >    Windows — see [Config location for the packaged app](#config-location-for-the-packaged-app)),
   > 2) `.env` next to `TelegramTOI.exe` (portable installs),
   > 3) the `.env` bundled into the app when it was built,
   > 4) bundled `.env.sample` defaults.
   >
   > The packaged app never reads the repo `.env` of a source checkout.

## Running the App

Simply run the batch file:
```powershell
.\launch_toi_gui.bat
```

Or run via python directly:
```bash
uv run toi_gui.py
```

## Building a standalone desktop app

Package the GUI into a double-clickable app so no terminal / `uv run` is needed:

```bash
uv sync
uv run pyinstaller TelegramTOI.spec
```

Output lands in `dist/TelegramTOI/` (a folder app; `TelegramTOI.app` on macOS).
PyInstaller does **not** cross-compile — run the command on each OS you want a
build for (Windows `.exe`, macOS `.app`, Linux binary).

### Faster local builds

If you rebuild often and want faster turnaround, disable UPX compression for
that run:

```powershell
$env:TELEGRAMTOI_FAST_BUILD=1
uv run pyinstaller .\TelegramTOI.spec
```

This produces a larger app bundle, but build time is usually much faster.
Fast builds also output to `dist/TelegramTOI-fast/` so they don’t clash with a
running `dist/TelegramTOI/` app instance.

To skip only the UPX compression step while keeping the normal output folder
(so an existing desktop shortcut to `dist/TelegramTOI/TelegramTOI.exe` keeps
working), set `TELEGRAMTOI_NO_UPX=1` instead:

```powershell
$env:TELEGRAMTOI_NO_UPX=1
uv run pyinstaller -y .\TelegramTOI.spec
```

On Windows, Defender real-time scanning of `.venv\`, `build\` and `dist\` can
dominate build time. Add exclusions for those folders (one-time, needs admin;
the script re-launches itself through UAC):

```powershell
powershell -ExecutionPolicy Bypass -File .\add_defender_exclusions.ps1
```

If you build the normal release target (`dist/TelegramTOI/`), close any running
`TelegramTOI.exe` first to avoid Windows file-lock errors on log/session files.

For release builds, run without `TELEGRAMTOI_FAST_BUILD` so compression is
enabled.

### Config location for the packaged app

The source checkout keeps using the repo root for `.env`, `toi_session.session`,
logs and `outputs/`. The **packaged app** stores writable state in a stable user
folder instead of the build output, so a new build won't invalidate the saved
Telegram login session.

Windows: `%APPDATA%\TelegramTOI`
macOS: `~/Library/Application Support/TelegramTOI`
Linux: `${XDG_CONFIG_HOME:-~/.config}/TelegramTOI`

The sign-in screen writes `.env` and `toi_session.session` there; the session
file's permissions are tightened to your user account. Set `TELEGRAMTOI_HOME`
to override the location.

To embed your current repo `.env` into the packaged app, keep `.env` present in
the repo when running:

```bash
uv run pyinstaller TelegramTOI.spec
```

This avoids requiring a separate external config path on first run.

### Changed the model/provider in `.env` but the app still uses the old one

The source checkout and the packaged app read **different** files:

| How you launch | Which `.env` is used |
| --- | --- |
| `uv run toi_gui.py` / `launch_toi_gui.bat` | `<repo>\.env` |
| `TelegramTOI.exe` (desktop shortcut) | `%APPDATA%\TelegramTOI\.env`, then `.env` next to the exe, then the copy bundled at build time |

There is no in-app editor for `OPENAI_MODEL` / `OPENAI_BASE_URL` (the sign-in
screen only writes `TG_API_ID` / `TG_API_HASH`), so edit the file that matches the
way you start the app — or copy the repo file over the packaged one:

```powershell
Copy-Item .env "$env:APPDATA\TelegramTOI\.env" -Force
```

The `.env` inside `dist/TelegramTOI/_internal/` is a build-time snapshot, so it
keeps serving the old model until you rebuild. Close any running
`TelegramTOI.exe` before rebuilding:

```powershell
uv run pyinstaller TelegramTOI.spec
```

For quick testing of new code/config, launch from source instead — it always
picks up the repo `.env`:

```powershell
.\launch_toi_gui.bat
```

### Search stops at "Checking AI connectivity before Telegram scan..."

Before touching Telegram, Magazine search sends one tiny request to your
OpenAI-compatible server. That probe is capped by `OPENAI_CONNECTIVITY_TIMEOUT`
(default `60` seconds) and does **not** retry, so an unavailable backend now
fails with an actionable message and the status bar shows *✗ Search failed*
instead of the app appearing frozen.

Typical causes:

* **HTTP 503** — the server cannot load the selected model (backend down, model
  not pulled, or not enough VRAM). Check `GET <OPENAI_BASE_URL>/models`: entries
  advertise `backend` and `min_vram_gb`. For example `qwen3.8-27b-fp8` needs a
  vLLM backend with ~31 GB VRAM, while `gemma-4-12b-it-qat` runs on llama.cpp
  with ~12 GB.
* **Cold starts** — large local models can take 20–30 s for the first token.
  Raise the limit if your first request is normally slower:
  ```env
  OPENAI_CONNECTIVITY_TIMEOUT=120
  ```
* **Wrong `OPENAI_MODEL` id** — it must match an `id` returned by `/models`.

## How to use Magazine Search
1. Type keywords (e.g., 'National Geographic' or 'finance') in the **Keywords / AI Query** field.
2. The search mode will automatically switch to **Magazine Search**.
3. Choose whether keywords should match the **Magazine name** or **Post content (caption)**. The content option searches Telegram captions; it does not download or read magazine files.
4. Click **Start Search** (AI connectivity is validated first; Telegram channels are scanned only after it succeeds).
5. AI-shortlisted publications are checked against DuckDuckGo's public knowledge API. Newspapers and titles that DuckDuckGo cannot verify as magazines are excluded; verified magazine descriptions are checked against the keywords before a result is shown.
6. Click on any result in the sidebar to copy the link and open it in Telegram.
