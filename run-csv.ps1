# Applies to the jobs in jobs\*.csv with the resume in resume\*.docx tailored to each, from this folder's own copy of the code.
# Options: -TailorOnly (make the tailored resumes only), -DryRun (fill forms, send nothing), -Retry (try failed jobs again),
# -Limit N (at most N jobs), -Parallel N (applications side by side, 1 to 10, default 8), -Fresh (tailor again jobs tailored before).
#   .\run-csv.ps1 -TailorOnly
#   .\run-csv.ps1 -DryRun -Limit 2
#   .\run-csv.ps1 -Parallel 3
param([switch]$TailorOnly, [switch]$DryRun, [switch]$Retry, [int]$Limit = 0, [int]$Parallel = 8, [switch]$Fresh)

$env:Path = "$env:USERPROFILE\.local\bin;$env:Path"
$arguments = @("--project", $PSScriptRoot, "--parallel", $Parallel)
if ($TailorOnly) { $arguments += "--tailor-only" }
if ($DryRun) { $arguments += "--dry-run" }
if ($Retry) { $arguments += "--retry" }
if ($Fresh) { $arguments += "--fresh" }
if ($Limit -gt 0) { $arguments += @("--limit", $Limit) }
uv run --project $PSScriptRoot --python 3.14 aihawk-csv @arguments
