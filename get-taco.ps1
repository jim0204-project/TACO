# 從 GitHub 下載最新版的 TACO 並安裝，或更新已經安裝的 TACO。不需要 Git、不需要登入 GitHub。
# 「下載並安裝TACO.bat」會先抓最新的這個檔再執行；「更新TACO.bat」用 -Update 執行。
param(
    [string]$Dir = '',                 # 安裝資料夾；空白＝詢問
    [switch]$Update,                   # 更新這個檔所在的 TACO
    [ValidateSet('', 'zh', 'en')][string]$Lang = '',   # 空白＝看設定或 Windows 語言（更新），或詢問（安裝）
    [switch]$NoInstall,                # 只下載，不接著安裝（測試用）
    [string]$Url = 'https://github.com/jim0204-project/TACO/archive/refs/heads/main.zip'
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'   # Windows PowerShell 的進度列會讓下載慢很多
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch {}
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
if (-not $Lang) {
    $old = $null
    if ($Update) { try { $old = (Get-Content -Raw -Encoding UTF8 (Join-Path $PSScriptRoot 'config.json') | ConvertFrom-Json).lang } catch {} }
    $def = '2'; if ($old -eq 'zh' -or (-not $old -and (Get-UICulture).Name -like 'zh*')) { $def = '1' }
    $a = ''; if (-not $Update -and -not $NoInstall) { $a = Read-Host ('語言 / Language:  1=繁體中文  2=English  [' + $def + ']') }
    if ([string]::IsNullOrWhiteSpace($a)) { $a = $def }
    $Lang = 'zh'; if ($a.Trim() -match '^(2|e)') { $Lang = 'en' }
}
function L($zh, $en) { if ($Lang -eq 'en') { $en } else { $zh } }
function Say($t, $c = 'Gray') { Write-Host $t -ForegroundColor $c }
function Stop-Here($t) { Say ''; Say $t Red; if (-not $NoInstall) { Read-Host (L '按 Enter 關閉' 'Press Enter to close') | Out-Null }; exit 1 }

function Get-Latest($target) {
    # 下載最新版 ZIP，解壓縮後蓋到 $target。不會刪除任何檔案，也不動使用者自己的詞彙表和設定。
    $tmp = Join-Path $env:TEMP ('taco_' + [guid]::NewGuid().ToString('N').Substring(0, 8))
    New-Item -ItemType Directory -Force $tmp | Out-Null
    try {
        Say (L '下載最新版…' 'Downloading the latest version...')
        Invoke-WebRequest -UseBasicParsing -Uri $Url -OutFile (Join-Path $tmp 'taco.zip')
        Expand-Archive -LiteralPath (Join-Path $tmp 'taco.zip') -DestinationPath (Join-Path $tmp 'x')
        $src = Get-ChildItem (Join-Path $tmp 'x') -Directory | Select-Object -First 1
        if (-not $src -or -not (Test-Path (Join-Path $src.FullName 'app.py'))) { throw (L '下載到的內容不是 TACO' 'The download is not TACO') }
        if (Test-Path (Join-Path $target 'glossary.json')) { Remove-Item (Join-Path $src.FullName 'glossary.json') -ErrorAction SilentlyContinue }
        New-Item -ItemType Directory -Force $target | Out-Null
        Copy-Item -Path (Join-Path $src.FullName '*') -Destination $target -Recurse -Force
    } finally { Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue }
}

Say ''
if ($Update) {
    $Root = $PSScriptRoot; if ($Dir) { $Root = $Dir }
    Say ((L '更新 TACO：' 'Updating TACO: ') + $Root) White
    if (-not (Test-Path (Join-Path $Root 'app.py'))) { Stop-Here (L '這個資料夾裡沒有 TACO。' 'TACO is not in this folder.') }
    try {
        if ((Test-Path (Join-Path $Root '.git')) -and (Get-Command git -ErrorAction SilentlyContinue)) {
            $ErrorActionPreference = 'Continue'
            & git -C $Root pull --ff-only
            if ($LASTEXITCODE -ne 0) { throw (L 'git pull 沒有成功，請看上面的訊息' 'git pull did not succeed; see the messages above') }
            $ErrorActionPreference = 'Stop'
        } else { Get-Latest $Root }
    } catch { Stop-Here ((L '更新失敗：' 'Update failed: ') + $_.Exception.Message + (L '。原本的 TACO 還可以照常使用。' '. Your current TACO still works.')) }
    $py = Join-Path $Root '.venv\Scripts\python.exe'
    if (-not $NoInstall) {
        if (Test-Path $py) {
            Say (L '更新 Python 套件…' 'Updating Python packages...')
            $ErrorActionPreference = 'Continue'
            & $py -m pip install --quiet -r (Join-Path $Root 'requirements.txt')
            if ($LASTEXITCODE -ne 0) { Stop-Here (L '程式已更新，但套件安裝有錯誤，請看上面的訊息。' 'TACO was updated, but there were errors installing packages; see the messages above.') }
        } else { Say (L '還沒安裝過，請執行「安裝TACO.bat」。' 'TACO has not been installed yet. Run Install-TACO.bat.') Yellow }
    }
    Say (L '更新完成。從系統匣結束 TACO 再重新開啟，就會使用新版。' 'Update finished. Quit TACO from the system tray and open it again to use the new version.') Green
    if (-not $NoInstall) { Read-Host (L '按 Enter 關閉' 'Press Enter to close') | Out-Null }
    exit 0
}

Say (L 'TACO 下載與安裝' 'Download and install TACO') White
Say (L '會從 GitHub 下載最新版，接著檢查這台電腦需要哪些程式，每一項都會先問過你。' 'This downloads the latest version from GitHub and then checks which programs this PC needs. It asks before installing each one.')
if (-not $Dir) {
    $def = Join-Path $env:SystemDrive '\TACO'
    Say (L '分析結果也會存在這個資料夾，請選空間夠的磁碟（AI 模型另外需要約 10 到 17 GB）。' 'Results are stored in this folder too, so pick a drive with enough space (AI models need another 10 to 17 GB).')
    $Dir = Read-Host ((L '要安裝到哪個資料夾？ [預設 ' 'Which folder should TACO be installed in? [default ') + $def + ']')
    if ([string]::IsNullOrWhiteSpace($Dir)) { $Dir = $def }
}
$Dir = $Dir.Trim().Trim('"')
if (-not [IO.Path]::IsPathRooted($Dir)) { Stop-Here (L '請輸入完整路徑，例如 D:\TACO' 'Enter a full path, for example D:\TACO') }
$has = Test-Path (Join-Path $Dir 'app.py')
if (-not $has -and (Test-Path $Dir) -and (Get-ChildItem -Force $Dir | Select-Object -First 1)) { Stop-Here ((L '資料夾 ' 'The folder ') + $Dir + (L ' 裡已經有其他檔案，請換一個空的資料夾。' ' already contains other files. Choose an empty folder.')) }
if ($has) { Say (L '這個資料夾已經有 TACO，會更新成最新版；分析結果和設定都會保留。' 'TACO is already in this folder and will be updated. Your results and settings are kept.') Yellow }
try { Get-Latest $Dir } catch { Stop-Here ((L '下載失敗：' 'Download failed: ') + $_.Exception.Message + (L '。請確認網路，再重新執行一次。' '. Check your connection and try again.')) }
Say ((L '已下載到 ' 'Downloaded to ') + $Dir) Green
if ($NoInstall) { exit 0 }
$inst = Get-ChildItem $Dir -Directory | ForEach-Object { Join-Path $_.FullName 'install.ps1' } | Where-Object { Test-Path $_ } | Select-Object -First 1
& powershell -NoProfile -ExecutionPolicy Bypass -File $inst -Lang $Lang
