# JobSeeker

JobSeeker is a local desktop application built with **Rust + Tauri 2**. Discover jobs, maintain your résumé, shortlist roles, review activity, and record applications in SQLite. The Rust desktop is self-contained and scores discovered jobs locally from your profile keywords. Review imported résumé details before saving. Profile and skill changes refresh local scores automatically. An optional Python worker adds weighted matching, résumé tailoring, LLM QA, and visible browser automation when you need it. 

## Requirements

- Stable Rust (MSVC toolchain on Windows, plus Visual Studio C++ build tools, Windows SDK, and WebView2)
- Linux builds need WebKitGTK 4.1 and GTK development libraries
- Optional worker development and packaging: Python 3.12+ and `uv` (the Windows installer bundles the worker; end users do not need Python)

## Run the desktop

```sh
cargo run --locked -p jobseeker
```

The application embeds its desktop UI (`desktop/ui`, with screens rendered from Rust Maud templates). No development server, Node packages, or Python interpreter are required for the desktop alone. On Windows you can also run `scripts/dev.ps1`.

## Verify and package

```sh
cargo fmt --all -- --check
cargo test --locked --workspace
cargo build --locked --release -p jobseeker
```

For a Windows NSIS installer, install the Tauri 2 CLI (`cargo install tauri-cli --version "^2" --locked`) and run `scripts/package.ps1`. The script runs workspace tests, builds the Python worker with PyInstaller (`cd backend; uv run pyinstaller packaging/autojob-core.spec --noconfirm`), stages the one-folder output (`autojob-core.exe` plus `_internal/`) in `desktop/src-tauri/resources/worker/`, and bundles it into the installer under `bin/`. Use `-SkipTests` to skip the workspace tests or `-SkipWorker` to bundle whatever worker is already staged; `-NoBundle` builds only the release executable. See [desktop guide](docs/NATIVE.md) for data locations, database migration, and worker setup.

## Repository map

| Path | Purpose |
| --- | --- |
| `src/` | Rust core library `jobseeker-core`: SQLite storage, profile/records, discovery, views, worker adapter |
| `desktop/src-tauri/` | Tauri 2 shell: commands, scheduler, events, packaging |
| `desktop/ui/` | Embedded HTML, CSS, and WebView bridge |
| `backend/` | Optional Python worker for essential services: matching, tailoring, LLM calls, and Playwright browser automation |
| `docs/` | Desktop architecture and native setup notes |
| `scripts/` | `dev.ps1` and `package.ps1` |

## Optional Python worker

The desktop works standalone for discovery, local keyword scoring and triage, profile management, shortlisting, manual application tracking (with daily caps enforced), CSV export, and backups. Settings edits the LinkedIn opt-in (with typed acknowledgment), daily caps, working hours, cooldown, boards, and LLM provider/model/budget. Submission is assisted-only: autonomous mode is shown as coming soon and disabled. The optional worker automatically advanced-matches Rust-discovered jobs in the background and a Re-score with worker action is available on each job.

The Windows installer bundles the optional worker as a one-folder PyInstaller build (`bin/autojob-core.exe` with its `_internal/` folder under the installed app's resource directory), and the desktop spawns it automatically at startup when present. The installer does not bundle Playwright Chromium; browser automation first tries bundled Chromium and then falls back to installed Microsoft Edge or Google Chrome. Install Playwright Chromium separately if neither browser is present (`cd backend; uv run playwright install chromium`).

The desktop schedules discovery by default when enabled (`native_schedule`). Desktop-launched workers start with worker discovery disabled (`AUTOJOB_WORKER_DISCOVERY=0`); a standalone worker can opt in to discovery with `AUTOJOB_WORKER_DISCOVERY=1`, and the desktop pauses its own discovery while the worker reports an active crawler. Settings shows worker connection/status errors and scheduler ownership. Submission is assisted-only: autonomous mode is shown as coming soon and disabled.

For tailored resumes, worker matching, and assisted form filling from source, either set `AUTOJOB_PORT` and `AUTOJOB_TOKEN` to an already-running worker, or point `AUTOJOB_WORKER_PATH` at the `autojob-core` sidecar (or place it beside the desktop executable or in the app resource directory, including `bin/`). When an executable is present the desktop spawns it with `--port 0` and `--parent-pid`, reads the `AUTOJOB_READY` handshake in the background, and stops it on exit; set `AUTOJOB_DISABLE_WORKER=1` to disable auto-spawn. Updates are manual for now: use Settings -> Check for updates to open GitHub Releases (CI attaches installers to `v*` tags), download a newer installer, and run it; there is no automatic background updater. See [backend/README.md](backend/README.md) and [docs/NATIVE.md](docs/NATIVE.md).

## Architecture

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the system overview.
