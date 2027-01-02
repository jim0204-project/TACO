# TACO 安裝腳本（Windows PowerShell 5.1 以上）
# 用法：雙擊專案最上層的「安裝TACO.bat」。只想看這台電腦缺什麼：安裝TACO.bat -CheckOnly
# 需要的程式、模型寫在 安裝\需求清單.json，Python 套件寫在 requirements.txt；程式有變動時改那兩個檔，這支腳本不用改。
param([switch]$CheckOnly, [ValidateSet('', 'zh', 'en')][string]$Lang = '')

$ErrorActionPreference = 'Continue'
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch {}
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root
$M = Get-Content -Raw -Encoding UTF8 (Join-Path $PSScriptRoot '需求清單.json') | ConvertFrom-Json
$HasWinget = [bool](Get-Command winget -ErrorAction SilentlyContinue)

$cfgFile = Join-Path $Root 'config.json'
$cfg = [pscustomobject]@{}
if (Test-Path $cfgFile) { try { $cfg = Get-Content -Raw -Encoding UTF8 $cfgFile | ConvertFrom-Json } catch {} }
if (-not $Lang) {
    # 預設：之前選過的語言，沒有就看 Windows 的顯示語言
    $def = '2'; if ($cfg.lang -eq 'zh' -or (-not $cfg.lang -and (Get-UICulture).Name -like 'zh*')) { $def = '1' }
    if ($CheckOnly) { $a = $def } else { Write-Host ''; $a = Read-Host ('語言 / Language:  1=繁體中文  2=English  [' + $def + ']') }
    if ([string]::IsNullOrWhiteSpace($a)) { $a = $def }
    $Lang = 'zh'; if ($a.Trim() -match '^(2|e)') { $Lang = 'en' }
}
function L($zh, $en) { if ($Lang -eq 'en') { $en } else { $zh } }
function Text($obj, $key) { if ($Lang -eq 'en' -and $obj.($key + '_en')) { $obj.($key + '_en') } else { $obj.$key } }   # 需求清單裡的說明文字
function Say($text, $color = 'Gray') { Write-Host $text -ForegroundColor $color }
function Title($text) { Write-Host ''; Write-Host ('=== ' + $text + ' ===') -ForegroundColor Cyan }
function Ask($question, $default) {
    $a = Read-Host ($question + (L ' [預設 ' ' [default ') + $default + ']')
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
        $kind = (L '選用' 'optional'); if ($p.'必要') { $kind = (L '必要' 'required') }
        $state = (L '沒有安裝' 'missing'); if ($found) { $state = (L '已安裝' 'installed') }
        $rows += [pscustomobject][ordered]@{ (L '程式' 'Program') = $p.'名稱'; (L '類別' 'Type') = $kind; (L '狀態' 'Status') = $state; (L '位置' 'Location') = $found }
    }
    $rows | Format-Table -AutoSize | Out-String | Write-Host
    return $rows
}
function Install-Program($prog) {
    Say ('  ' + $prog.'名稱' + (L '：' ': ') + (Text $prog '用途'))
    $opts = (L '1=自動安裝  2=給我下載網址，我自己裝  3=略過' '1=install automatically  2=give me the download link  3=skip')
    if (-not $HasWinget -or -not $prog.winget) { $opts = (L '2=給我下載網址，我自己裝  3=略過' '2=give me the download link  3=skip'); Say (L '  （這個程式沒辦法自動安裝）' '  (This program can''t be installed automatically)') DarkYellow }
    $def = '3'; if ($prog.'必要') { $def = '2'; if ($HasWinget -and $prog.winget) { $def = '1' } }
    $a = Ask ((L '  要怎麼處理？ ' '  What would you like to do? ') + $opts) $def
    if ($a -eq '1' -and $HasWinget -and $prog.winget) {
        Say (L '  自動安裝中（使用 Windows 內建的 winget，代表你同意該程式的授權條款；可能會跳出要求系統管理員權限的視窗）…' '  Installing with winget, which is built into Windows. This means you accept the program''s license terms; a window asking for administrator rights may appear...') Yellow
        winget install --id $prog.winget -e --accept-source-agreements --accept-package-agreements
        Update-PathFromRegistry
        if (Find-Program $prog) { Say (L '  安裝完成。' '  Installed.') Green } else { Say ((L '  還找不到這個程式。可能要重開這個視窗才抓得到，或改用網址手動安裝：' '  The program still can''t be found. You may need to reopen this window, or install it yourself from: ') + $prog.'網址') Yellow }
    } elseif ($a -eq '2') {
        Say ((L '  下載網址：' '  Download link: ') + $prog.'網址') Yellow
        try { Start-Process $prog.'網址' } catch {}
        Read-Host (L '  裝好之後按 Enter 繼續' '  Press Enter when it is installed') | Out-Null
        Update-PathFromRegistry
        if (Find-Program $prog) { Say (L '  找到了。' '  Found it.') Green } else { Say (L '  還是找不到，先繼續；之後裝好再重新執行安裝TACO.bat 即可。' '  Still not found. Continuing; install it later and run Install-TACO.bat again.') Yellow }
    } else { Say (L '  略過。' '  Skipped.') DarkGray }
}

Write-Host ''
Say (L 'TACO 安裝程式' 'TACO installer') White
Say ((L '專案資料夾：' 'Project folder: ') + $Root)
if (-not $HasWinget) { Say (L '這台電腦沒有 winget（Windows 內建的安裝工具），缺的程式只能給下載網址。' 'This PC has no winget (the installer built into Windows), so only download links can be given for missing programs.') Yellow }

Title (L '1. 檢查需要的程式' '1. Checking required programs')
$rows = Show-Status
try {
    $gpu = & nvidia-smi --query-gpu=name,memory.total --format=csv,noheader 2>$null
    if ($LASTEXITCODE -eq 0 -and $gpu) {
        Say ((L '顯示卡：' 'Graphics card: ') + ($gpu -join '；')) Green
        $mb = [int](($gpu | Select-Object -First 1) -replace '.*,\s*(\d+)\s*MiB.*', '$1')
        if ($mb -lt $M.'顯示卡'.'建議記憶體GB' * 1000) { Say ((L '顯示卡記憶體比建議的 ' 'Video memory is below the recommended ') + $M.'顯示卡'.'建議記憶體GB' + (L ' GB 少，本機模型可能跑不動或很慢。' ' GB. Local models may be slow or not run at all.')) Yellow }
    } else { throw 'none' }
} catch { Say ((L '沒有偵測到 NVIDIA 顯示卡。' 'No NVIDIA graphics card found. ') + (Text $M.'顯示卡' '說明')) Yellow }
if ($CheckOnly) { Say (L '（只檢查，不安裝。）' '(Check only; nothing was installed.)'); exit 0 }

Title (L '2. 安裝缺少的程式' '2. Installing missing programs')
$missing = @($M.'程式' | Where-Object { -not (Find-Program $_) })
if ($missing.Count -eq 0) { Say (L '都裝好了。' 'Everything is installed.') Green }
foreach ($p in ($missing | Where-Object { $_.'必要' })) { Install-Program $p }
$optional = @($missing | Where-Object { -not $_.'必要' -and $_.id -ne 'tailscale' })
if ($optional.Count) { Say ''; Say (L '以下是選用的程式，不裝也能用：' 'The following programs are optional. TACO works without them:') White; foreach ($p in $optional) { Install-Program $p } }

Title (L '3. 建立 Python 環境並安裝套件' '3. Creating the Python environment and installing packages')
$py = Find-Python
$venvPy = Join-Path $Root '.venv\Scripts\python.exe'
if (-not $py -and -not (Test-Path $venvPy)) {
    Say (L '找不到可用的 Python（需要 3.11 到 3.13），沒辦法繼續。請先安裝 Python 再重新執行安裝TACO.bat。' 'No suitable Python was found (3.11 to 3.13 is needed), so installation can''t continue. Install Python, then run Install-TACO.bat again.') Red
    Read-Host (L '按 Enter 結束' 'Press Enter to exit') | Out-Null; exit 1
}
if (-not (Test-Path $venvPy)) { Say (L '建立獨立的 Python 環境（.venv）…' 'Creating a separate Python environment (.venv)...'); & $py -m venv (Join-Path $Root '.venv') }
Say (L '安裝 Python 套件（第一次約需幾分鐘，會下載幾百 MB）…' 'Installing Python packages (a few minutes the first time; downloads several hundred MB)...')
& $venvPy -m pip install --upgrade pip --quiet
& $venvPy -m pip install -r (Join-Path $Root 'requirements.txt')
if ($LASTEXITCODE -ne 0) { Say (L '套件安裝有錯誤，請看上面的訊息。修正後可以重新執行安裝TACO.bat。' 'There were errors installing the packages; see the messages above. Fix them and run Install-TACO.bat again.') Red } else { Say (L '套件安裝完成。' 'Packages installed.') Green }

Title (L '4. AI 模型（Ollama）' '4. AI models (Ollama)')
$ollama = Find-Program ($M.'程式' | Where-Object { $_.id -eq 'ollama' })
if (-not $ollama) { Say (L '沒有 Ollama，略過模型下載。之後裝好 Ollama 再重新執行安裝TACO.bat。' 'Ollama is not installed, so model downloads are skipped. Install Ollama later and run Install-TACO.bat again.') Yellow }
else {
    $have = (& $ollama list 2>$null | Out-String)
    if ($LASTEXITCODE -ne 0) { Say (L 'Ollama 還沒啟動。請從開始功能表開啟 Ollama，再重新執行安裝TACO.bat 下載模型。' 'Ollama is not running. Open it from the Start menu, then run Install-TACO.bat again to download the models.') Yellow }
    else {
        foreach ($m in $M.'模型') {
            if ($have -match [regex]::Escape($m.'名稱')) { Say ((L '  已有 ' '  Already installed: ') + $m.'名稱') Green; continue }
            $kind = (L '選用' 'optional'); $def = 'N'; if ($m.'必要') { $kind = (L '必要' 'required'); $def = 'Y' }
            Say ('  ' + $m.'名稱' + (L '（' ' (') + $kind + (L '，約 ' ', about ') + $m.'大小GB' + (L ' GB）：' ' GB): ') + (Text $m '用途'))
            if ((Ask (L '  要下載嗎？ Y=下載  N=不要' '  Download it? Y=yes  N=no') $def) -match '^[Yy]') { & $ollama pull $m.'名稱' }
        }
    }
}

Title (L '5. 埠號與分析語言' '5. Port and analysis language')
Say (L 'TACO 的網頁介面會開在 http://127.0.0.1:埠號/ 。沒有特別需求就用預設值。' 'The TACO web page opens at http://127.0.0.1:<port>/ . Use the default unless you have a reason not to.')
$curPort = 8765; if ($cfg.port) { $curPort = [int]$cfg.port }
while ($true) {
    $port = Ask (L '要用哪個埠號（1024 到 65535）？' 'Which port (1024 to 65535)?') $curPort
    $n = 0
    if (-not [int]::TryParse($port, [ref]$n) -or $n -lt 1024 -or $n -gt 65535) { Say (L '請輸入 1024 到 65535 之間的數字。' 'Enter a number between 1024 and 65535.') Yellow; continue }
    try { $l = New-Object Net.Sockets.TcpListener([Net.IPAddress]::Loopback, $n); $l.Start(); $l.Stop(); break }
    catch { if ((Ask ((L '埠號 ' 'Port ') + $n + (L ' 現在有程式在用（如果是正在執行的 TACO 就沒關係）。還是要用它嗎？ Y / N' ' is in use (that is fine if it is TACO itself). Use it anyway? Y / N')) 'N') -match '^[Yy]') { break } }
}
$cfg | Add-Member -NotePropertyName port -NotePropertyValue $n -Force
$cfg | Add-Member -NotePropertyName lang -NotePropertyValue $Lang -Force
Say ''
Say (L '摘要、報告和問答要寫成什麼語言？影片是中文或英文都可以，會自動判斷。之後可以在 TACO「設定 → 系統」改。' 'Which language should summaries, reports and answers be written in? Videos can be in Chinese or English; this is detected automatically. You can change it later in Settings > System.')
$curOut = $Lang; if ($cfg.output_lang) { $curOut = $cfg.output_lang }
$def = '1'; if ($curOut -eq 'en') { $def = '2' }
$outLang = 'zh'; if ((Ask (L '分析內容的語言  1=繁體中文  2=English' 'Language of the analysis  1=Traditional Chinese (繁體中文)  2=English') $def) -match '^(2|[Ee])') { $outLang = 'en' }
$cfg | Add-Member -NotePropertyName output_lang -NotePropertyValue $outLang -Force

Title (L '6. 遠端連線（Tailscale，選用）' '6. Remote access (Tailscale, optional)')
Say (L 'Tailscale 是什麼：它把你的電腦和手機連成一個只有你自己進得去的私人網路。' 'What is Tailscale? It connects your PC and phone in a private network that only you can enter.')
Say (L '開啟後，出門在外也能用手機開 TACO 看分析結果；網址不對外公開，沒登入你帳號的人連不到。' 'With it, you can open TACO on your phone when you are away. The address is not public; nobody can connect without signing in to your account.')
Say (L '只在這台電腦上用 TACO 的話，不需要它。' 'If you only use TACO on this PC, you don''t need it.')
$ts = $M.'程式' | Where-Object { $_.id -eq 'tailscale' }
$remote = (Ask (L '需要遠端操作嗎？ Y=需要  N=不需要' 'Do you need remote access? Y=yes  N=no') 'N') -match '^[Yy]'
if ($remote) {
    if (-not (Find-Program $ts)) { Install-Program $ts } else { Say (L '  已安裝 Tailscale。' '  Tailscale is installed.') Green }
    Say ''
    Say (L '  設定步驟：' '  Setup steps:') White
    Say (L '  1. 開啟 Tailscale，用 Google、Microsoft 或 Apple 帳號登入（免費方案就夠用）。' '  1. Open Tailscale and sign in with a Google, Microsoft or Apple account (the free plan is enough).')
    Say (L '  2. 手機到 App Store 或 Google Play 安裝 Tailscale，登入同一個帳號。' '  2. Install Tailscale on your phone from the App Store or Google Play and sign in with the same account.')
    Say (L '  3. 開管理後台 https://login.tailscale.com/admin/dns ，確認 MagicDNS 是開的，再按 Enable HTTPS。' '  3. Open https://login.tailscale.com/admin/dns , check that MagicDNS is on, then press Enable HTTPS.')
    Say (L '  4. 啟動 TACO，到「設定 → 遠端連線」看狀態；變成「已開啟」後用手機掃 QR code。' '  4. Start TACO and check Settings > Remote access. When it is on, scan the QR code with your phone.')
    Say (L '  這些步驟在 TACO 的「設定 → 遠端連線」也看得到，之後隨時可以開關。' '  These steps are also shown in TACO under Settings > Remote access, where you can turn it on or off at any time.')
    Read-Host (L '  看完按 Enter 繼續' '  Press Enter to continue') | Out-Null
} else { Say (L '  不開遠端連線。之後想用，到 TACO「設定 → 遠端連線」打開就可以。' '  Remote access is off. You can turn it on later in Settings > Remote access.') }
$cfg | Add-Member -NotePropertyName remote_enabled -NotePropertyValue ([bool]$remote) -Force

Title (L '7. 程式碼備份到 GitHub（選用，可以之後再設定）' '7. Code backup to GitHub (optional; can be set up later)')
Say (L '只有想自己改程式的人才需要：TACO 可以每天把程式碼自動上傳到「你自己的」GitHub 倉庫（不含分析資料和金鑰）。' 'Only for people who want to change the code: TACO can upload the code to your own GitHub repository every day (analysis data and keys are not included).')
Say (L '只是使用 TACO 的話，直接按 Enter 跳過就好；更新程式用「更新TACO.bat」，跟這裡無關。' 'If you just want to use TACO, press Enter to skip. Updates use Update-TACO.bat and have nothing to do with this.')
Say (L '分析資料另外用「設定 → 備份」的資料庫備份，複製到你選的資料夾。' 'Analysis data is backed up separately: Settings > Backup copies it to a folder you choose.')
$git = Get-Command git -ErrorAction SilentlyContinue
$cb = @{}
if ($cfg.code_backup) { $cfg.code_backup.PSObject.Properties | ForEach-Object { $cb[$_.Name] = $_.Value } }
$known = ''
if ($cb['repo']) { $known = [string]$cb['repo'] }
if (-not $git) { Say (L '這台電腦沒有 Git，先跳過。之後裝好 Git，再到 TACO「設定 → 備份」貼上倉庫網址就可以。' 'Git is not installed, so this step is skipped. Install Git later and enter the repository URL in Settings > Backup.') Yellow }
else {
    if ($known) { $repo = Ask (L '倉庫網址（直接按 Enter 用這個；輸入 N 表示先不設定）' 'Repository URL (press Enter to use this one; type N to skip)') $known }
    else { $repo = Ask (L '貼上你自己的 GitHub 倉庫網址（要有上傳權限），例如 https://github.com/帳號/倉庫名稱（直接按 Enter 先跳過，之後到「設定 → 備份」再填）' 'Paste the URL of your own GitHub repository (you need write access), e.g. https://github.com/account/repository (press Enter to skip; you can add it later in Settings > Backup)') (L '跳過' 'skip') }
    $repo = ($repo -replace '\.git$', '').TrimEnd('/')
    if ($repo -match '^https://github\.com/[\w.-]+/[\w.-]+$') {
        if (-not (Test-Path (Join-Path $Root '.git'))) {
            # 用 ZIP 下載的程式沒有版本紀錄：接上倉庫的紀錄，資料夾裡的檔案不會被改動
            Say (L '這份程式沒有版本紀錄（可能是用 ZIP 下載的），正在接上 GitHub 倉庫的紀錄；可能會跳出 GitHub 登入視窗…' 'This copy has no version history (probably downloaded as a ZIP). Connecting it to the GitHub repository; a GitHub sign-in window may appear...') Yellow
            & git -C $Root init -q -b main
            & git -C $Root remote add origin $repo
            & git -C $Root fetch -q origin main
            if ($LASTEXITCODE -eq 0) { & git -C $Root reset -q origin/main; & git -C $Root branch -q --set-upstream-to=origin/main main 2>$null; Say (L '已接上。' 'Connected.') Green }
            else { Say (L '讀不到那個倉庫（網址打錯、還沒登入、或倉庫是空的）。網址先記下來，之後到「設定 → 備份」按「立即備份」再試。' 'That repository can''t be read (wrong URL, not signed in, or empty). The URL is saved; try again later with Settings > Backup > Back up now.') Yellow }
        }
        $cb['repo'] = $repo
        $cb['auto'] = [bool]((Ask (L '要每天自動上傳嗎？電腦當時沒開，下次開啟 TACO 會自動補上傳。 Y / N' 'Upload automatically every day? If the PC is off at that time, it is done the next time TACO starts. Y / N') 'Y') -match '^[Yy]')
        if (-not $cb['time']) { $cb['time'] = '03:00' }
        Say ((L '已設定：' 'Set: ') + $repo) Green
    } elseif ($repo -in '跳過', 'skip' -or $repo -match '^[Nn]$') { Say (L '先不設定。之後到 TACO「設定 → 備份」貼上倉庫網址就可以。' 'Skipped. You can enter the repository URL later in Settings > Backup.') }
    else { Say (L '這不像 GitHub 倉庫網址，先跳過。之後到 TACO「設定 → 備份」再填。' 'That doesn''t look like a GitHub repository URL, so it is skipped. You can enter it later in Settings > Backup.') Yellow }
}
if ($cb.Count) { $cfg | Add-Member -NotePropertyName code_backup -NotePropertyValue $cb -Force }
[IO.File]::WriteAllText($cfgFile, ($cfg | ConvertTo-Json -Depth 8), (New-Object Text.UTF8Encoding($false)))
Say ((L '設定已寫入 config.json（埠號 ' 'Settings saved to config.json (port ') + $n + (L '）。' ').')) Green

Title (L '8. 捷徑與自動重開' '8. Shortcuts and automatic start')
$pyw = Join-Path $Root '.venv\Scripts\pythonw.exe'
$ws = New-Object -ComObject WScript.Shell
function New-TacoShortcut($path) {
    $s = $ws.CreateShortcut($path); $s.TargetPath = $pyw; $s.Arguments = '"' + (Join-Path $Root 'app.py') + '"'
    $s.WorkingDirectory = $Root; $s.IconLocation = (Join-Path $Root 'tva.ico'); $s.Description = 'TACO'; $s.Save()
}
New-TacoShortcut (Join-Path $Root 'TACO.lnk')
Say (L '已建立啟動捷徑 TACO.lnk（在專案資料夾）。' 'Created the shortcut TACO.lnk in the project folder.') Green
if ((Ask (L '要在桌面也放一個捷徑嗎？ Y / N' 'Put a shortcut on the desktop too? Y / N') 'Y') -match '^[Yy]') { New-TacoShortcut (Join-Path ([Environment]::GetFolderPath('Desktop')) 'TACO.lnk'); Say (L '桌面捷徑已建立。' 'Desktop shortcut created.') Green }
Say (L 'Windows 可以每 3 分鐘檢查一次 TACO：開機後自動啟動，意外停掉時自動重新開啟。之後可以在 TACO「設定 → 系統」分別開關。' 'Windows can check on TACO every 3 minutes: start it after sign-in and reopen it if it stops unexpectedly. Each can be changed later in Settings > System.')
if ((Ask (L '要開啟「開機自動啟動」和「當掉自動重開」嗎？ Y / N' 'Turn on automatic start and automatic restart? Y / N') 'Y') -match '^[Yy]') {
    & (Join-Path $Root '.venv\Scripts\python.exe') (Join-Path $Root 'taco_watchdog.pyw') --install
    if ($LASTEXITCODE -eq 0) { Say (L '已建立 Windows 排程「TACO 自動重開」。' 'Created the Windows scheduled task for TACO.') Green } else { Say (L '排程建立失敗，可以之後到 TACO「設定 → 系統」重新打開開關。' 'The scheduled task could not be created. You can turn it on again later in Settings > System.') Yellow }
} elseif (-not (Test-Path (Join-Path $Root 'watchdog.json'))) {
    [IO.File]::WriteAllText((Join-Path $Root 'watchdog.json'), '{"enabled": false, "boot": false}', (New-Object Text.UTF8Encoding($false)))
    Say (L '先不開啟。之後可以到 TACO「設定 → 系統」打開。' 'Left off. You can turn it on later in Settings > System.')
}

Title (L '完成' 'Done')
Show-Status | Out-Null
Say (L '金鑰類的資料（例如 Telegram 推送）不會跟著程式碼過來，請照舊電腦的「機密資料.txt」到 TACO 設定頁重新填。' 'Keys (such as the Telegram token) do not come with the code. Enter them again in TACO''s settings, using the secrets file (機密資料.txt) on your old PC.')
Say (L '舊電腦的分析資料如果要搬過來：把資料庫備份資料夾裡的 output、data 複製回這個專案資料夾，「設定」資料夾裡的檔案也複製回專案最上層。問答索引會自動重建。' 'To move analysis data from an old PC: copy output and data from the database backup folder into this project folder, and copy the files in its settings folder (設定) into the top of the project folder. The question index is rebuilt automatically.')
if ((Ask (L '現在啟動 TACO 嗎？ Y / N' 'Start TACO now? Y / N') 'Y') -match '^[Yy]') { Start-Process (Join-Path $Root 'TACO.lnk') }
Read-Host (L '按 Enter 關閉這個視窗' 'Press Enter to close this window') | Out-Null
