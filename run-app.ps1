# The AIHawk screen from this folder's own copy of the code: for the key, the answers and the mailbox (e, then Your mail).
# Unlike run.ps1, it does not download the original app again, so the changes made here stay.
$env:Path = "$env:USERPROFILE\.local\bin;$env:Path"
uv run --project $PSScriptRoot --python 3.14 aihawk
