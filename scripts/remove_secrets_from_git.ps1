param(
    [switch]$NoCommit
)

$ErrorActionPreference = "Stop"

Write-Host "== Remove sensitive files from Git index =="

# Ensure this script runs from repo root regardless of current directory
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = Resolve-Path (Join-Path $ScriptDir "..")
Set-Location $RepoRoot

git rev-parse --is-inside-work-tree | Out-Null

# Remove tracked secrets from index only (keep local files)
git rm -r --cached --ignore-unmatch "discord_secretary/.venv"
git rm --cached --ignore-unmatch ".env"
git rm --cached --ignore-unmatch "google_token.json"
git rm --cached --ignore-unmatch "credentials.json"
git rm --cached --ignore-unmatch client_secret_*.json

if (-not $NoCommit) {
    git add .gitignore
    git commit -m "chore(security): stop tracking secrets and venv"
}

Write-Host ""
Write-Host "Done."
Write-Host "Next:"
Write-Host "  1) Rotate leaked tokens/secrets immediately"
Write-Host "  2) Push again: git push -u origin main"

