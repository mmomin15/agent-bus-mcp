# ==============================================================================
# agent-bus-mcp v2 installer (Windows PowerShell)
#
# Windows note: AF_UNIX exists on Windows 10+ but native harness sockets are
# usually named pipes, and FIFO is unavailable. The bus therefore runs on the
# durable file doorbell plus polling. Everything else (SQLite WAL, MCP, CLI)
# works normally.
# ==============================================================================

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$BaseDir   = Join-Path $HOME ".agent-bus"
$LibDir    = Join-Path $BaseDir "lib"
$BinDir    = Join-Path $HOME ".local\bin"

$Python = (Get-Command python -ErrorAction SilentlyContinue)
if (-not $Python) { $Python = (Get-Command python3 -ErrorAction SilentlyContinue) }
if (-not $Python) { throw "Python 3.9+ not found on PATH" }

Write-Host "Installing agent-bus-mcp v2"
Write-Host "  python: $($Python.Source)"
Write-Host "  target: $LibDir"

# 1. Self-contained library copy.
New-Item -ItemType Directory -Force -Path $BaseDir, $LibDir, $BinDir,
  (Join-Path $BaseDir "doorbells"), (Join-Path $BaseDir "inbox"),
  (Join-Path $BaseDir "tokens") | Out-Null
$Target = Join-Path $LibDir "agent_bus"
if (Test-Path $Target) { Remove-Item -Recurse -Force $Target }
Copy-Item -Recurse -Force (Join-Path $ScriptDir "src\agent_bus") $Target

# 2. Wrapper.
$Wrapper = Join-Path $BinDir "agent-bus.cmd"
@"
@echo off
set PYTHONPATH=$LibDir;%PYTHONPATH%
"$($Python.Source)" -m agent_bus.cli %*
"@ | Set-Content -Encoding ASCII $Wrapper
Write-Host "CLI: $Wrapper"

# 3. JSON MCP registrations.
function Register-Json($Path, $Label) {
  if (-not (Test-Path $Path)) { return }
  $data = Get-Content -Raw -Path $Path | ConvertFrom-Json
  if (-not $data.PSObject.Properties.Name.Contains("mcpServers")) {
    $data | Add-Member -NotePropertyName mcpServers -NotePropertyValue ([pscustomobject]@{})
  }
  $entry = [pscustomobject]@{
    command = $Python.Source
    args    = @("-m", "agent_bus.server")
    env     = [pscustomobject]@{ PYTHONPATH = $LibDir }
  }
  $data.mcpServers | Add-Member -NotePropertyName "agent-bus" -NotePropertyValue $entry -Force
  $data | ConvertTo-Json -Depth 20 | Set-Content -Encoding UTF8 $Path
  Write-Host "Registered with $Label`: $Path"
}

Register-Json (Join-Path $HOME ".claude.json") "Claude Code"
Register-Json (Join-Path $HOME ".gemini\config\mcp_config.json") "Antigravity"
Register-Json (Join-Path $HOME ".cursor\mcp.json") "Cursor"

# 4. Codex TOML.
$Codex = Join-Path $HOME ".codex\config.toml"
if (Test-Path $Codex) {
  $content = Get-Content -Raw -Path $Codex
  if ($content -notmatch '(?m)^\[mcp_servers\.agent-bus\]') {
    $block = @"

[mcp_servers.agent-bus]
command = "$($Python.Source)"
args = ["-m", "agent_bus.server"]
env = { PYTHONPATH = "$LibDir" }
"@
    Add-Content -Path $Codex -Value $block
    Write-Host "Registered with Codex: $Codex"
  }
}

# 5. Initialize database.
$env:PYTHONPATH = $LibDir
& $Python.Source -c "from agent_bus.db import Database; from agent_bus.platform_info import capabilities; db=Database(); print('Bus initialized:', db.db_path); print('platform:', capabilities()['platform'])"

Write-Host ""
Write-Host "Installation complete."
Write-Host "  agent-bus platform"
Write-Host "  agent-bus agents"
