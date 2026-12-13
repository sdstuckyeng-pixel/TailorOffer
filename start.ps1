# Opens the AIHawk CSV screen: your jobs from jobs\*.csv in a table, tailoring and applying as you watch.
# Keys: o open the job in the browser · b fill up to 10 one-page forms at once (you check each and press Submit) · n next job · Space select · t tailor · r tailor failed ones again
#       s mark sent · z mark closed · w close browser · c / Enter changes · p PDF · l link · e settings (API key) · q quit
#       j scrape Jobright (Space ticks several profiles, Enter scrapes them together; or make a profile) · f switch the job list (your CSVs, or a scrape's platform file)
#       m auto mode, then: d dry run (fill, do not send) · a apply · k cancel a job · +/- how many at a time · x stop
# In the browser: Alt+D resume · Alt+F field · Alt+A whole page · Alt+S applied · Alt+N next job
# Your answers and Gmail are set in the original screen: .\run-app.ps1
param([int]$Parallel = 8)
$env:Path = "$env:USERPROFILE\.local\bin;$env:Path"
uv run --project $PSScriptRoot --python 3.14 aihawk-csv --project $PSScriptRoot --ui --parallel $Parallel
