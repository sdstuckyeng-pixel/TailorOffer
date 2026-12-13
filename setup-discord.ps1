# Connects your own Discord bot: job sites' emailed codes and links are then asked for in a Discord message, and you reply there.
$env:Path = "$env:USERPROFILE\.local\bin;$env:Path"
uv run --project $PSScriptRoot --python 3.14 aihawk-csv --project $PSScriptRoot --setup-discord
