# Tauri 2 desktop guide

## Architecture

The `jobseeker` binary hosts one local WebView. Its Rust commands render escaped Maud HTML for the entire application shell, sidebar, screens, and dialogs; mutate SQLite state; and extract text from user-selected files. A small JavaScript bridge handles forms, keyboard shortcuts, dialogs, navigation, theme and sidebar state, command palette filtering, job detail tabs, onboarding steps, and Tauri events. The WebView has no generic filesystem or shell commands. Rust owns the board clients and optional worker connection. See [ARCHITECTURE.md](ARCHITECTURE.md).

The default Cargo feature embeds `desktop/ui`. Rebuild after changing those files. `desktop/ui/index.html` and `boot.js` provide the minimal scaffold and pre-paint theme/sidebar bootstrap; `app.css` holds the shared screen styles with self-hosted `fonts/` (Petrona, Figtree, JetBrains Mono), and `bridge.js` wires interactions to the Rust IPC commands. There is no inline script or style, so the CSP stays strict. Run `cargo run --locked -p jobseeker` from the repository root. Use `cargo fmt --all -- --check` and `cargo test --workspace --locked` to check the workspace.

## Upgrading and choosing data

Close the old app and back up your data before migration. Windows uses `%LOCALAPPDATA%` as the base directory. Other systems use `$HOME` if `LOCALAPPDATA` is unset.

- The desktop selects `JobSeekerNative/data/autojob.db` if the previous Rust app created it. Otherwise it uses `JobSeeker/data/autojob.db`, the original Windows desktop location.
- If both exist, the native database takes precedence. The application leaves the other database alone. It never merges records between databases.
- `AUTOJOB_DATA_DIR` selects a directory, and `AUTOJOB_DB_PATH` selects a filename within it or an absolute database path. Settings shows the active path.
- A fresh database uses the schema in `src/schema.sql`. Existing databases must contain the schema revision marker (`alembic_version` row `3a832ea95481`). Opening the database enables foreign keys and WAL and adds the native discovery ledger if missing.
- Settings creates SQLite backups beside the database. These contain personal information. Back up external résumé PDFs and screenshots separately. To restore, close the application and point `AUTOJOB_DB_PATH` at a working copy of the backup.

To test without your existing data, open a new PowerShell session at the root and run:

```powershell
$env:AUTOJOB_DATA_DIR = Join-Path $env:TEMP ([guid]::NewGuid().ToString())
$env:AUTOJOB_DB_PATH = "autojob.db"
cargo run --locked -p jobseeker
```

## Everyday use

1. Complete the first seven Profile fields. Choose a text-based PDF or UTF-8 TXT file up to 5 MB. Review suggested contact details, links, summary and skill keywords. Existing values are unchecked by default. When there is no summary heading, you can opt to copy the full text. Only saving the profile changes SQLite. Scanned images require OCR elsewhere. Skill keywords affect local matching and do not create proficiency records. Add education, skills, projects, jobs, bullets, certifications, and answers in their own sections. List fields take JSON string arrays.
2. Review the bundled companies in Settings. Enter a company and its provider-specific token to add or update a board. The registry combines overrides with the bundled companies.
3. Select **Discover jobs** to check Greenhouse, Lever, and Ashby. Scheduling is off initially. Sweep interval and daily company limit are editable in Settings (default 5 minutes, 50 companies, including failed or empty requests). A sweep may use the full allowance. Each company gets one slot per local calendar day and previously unchecked boards go first. Discovered jobs are filtered against your exclude titles and scored locally in Rust from profile summary, skills, target roles, and remote preference, with match reasons stored on each job. Saving your profile or changing a skill refreshes local scores and filters while preserving manual decisions and worker results.
4. Filter Jobs by title, company, location, stage, board, score, or remote status. Shortlisting moves a role to Review. After applying yourself, use **Record manual application**. That action writes a history entry and enforces the same overall, ATS, and LinkedIn daily caps as the worker.
5. Applications shows history, answers, audit timelines, and available PNG screenshots. Review shows pending approvals. Runs shows audit events with pagination, and its detail view shows the full timeline. Settings edits the LinkedIn lane opt-in (with the typed acknowledgment), daily caps, working hours, company cooldown, LLM provider/model/monthly budget, and company boards. Submission is assisted-only; autonomous mode is shown as coming soon and disabled. Settings also has Check for updates (opens GitHub Releases) and shows worker connection/failure details. The app checks SQLite for committed changes every three seconds. Discovery also emits native start and finish events. CSV export writes beside the database. Timestamps use UTC in storage. Displayed times, CSV timestamps, daily limits and discovery days use the computer's local time.
6. Use Ctrl+K or Cmd+K for quick actions. The app starts in light mode. Switch themes in the sidebar or Settings. Click the wordmark to collapse the sidebar. Use the dashboard calendar to set the end of the discovery chart and click the month to return to today. Theme and sidebar choices are stored locally. Onboarding is available from the empty dashboard and guides you through resume import, contact details, links and preferences.

## Optional Python worker

The desktop can connect to the optional Python worker (`backend/`) for weighted matching, tailoring, browser automation, and assisted submission, and use it automatically when an executable is available:

- Place `autojob-core.exe` (or `autojob-core` on Unix) beside the desktop executable or in the app resource directory (including its `bin/` subdirectory, where the Windows installer places the bundled worker), or set `AUTOJOB_WORKER_PATH` to its path. The Windows installer bundles a one-folder PyInstaller worker as `bin/autojob-core.exe` with a sibling `bin/_internal/` folder, so it works without a separate Python install. At startup the desktop spawns it with `--data-dir`, `--host 127.0.0.1`, `--port 0`, and `--parent-pid`, then reads the `AUTOJOB_READY` handshake line in the background. The child is stopped when the desktop exits. Set `AUTOJOB_DISABLE_WORKER=1` to disable auto-spawn.
- Playwright Chromium is not bundled in the installer. Browser automation tries bundled Chromium first and falls back to installed Microsoft Edge or Google Chrome; install Playwright Chromium separately when developing from source (`cd backend; uv run playwright install chromium`).
- Alternatively, run the worker yourself against the same SQLite file and set `AUTOJOB_PORT` and `AUTOJOB_TOKEN` in the desktop process environment. Keep the secret out of source control. The desktop owns discovery by default. To schedule discovery in a standalone worker, set `AUTOJOB_WORKER_DISCOVERY=1` in that worker's environment. The desktop pauses discovery while checking an external worker at startup and whenever it reports an active crawler. Desktop-launched workers always start with their crawler disabled.

Rust sends authenticated requests to fixed endpoints on `127.0.0.1`. It does not send the token to the WebView. The Runs screen exposes browser status, launch, and close controls. Jobs can request advanced re-scoring, tailoring, and assisted form filling. The worker automatically advanced-matches Rust-discovered jobs in the background and the desktop shows a Re-score with worker action. Approval and Cancel run are available; cancellation closes the application page while keeping the automation browser open and restores the job for retry. Approval resumes the paused run, and the app only marks an application SUBMITTED after detecting real confirmation text or a receipt from the ATS; otherwise it pauses for review without a fake receipt. Submission is assisted-only; autonomous mode is coming soon and disabled. Both sides read the persisted settings row: submission mode, LinkedIn opt-in, daily caps, working hours, company cooldown, and LLM provider, fast/strong models, and monthly budget. The worker enforces these gates before submission and records estimated spend against the budget. Enter provider API keys through the worker's OS keyring endpoint; keys are never stored in SQLite or rendered into the WebView.

The desktop displays persisted activity and reads attachments within the database directory tree. PDF previews show extracted text. Transient worker WebSocket frames and external attachment paths are not displayed.

## Windows distribution

From a Windows MSVC developer shell with stable Rust, the Tauri 2 CLI (`cargo install tauri-cli --version "^2" --locked`), and Python 3.12 + `uv`, run `scripts/package.ps1` to build the NSIS installer. The script runs workspace tests, builds the worker from `backend/` with `uv run pyinstaller packaging/autojob-core.spec --noconfirm`, stages the one-folder output (`autojob-core.exe` and `_internal/`) in `desktop/src-tauri/resources/worker/` after clearing stale staged files, and runs `cargo tauri build --bundles nsis -- --locked`. Tauri's bundle resource map copies that directory into `bin/` under the install directory, so the desktop finds the worker through its `resource_dir/bin` lookup and PyInstaller finds `_internal/` beside the executable. Use `-SkipTests` to skip workspace tests, `-SkipWorker` to skip rebuilding/staging the worker and bundle whatever is already staged, or `-NoBundle` to build only `target/release/jobseeker.exe`.

The workspace output is under `target/release`; the NSIS installer is written to `target/release/bundle/nsis/`. The installer uses WebView2, bundles the Python worker, and does not bundle Playwright Chromium (install it separately for browser automation). It also sets the window's small and large icons explicitly from the embedded application icon at startup and refreshes Explorer's icon cache after installing, so taskbar and shortcut icons update instead of showing a cached previous icon. Signing is not configured, and updates are manual: download a newer installer from GitHub Releases. CI (`.github/workflows/ci.yml`) runs the Rust and Python checks plus `scripts/package.ps1 -SkipTests` on pull requests and pushes to `main`, uploads the installer as an artifact, and attaches it to GitHub Releases for `v*` tags.

An x64 GNU cross-build needs the matching `WebView2Loader.dll` next to `jobseeker.exe`. Keep the two files together and use an approved Windows environment.
