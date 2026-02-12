# bot.py を仮想環境の Python で実行する（discord 等の依存が入っているため）
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
& "$ProjectRoot\discord_secretary\.venv\Scripts\python.exe" "$ProjectRoot\bot.py" @args
