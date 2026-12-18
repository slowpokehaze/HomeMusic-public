# Watchdog переноса музыки: если импорт стоит, а треки не импортируются
# дольше STALL_MIN минут — перезапускает контейнер hub (перезапуск продолжает импорт).
$ErrorActionPreference = 'SilentlyContinue'
$env:Path += ";$env:ProgramFiles\Docker\Docker\resources\bin"
$compose = 'C:\Users\User\HomeMusic-public\docker-compose.yml'
$workdir = 'C:\Users\User\HomeMusic-public'
$stallMin = 15

# 1. Docker жив?
docker info *> $null
if ($LASTEXITCODE -ne 0) { exit 0 }

# 2. Импорт ещё идёт? (состояние и очередь берём из sqlite хаба)
$run = docker exec homemusic_hub python -c "import sqlite3;c=sqlite3.connect('file:/data/hub.sqlite3?mode=ro',uri=True);print(c.execute(\"select count(*) from imports where status='running'\").fetchone()[0])" 2>$null
if ("$run".Trim() -ne '1') { exit 0 }   # импорт завершён/нет — watchdog не нужен

# 3. Есть движение за последние stallMin минут?
$cut = (Get-Date).ToUniversalTime().AddMinutes(-$stallMin).ToString('yyyy-MM-dd\THH:')
$n = (docker logs --since "$stallMin m" homemusic_hub 2>$null | Select-String 'importer.*imported' | Measure-Object).Count
if ($n -gt 0) { exit 0 }                # качается нормально

# 4. Стоит — перезапускаем hub
"$(Get-Date -Format s): импорт стоит $stallMin+ мин ($n треков за период), перезапускаю hub" |
  Add-Content "$workdir\watchdog-import.log"
docker compose -f $compose restart hub
