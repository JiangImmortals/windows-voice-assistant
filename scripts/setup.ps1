param([switch]$SkipVoiceprint, [switch]$SkipModelDownload)
$ErrorActionPreference = 'Stop'
Set-Location (Split-Path -Parent $PSScriptRoot)

function Run([string]$Exe, [string[]]$Arguments) {
    & $Exe @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Exe 失败，退出码 $LASTEXITCODE" }
}

Get-Command git.exe, py.exe, uv.exe, npm.cmd, ffmpeg.exe, ffprobe.exe, curl.exe, tar.exe | Out-Null
$locked = Get-Content -LiteralPath upstream.lock.json -Raw | ConvertFrom-Json
foreach ($entry in $locked.PSObject.Properties) {
    $source = $entry.Value
    $path = "upstream/$($entry.Name)"
    if (-not (Test-Path -LiteralPath "$path/.git")) {
        if (Test-Path -LiteralPath $path) { throw "目标上游目录不是 Git 仓库：$path" }
        Run git.exe @('-c','http.version=HTTP/1.1','clone','--depth=1','--filter=blob:none','--no-checkout',$source.repo,$path)
    }
    $current = & git.exe -C $path rev-parse HEAD
    if ($LASTEXITCODE -ne 0 -or $current -ne $source.commit) {
        Run git.exe @('-C',$path,'-c','http.version=HTTP/1.1','fetch','--depth=1','origin',$source.commit)
    }
    Run git.exe (@('-C',$path,'sparse-checkout','set') + @($source.paths))
    Run git.exe @('-C',$path,'checkout','--detach',$source.commit)
}

New-Item -Force -ItemType Directory -Path runtime/bin,.downloads/opus-pkg | Out-Null
$opusPackage = '.downloads/opus.pkg.tar.zst'
$opusHash = '20CF54F8348239133C0D0737386D75C4AC9216F1155FF1F835EA77E947E7E2CA'
if (!(Test-Path $opusPackage) -or (Get-FileHash $opusPackage).Hash -ne $opusHash) {
    Run curl.exe @('-fL','--retry','3','-o',$opusPackage,'https://repo.msys2.org/mingw/ucrt64/mingw-w64-ucrt-x86_64-opus-1.5.2-1-any.pkg.tar.zst')
}
if ((Get-FileHash $opusPackage).Hash -ne $opusHash) { throw 'Opus 下载校验失败' }
Run tar.exe @('-xf',$opusPackage,'-C','.downloads/opus-pkg','ucrt64/bin/libopus-0.dll','ucrt64/share/licenses/opus/COPYING')
$opusDll = '.downloads/opus-pkg/ucrt64/bin/libopus-0.dll'
if (!(Test-Path 'runtime/bin/opus.dll') -or (Get-FileHash 'runtime/bin/opus.dll').Hash -ne (Get-FileHash $opusDll).Hash) {
    Copy-Item -LiteralPath $opusDll -Destination runtime/bin/opus.dll -Force
}
Copy-Item .downloads/opus-pkg/ucrt64/share/licenses/opus/COPYING runtime/bin/OPUS-LICENSE -Force

$backend = 'upstream/xiaozhi-esp32-server/main/xiaozhi-server'
New-Item -Force -ItemType Directory -Path "$backend/data" | Out-Null
if (!(Test-Path "$backend/data/.config.yaml")) {
    '{}' | Set-Content -LiteralPath "$backend/data/.config.yaml" -Encoding ascii
}

function New-Environment([string]$Directory, [string]$Version) {
    if (!(Test-Path "$Directory/Scripts/python.exe")) {
        Run uv.exe @('venv','--python',$Version,$Directory)
    }
}

function Install-Torch([string]$Directory) {
    & "$Directory/Scripts/python.exe" -c 'from importlib.metadata import version; assert version("torch") == version("torchaudio") == "2.2.2+cpu"' 2>$null
    if ($LASTEXITCODE -eq 0) { return }
    $index = 'https://download.pytorch.org/whl/cpu'
    Run uv.exe @('pip','install','--python',"$Directory/Scripts/python.exe",
        "torch @ $index/torch-2.2.2%2Bcpu-cp310-cp310-win_amd64.whl",
        "torchaudio @ $index/torchaudio-2.2.2%2Bcpu-cp310-cp310-win_amd64.whl")
}

New-Environment '.desktop-venv' '3.12'
New-Environment '.backend-venv' '3.10'
Run uv.exe @('pip','install','--python','.desktop-venv/Scripts/python.exe','-r','requirements.txt')
Install-Torch '.backend-venv'
Run uv.exe @('pip','install','--python','.backend-venv/Scripts/python.exe','-r','requirements-backend.txt')
if (!$SkipVoiceprint) {
    New-Environment '.voice-venv' '3.10'
    Install-Torch '.voice-venv'
    Run uv.exe @('pip','install','--python','.voice-venv/Scripts/python.exe','-r','upstream/voiceprint-api/requirements.txt','-c','requirements-voice-constraints.txt')
}
Run npm.cmd @('ci','--prefix','frontend','--no-audit','--no-fund')
Run npm.cmd @('run','build','--prefix','frontend')

$weights = "$backend/models/SenseVoiceSmall/model.pt"
$weightsHash = '833CA2DCFDF8EC91BD4F31CFAC36D6124E0C459074D5E909AEC9CABE6204A3EA'
if (!$SkipModelDownload) {
    if (!(Test-Path $weights)) {
        Run curl.exe @('-fL','--retry','3','--continue-at','-','-o',"$weights.part",'https://www.modelscope.cn/models/iic/SenseVoiceSmall/resolve/master/model.pt')
        if ((Get-FileHash "$weights.part").Hash -ne $weightsHash) { throw 'SenseVoiceSmall 权重校验失败' }
        Move-Item -LiteralPath "$weights.part" -Destination $weights
    }
    if ((Get-FileHash $weights).Hash -ne $weightsHash) { throw '本地 SenseVoiceSmall 权重校验失败' }
}
Write-Host '安装完成。请运行 scripts/start.ps1。'

