# TACO 安裝腳本（Windows PowerShell 5.1 以上）
# 用法：雙擊專案最上層的「安裝TACO.bat」。只想看這台電腦缺什麼：安裝TACO.bat -CheckOnly
# 需要的程式、模型寫在 安裝\需求清單.json，Python 套件寫在 requirements.txt；程式有變動時改那兩個檔，這支腳本不用改。
param([switch]$CheckOnly)

$ErrorActionPreference = 'Continue'
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch {}
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root
$M = Get-Content -Raw -Encoding UTF8 (Join-Path $PSScriptRoot '需求清單.json') | ConvertFrom-Json
$HasWinget = [bool](Get-Command winget -ErrorAction SilentlyContinue)

function Say($text, $color = 'Gray') { Write-Host $text -ForegroundColor $color }
function Title($text) { Write-Host ''; Write-Host ('=== ' + $text + ' ===') -ForegroundColor Cyan }
function Ask($question, $default) {
    $a = Read-Host ($question + ' [預設 ' + $default + ']')
    if ([string]::IsNullOrWhiteSpace($a)) { return $default }
    return $a.Trim()
}
function Update-PathFromRegistry {
    $env:Path = [Environment]::GetEnvironmentVariable('Path', 'Machine') + ';' + [Environment]::GetEnvironmentVariable('Path', 'User')
}
function Find-Python {
    # 回傳可用的 python.exe 完整路徑（版本要在需求清單的範圍內），找不到回傳 $null
    $min = [version]$M.python.'最低'; $max = [version]$M.python.'最高'
    $tries = @()
    if (Get-Command py -ErrorAction SilentlyContinue) { foreach ($v in '3.11', '3.12', '3.13') { $tries += , @('py', "-$v") } }
    foreach ($n in 'python', 'python3') { if (Get-Command $n -ErrorAction SilentlyContinue) { $tries += , @($n) } }
    $local = Join-Path $env:LOCALAPPDATA 'Programs\Python'
    if (Test-Path $local) { Get-ChildItem $local -Directory | ForEach-Object { $p = Join-Path $_.FullName 'python.exe'; if (Test-Path $p) { $tries += , @($p) } } }
    foreach ($t in $tries) {
        try {
            $rest = @(); if ($t.Count -gt 1) { $rest = $t[1..($t.Count - 1)] }
            $out = & $t[0] @rest -c "import sys;print(sys.executable);print('%d.%d'%sys.version_info[:2])" 2>$null
            if ($LASTEXITCODE -eq 0 -and $out -and $out.Count -ge 2) {
                $ver = [version]$out[1]
                if ($ver -ge $min -and $ver -le $max) { return $out[0] }
            }
        } catch {}
    }
    return $null
}
function Find-Program($prog) {
    if ($prog.id -eq 'python') { return (Find-Python) }
    foreach ($c in $prog.'指令') { $g = Get-Command $c -ErrorAction SilentlyContinue; if ($g) { return $g.Source } }
    if ($prog.'路徑') { foreach ($p in $prog.'路徑') { $e = [Environment]::ExpandEnvironmentVariables($p); if (Test-Path $e) { return $e } } }
    return $null
}
function Show-Status {
    $rows = @()
    foreach ($p in $M.'程式') {
        $found = Find-Program $p
        $kind = '選用'; if ($p.'必要') { $kind = '必要' }
        $state = '沒有安裝'; if ($found) { $state = '已安裝' }
        $rows += [pscustomobject]@{ 程式 = $p.'名稱'; 類別 = $kind; 狀態 = $state; 位置 = $found }
    }
    $rows | Format-Table -AutoSize | Out-String | Write-Host
    return $rows
}
function Install-Program($prog) {
    Say ('  ' + $prog.'名稱' + '：' + $prog.'用途')
    $opts = '1=自動安裝  2=給我下載網址，我自己裝  3=略過'
    if (-not $HasWinget -or -not $prog.winget) { $opts = '2=給我下載網址，我自己裝  3=略過'; Say '  （這個程式沒辦法自動安裝）' DarkYellow }
    $def = '3'; if ($prog.'必要') { $def = '2'; if ($HasWinget -and $prog.winget) { $def = '1' } }
    $a = Ask ('  要怎麼處理？ ' + $opts) $def
    if ($a -eq '1' -and $HasWinget -and $prog.winget) {
        Say '  自動安裝中（使用 Windows 內建的 winget，代表你同意該程式的授權條款；可能會跳出要求系統管理員權限的視窗）…' Yellow
        winget install --id $prog.winget -e --accept-source-agreements --accept-package-agreements
        Update-PathFromRegistry
        if (Find-Program $prog) { Say '  安裝完成。' Green } else { Say ('  還找不到這個程式。可能要重開這個視窗才抓得到，或改用網址手動安裝：' + $prog.'網址') Yellow }
    } elseif ($a -eq '2') {
        Say ('  下載網址：' + $prog.'網址') Yellow
        try { Start-Process $prog.'網址' } catch {}
        Read-Host '  裝好之後按 Enter 繼續' | Out-Null
        Update-PathFromRegistry
        if (Find-Program $prog) { Say '  找到了。' Green } else { Say '  還是找不到，先繼續；之後裝好再重新執行安裝TACO.bat 即可。' Yellow }
    } else { Say '  略過。' DarkGray }
}

Write-Host ''
Say 'TACO 安裝程式' White
Say ('專案資料夾：' + $Root)
if (-not $HasWinget) { Say '這台電腦沒有 winget（Windows 內建的安裝工具），缺的程式只能給下載網址。' Yellow }

Title '1. 檢查需要的程式'
$rows = Show-Status
try {
    $gpu = & nvidia-smi --query-gpu=name,memory.total --format=csv,noheader 2>$null
    if ($LASTEXITCODE -eq 0 -and $gpu) {
        Say ('顯示卡：' + ($gpu -join '；')) Green
        $mb = [int](($gpu | Select-Object -First 1) -replace '.*,\s*(\d+)\s*MiB.*', '$1')
        if ($mb -lt $M.'顯示卡'.'建議記憶體GB' * 1000) { Say ('顯示卡記憶體比建議的 ' + $M.'顯示卡'.'建議記憶體GB' + ' GB 少，本機模型可能跑不動或很慢。') Yellow }
    } else { throw 'none' }
} catch { Say ('沒有偵測到 NVIDIA 顯示卡。' + $M.'顯示卡'.'說明') Yellow }
if ($CheckOnly) { Say '（只檢查，不安裝。）'; exit 0 }

Title '2. 安裝缺少的程式'
$missing = @($M.'程式' | Where-Object { -not (Find-Program $_) })
if ($missing.Count -eq 0) { Say '都裝好了。' Green }
foreach ($p in ($missing | Where-Object { $_.'必要' })) { Install-Program $p }
$optional = @($missing | Where-Object { -not $_.'必要' -and $_.id -ne 'tailscale' })
if ($optional.Count) { Say ''; Say '以下是選用的程式，不裝也能用：' White; foreach ($p in $optional) { Install-Program $p } }

Title '3. 建立 Python 環境並安裝套件'
$py = Find-Python
$venvPy = Join-Path $Root '.venv\Scripts\python.exe'
if (-not $py -and -not (Test-Path $venvPy)) {
    Say '找不到可用的 Python（需要 3.11 到 3.13），沒辦法繼續。請先安裝 Python 再重新執行安裝TACO.bat。' Red
    Read-Host '按 Enter 結束' | Out-Null; exit 1
}
if (-not (Test-Path $venvPy)) { Say '建立獨立的 Python 環境（.venv）…'; & $py -m venv (Join-Path $Root '.venv') }
Say '安裝 Python 套件（第一次約需幾分鐘，會下載幾百 MB）…'
& $venvPy -m pip install --upgrade pip --quiet
& $venvPy -m pip install -r (Join-Path $Root 'requirements.txt')
if ($LASTEXITCODE -ne 0) { Say '套件安裝有錯誤，請看上面的訊息。修正後可以重新執行安裝TACO.bat。' Red } else { Say '套件安裝完成。' Green }

Title '4. AI 模型（Ollama）'
$ollama = Find-Program ($M.'程式' | Where-Object { $_.id -eq 'ollama' })
if (-not $ollama) { Say '沒有 Ollama，略過模型下載。之後裝好 Ollama 再重新執行安裝TACO.bat。' Yellow }
else {
    $have = (& $ollama list 2>$null | Out-String)
    if ($LASTEXITCODE -ne 0) { Say 'Ollama 還沒啟動。請從開始功能表開啟 Ollama，再重新執行安裝TACO.bat 下載模型。' Yellow }
    else {
        foreach ($m in $M.'模型') {
            if ($have -match [regex]::Escape($m.'名稱')) { Say ('  已有 ' + $m.'名稱') Green; continue }
            $kind = '選用'; $def = 'N'; if ($m.'必要') { $kind = '必要'; $def = 'Y' }
            Say ('  ' + $m.'名稱' + '（' + $kind + '，約 ' + $m.'大小GB' + ' GB）：' + $m.'用途')
            if ((Ask '  要下載嗎？ Y=下載  N=不要' $def) -match '^[Yy]') { & $ollama pull $m.'名稱' }
        }
    }
}

Title '5. 埠號'
Say 'TACO 的網頁介面會開在 http://127.0.0.1:埠號/ 。沒有特別需求就用預設值。'
$cfgFile = Join-Path $Root 'config.json'
$cfg = [pscustomobject]@{}
if (Test-Path $cfgFile) { try { $cfg = Get-Content -Raw -Encoding UTF8 $cfgFile | ConvertFrom-Json } catch {} }
$curPort = 8765; if ($cfg.port) { $curPort = [int]$cfg.port }
while ($true) {
    $port = Ask '要用哪個埠號（1024 到 65535）？' $curPort
    $n = 0
    if (-not [int]::TryParse($port, [ref]$n) -or $n -lt 1024 -or $n -gt 65535) { Say '請輸入 1024 到 65535 之間的數字。' Yellow; continue }
    try { $l = New-Object Net.Sockets.TcpListener([Net.IPAddress]::Loopback, $n); $l.Start(); $l.Stop(); break }
    catch { if ((Ask ('埠號 ' + $n + ' 現在有程式在用（如果是正在執行的 TACO 就沒關係）。還是要用它嗎？ Y / N') 'N') -match '^[Yy]') { break } }
}
$cfg | Add-Member -NotePropertyName port -NotePropertyValue $n -Force

Title '6. 遠端連線（Tailscale，選用）'
Say 'Tailscale 是什麼：它把你的電腦和手機連成一個只有你自己進得去的私人網路。'
Say '開啟後，出門在外也能用手機開 TACO 看分析結果；網址不對外公開，沒登入你帳號的人連不到。'
Say '只在這台電腦上用 TACO 的話，不需要它。'
$ts = $M.'程式' | Where-Object { $_.id -eq 'tailscale' }
$remote = (Ask '需要遠端操作嗎？ Y=需要  N=不需要' 'N') -match '^[Yy]'
if ($remote) {
    if (-not (Find-Program $ts)) { Install-Program $ts } else { Say '  已安裝 Tailscale。' Green }
    Say ''
    Say '  設定步驟：' White
    Say '  1. 開啟 Tailscale，用 Google、Microsoft 或 Apple 帳號登入（免費方案就夠用）。'
    Say '  2. 手機到 App Store 或 Google Play 安裝 Tailscale，登入同一個帳號。'
    Say '  3. 開管理後台 https://login.tailscale.com/admin/dns ，確認 MagicDNS 是開的，再按 Enable HTTPS。'
    Say '  4. 啟動 TACO，到「設定 → 遠端連線」看狀態；變成「已開啟」後用手機掃 QR code。'
    Say '  這些步驟在 TACO 的「設定 → 遠端連線」也看得到，之後隨時可以開關。'
    Read-Host '  看完按 Enter 繼續' | Out-Null
} else { Say '  不開遠端連線。之後想用，到 TACO「設定 → 遠端連線」打開就可以。' }
$cfg | Add-Member -NotePropertyName remote_enabled -NotePropertyValue ([bool]$remote) -Force

Title '7. 程式碼備份到 GitHub（選用，可以之後再設定）'
Say '只有想自己改程式的人才需要：TACO 可以每天把程式碼自動上傳到「你自己的」GitHub 倉庫（不含分析資料和金鑰）。'
Say '只是使用 TACO 的話，直接按 Enter 跳過就好；更新程式用「更新TACO.bat」，跟這裡無關。'
Say '分析資料另外用「設定 → 備份」的資料庫備份，複製到你選的資料夾。'
$git = Get-Command git -ErrorAction SilentlyContinue
$cb = @{}
if ($cfg.code_backup) { $cfg.code_backup.PSObject.Properties | ForEach-Object { $cb[$_.Name] = $_.Value } }
$known = ''
if ($cb['repo']) { $known = [string]$cb['repo'] }
if (-not $git) { Say '這台電腦沒有 Git，先跳過。之後裝好 Git，再到 TACO「設定 → 備份」貼上倉庫網址就可以。' Yellow }
else {
    if ($known) { $repo = Ask '倉庫網址（直接按 Enter 用這個；輸入 N 表示先不設定）' $known }
    else { $repo = Ask '貼上你自己的 GitHub 倉庫網址（要有上傳權限），例如 https://github.com/帳號/倉庫名稱（直接按 Enter 先跳過，之後到「設定 → 備份」再填）' '跳過' }
    $repo = ($repo -replace '\.git$', '').TrimEnd('/')
    if ($repo -match '^https://github\.com/[\w.-]+/[\w.-]+$') {
        if (-not (Test-Path (Join-Path $Root '.git'))) {
            # 用 ZIP 下載的程式沒有版本紀錄：接上倉庫的紀錄，資料夾裡的檔案不會被改動
            Say '這份程式沒有版本紀錄（可能是用 ZIP 下載的），正在接上 GitHub 倉庫的紀錄；可能會跳出 GitHub 登入視窗…' Yellow
            & git -C $Root init -q -b main
            & git -C $Root remote add origin $repo
            & git -C $Root fetch -q origin main
            if ($LASTEXITCODE -eq 0) { & git -C $Root reset -q origin/main; & git -C $Root branch -q --set-upstream-to=origin/main main 2>$null; Say '已接上。' Green }
            else { Say '讀不到那個倉庫（網址打錯、還沒登入、或倉庫是空的）。網址先記下來，之後到「設定 → 備份」按「立即備份」再試。' Yellow }
        }
        $cb['repo'] = $repo
        $cb['auto'] = [bool]((Ask '要每天自動上傳嗎？電腦當時沒開，下次開啟 TACO 會自動補上傳。 Y / N' 'Y') -match '^[Yy]')
        if (-not $cb['time']) { $cb['time'] = '03:00' }
        Say ('已設定：' + $repo) Green
    } elseif ($repo -eq '跳過' -or $repo -match '^[Nn]$') { Say '先不設定。之後到 TACO「設定 → 備份」貼上倉庫網址就可以。' }
    else { Say '這不像 GitHub 倉庫網址，先跳過。之後到 TACO「設定 → 備份」再填。' Yellow }
}
if ($cb.Count) { $cfg | Add-Member -NotePropertyName code_backup -NotePropertyValue $cb -Force }
[IO.File]::WriteAllText($cfgFile, ($cfg | ConvertTo-Json -Depth 8), (New-Object Text.UTF8Encoding($false)))
Say ('設定已寫入 config.json（埠號 ' + $n + '）。') Green

Title '8. 捷徑與自動重開'
$pyw = Join-Path $Root '.venv\Scripts\pythonw.exe'
$ws = New-Object -ComObject WScript.Shell
function New-TacoShortcut($path) {
    $s = $ws.CreateShortcut($path); $s.TargetPath = $pyw; $s.Arguments = '"' + (Join-Path $Root 'app.py') + '"'
    $s.WorkingDirectory = $Root; $s.IconLocation = (Join-Path $Root 'tva.ico'); $s.Description = 'TACO'; $s.Save()
}
New-TacoShortcut (Join-Path $Root 'TACO.lnk')
Say '已建立啟動捷徑 TACO.lnk（在專案資料夾）。' Green
if ((Ask '要在桌面也放一個捷徑嗎？ Y / N' 'Y') -match '^[Yy]') { New-TacoShortcut (Join-Path ([Environment]::GetFolderPath('Desktop')) 'TACO.lnk'); Say '桌面捷徑已建立。' Green }
Say 'Windows 可以每 3 分鐘檢查一次 TACO：開機後自動啟動，意外停掉時自動重新開啟。之後可以在 TACO「設定 → 系統」分別開關。'
if ((Ask '要開啟「開機自動啟動」和「當掉自動重開」嗎？ Y / N' 'Y') -match '^[Yy]') {
    & (Join-Path $Root '.venv\Scripts\python.exe') (Join-Path $Root 'taco_watchdog.pyw') --install
    if ($LASTEXITCODE -eq 0) { Say '已建立 Windows 排程「TACO 自動重開」。' Green } else { Say '排程建立失敗，可以之後到 TACO「設定 → 系統」重新打開開關。' Yellow }
} elseif (-not (Test-Path (Join-Path $Root 'watchdog.json'))) {
    [IO.File]::WriteAllText((Join-Path $Root 'watchdog.json'), '{"enabled": false, "boot": false}', (New-Object Text.UTF8Encoding($false)))
    Say '先不開啟。之後可以到 TACO「設定 → 系統」打開。'
}

Title '完成'
Show-Status | Out-Null
Say '金鑰類的資料（例如 Telegram 推送）不會跟著程式碼過來，請照舊電腦的「機密資料.txt」到 TACO 設定頁重新填。'
Say '舊電腦的分析資料如果要搬過來：把資料庫備份資料夾裡的 output、data、ask_index.sqlite 複製回這個專案資料夾，「設定」資料夾裡的檔案也複製回專案最上層。'
if ((Ask '現在啟動 TACO 嗎？ Y / N' 'Y') -match '^[Yy]') { Start-Process (Join-Path $Root 'TACO.lnk') }
Read-Host '按 Enter 關閉這個視窗' | Out-Null
