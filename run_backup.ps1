param(
    [Parameter(Mandatory = $true)][string]$KnowledgeBase,
    [string]$Folder,
    [string]$Output,
    [ValidateRange(1, 3)][int]$Concurrency = 3
)

Set-Location -LiteralPath $PSScriptRoot
$logDir = Join-Path $PSScriptRoot ".ima-native\backup-logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$log = Join-Path $logDir ("backup-" + (Get-Date -Format "yyyyMMdd-HHmmss") + ".log")
Get-ChildItem -LiteralPath $logDir -Filter *.log |
    Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-30) } |
    Remove-Item -ErrorAction SilentlyContinue
$python = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $python)) {
    Write-Error "Missing $python"
    exit 1
}
$pyArgs = @((Join-Path $PSScriptRoot "ima_desktop.py"), "test", "--backup",
    "--knowledge-base", $KnowledgeBase, "--concurrency", $Concurrency)
if ($Folder) { $pyArgs += @("--folder", $Folder) }
if ($Output) { $pyArgs += @("--output", $Output) }
Write-Host "IMA backup started $(Get-Date -Format o); log: $log"
& $python @pyArgs 2>&1 | Tee-Object -FilePath $log
Write-Host "IMA backup finished $(Get-Date -Format o) with exit code $LASTEXITCODE"
exit $LASTEXITCODE
