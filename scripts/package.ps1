# Build from a Windows MSVC developer shell with stable Rust, the Tauri 2 CLI,
# and (unless -SkipWorker) Python 3.12 + uv for the bundled worker.
param(
    [switch]$NoBundle,
    [switch]$SkipTests,
    [switch]$SkipWorker
)
$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot
$workerResourceDir = Join-Path $repoRoot "desktop\src-tauri\resources\worker"

Push-Location $repoRoot
try {
    if (-not $SkipTests) {
        cargo test --locked --workspace
        if ($LASTEXITCODE -ne 0) { throw "Workspace tests failed" }
    }

    if (-not $SkipWorker) {
        $backendDir = Join-Path $repoRoot "backend"
        Push-Location $backendDir
        try {
            uv run pyinstaller packaging/autojob-core.spec --noconfirm
            if ($LASTEXITCODE -ne 0) { throw "Worker build failed (pyinstaller exited with $LASTEXITCODE)" }
        } finally {
            Pop-Location
        }

        $workerDist = Join-Path $repoRoot "backend\dist\autojob-core"
        $workerExe = Join-Path $workerDist "autojob-core.exe"
        if (-not (Test-Path -LiteralPath $workerExe -PathType Leaf)) {
            throw "Worker executable not found at $workerExe. Build the worker first with 'cd backend; uv sync --group dev; uv run pyinstaller packaging/autojob-core.spec --noconfirm' or omit -SkipWorker."
        }

        # Replace any previously staged worker, keeping the tracked placeholder.
        New-Item -ItemType Directory -Force -Path $workerResourceDir | Out-Null
        Get-ChildItem -LiteralPath $workerResourceDir -Force |
            Where-Object { $_.Name -ne ".gitkeep" } |
            Remove-Item -Recurse -Force
        Get-ChildItem -LiteralPath $workerDist -Force | ForEach-Object {
            Copy-Item -LiteralPath $_.FullName -Destination $workerResourceDir -Recurse -Force
        }

        $stagedExe = Join-Path $workerResourceDir "autojob-core.exe"
        if (-not (Test-Path -LiteralPath $stagedExe -PathType Leaf)) {
            throw "Failed to stage worker executable at $stagedExe"
        }
        $internalDir = Join-Path $workerResourceDir "_internal"
        if (-not (Test-Path -LiteralPath $internalDir -PathType Container)) {
            throw "Worker package is missing its _internal directory at $internalDir"
        }
    } else {
        New-Item -ItemType Directory -Force -Path $workerResourceDir | Out-Null
        $placeholder = Join-Path $workerResourceDir ".gitkeep"
        if (-not (Test-Path -LiteralPath $placeholder -PathType Leaf)) {
            New-Item -ItemType File -Force -Path $placeholder | Out-Null
        }
        Write-Warning "-SkipWorker set: bundling whatever worker files are already staged in $workerResourceDir."
    }

    if ($NoBundle) {
        cargo build --release --locked -p jobseeker
        if ($LASTEXITCODE -ne 0) { throw "Desktop build failed" }
    } else {
        Push-Location (Join-Path $repoRoot "desktop")
        try {
            cargo tauri build --bundles nsis -- --locked
            if ($LASTEXITCODE -ne 0) { throw "Desktop installer build failed" }
        } finally {
            Pop-Location
        }
    }
} finally {
    Pop-Location
}
