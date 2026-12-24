# 從 GitHub 下載最新版的 TACO 並安裝，或更新已經安裝的 TACO。不需要 Git、不需要登入 GitHub。
# 「下載並安裝TACO.bat」會先抓最新的這個檔再執行；「更新TACO.bat」用 -Update 執行。
param(
    [string]$Dir = '',                 # 安裝資料夾；空白＝詢問
    [switch]$Update,                   # 更新這個檔所在的 TACO
    [switch]$NoInstall,                # 只下載，不接著安裝（測試用）
    [string]$Url = 'https://github.com/jim0204-project/TACO/archive/refs/heads/main.zip'
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'   # Windows PowerShell 的進度列會讓下載慢很多
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch {}
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
function Say($t, $c = 'Gray') { Write-Host $t -ForegroundColor $c }
function Stop-Here($t) { Say ''; Say $t Red; if (-not $NoInstall) { Read-Host '按 Enter 關閉' | Out-Null }; exit 1 }

function Get-Latest($target) {
    # 下載最新版 ZIP，解壓縮後蓋到 $target。不會刪除任何檔案，也不動使用者自己的詞彙表和設定。
    $tmp = Join-Path $env:TEMP ('taco_' + [guid]::NewGuid().ToString('N').Substring(0, 8))
    New-Item -ItemType Directory -Force $tmp | Out-Null
    try {
        Say '下載最新版…'
        Invoke-WebRequest -UseBasicParsing -Uri $Url -OutFile (Join-Path $tmp 'taco.zip')
        Expand-Archive -LiteralPath (Join-Path $tmp 'taco.zip') -DestinationPath (Join-Path $tmp 'x')
        $src = Get-ChildItem (Join-Path $tmp 'x') -Directory | Select-Object -First 1
        if (-not $src -or -not (Test-Path (Join-Path $src.FullName 'app.py'))) { throw '下載到的內容不是 TACO' }
        if (Test-Path (Join-Path $target 'glossary.json')) { Remove-Item (Join-Path $src.FullName 'glossary.json') -ErrorAction SilentlyContinue }
        New-Item -ItemType Directory -Force $target | Out-Null
        Copy-Item -Path (Join-Path $src.FullName '*') -Destination $target -Recurse -Force
    } finally { Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue }
}

Say ''
if ($Update) {
    $Root = $PSScriptRoot; if ($Dir) { $Root = $Dir }
    Say ('更新 TACO：' + $Root) White
    if (-not (Test-Path (Join-Path $Root 'app.py'))) { Stop-Here '這個資料夾裡沒有 TACO。' }
    try {
        if ((Test-Path (Join-Path $Root '.git')) -and (Get-Command git -ErrorAction SilentlyContinue)) {
            $ErrorActionPreference = 'Continue'
            & git -C $Root pull --ff-only
            if ($LASTEXITCODE -ne 0) { throw 'git pull 沒有成功，請看上面的訊息' }
            $ErrorActionPreference = 'Stop'
        } else { Get-Latest $Root }
    } catch { Stop-Here ('更新失敗：' + $_.Exception.Message + '。原本的 TACO 還可以照常使用。') }
    $py = Join-Path $Root '.venv\Scripts\python.exe'
    if (-not $NoInstall) {
        if (Test-Path $py) {
            Say '更新 Python 套件…'
            $ErrorActionPreference = 'Continue'
            & $py -m pip install --quiet -r (Join-Path $Root 'requirements.txt')
            if ($LASTEXITCODE -ne 0) { Stop-Here '程式已更新，但套件安裝有錯誤，請看上面的訊息。' }
        } else { Say '還沒安裝過，請執行「安裝TACO.bat」。' Yellow }
    }
    Say '更新完成。從系統匣結束 TACO 再重新開啟，就會使用新版。' Green
    if (-not $NoInstall) { Read-Host '按 Enter 關閉' | Out-Null }
    exit 0
}

Say 'TACO 下載與安裝' White
Say '會從 GitHub 下載最新版，接著檢查這台電腦需要哪些程式，每一項都會先問過你。'
if (-not $Dir) {
    $def = Join-Path $env:SystemDrive '\TACO'
    Say '分析結果也會存在這個資料夾，請選空間夠的磁碟（AI 模型另外需要約 10 到 17 GB）。'
    $Dir = Read-Host ('要安裝到哪個資料夾？ [預設 ' + $def + ']')
    if ([string]::IsNullOrWhiteSpace($Dir)) { $Dir = $def }
}
$Dir = $Dir.Trim().Trim('"')
if (-not [IO.Path]::IsPathRooted($Dir)) { Stop-Here '請輸入完整路徑，例如 D:\TACO' }
$has = Test-Path (Join-Path $Dir 'app.py')
if (-not $has -and (Test-Path $Dir) -and (Get-ChildItem -Force $Dir | Select-Object -First 1)) { Stop-Here ('資料夾 ' + $Dir + ' 裡已經有其他檔案，請換一個空的資料夾。') }
if ($has) { Say '這個資料夾已經有 TACO，會更新成最新版；分析結果和設定都會保留。' Yellow }
try { Get-Latest $Dir } catch { Stop-Here ('下載失敗：' + $_.Exception.Message + '。請確認網路，再重新執行一次。') }
Say ('已下載到 ' + $Dir) Green
if ($NoInstall) { exit 0 }
$inst = Get-ChildItem $Dir -Directory | ForEach-Object { Join-Path $_.FullName 'install.ps1' } | Where-Object { Test-Path $_ } | Select-Object -First 1
& powershell -NoProfile -ExecutionPolicy Bypass -File $inst
