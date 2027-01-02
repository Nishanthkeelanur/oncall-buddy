# Runs the four approaches one after another, printing each case as it is scored.
# -u keeps Python from buffering, so the terminal shows progress live.
$ErrorActionPreference = "Stop"
$approaches = @("single", "team", "team_labelled", "team_code")
foreach ($approach in $approaches) {
    Write-Host ""
    Write-Host "================ $approach : 11 cases x 5 runs, started $(Get-Date -Format HH:mm:ss) ================"
    uv run python -u -m buddy eval --approach $approach --repeats 5
    Write-Host "================ $approach finished $(Get-Date -Format HH:mm:ss) ================"
}
Write-Host ""
Write-Host "All four finished."
