# 拉取 ffmpeg（Windows x64）到 bin\ffmpeg.exe
# 用法： powershell -ExecutionPolicy Bypass -File scripts\get-ffmpeg.ps1
$ErrorActionPreference = "Stop"

$root = Split-Path -Parent $PSScriptRoot
$bin = Join-Path $root "bin"
New-Item -ItemType Directory -Force -Path $bin | Out-Null
$target = Join-Path $bin "ffmpeg.exe"

if (Test-Path $target) {
    Write-Host "已存在：$target" -ForegroundColor Green
    & $target -version | Select-Object -First 1
    exit 0
}

$urls = @(
    "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip",
    "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip"
)

$tmp = Join-Path $env:TEMP ("ffmpeg-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Force -Path $tmp | Out-Null
$zip = Join-Path $tmp "ffmpeg.zip"

foreach ($u in $urls) {
    try {
        Write-Host "下载：$u"
        Invoke-WebRequest -Uri $u -OutFile $zip -UseBasicParsing -TimeoutSec 600
        if ((Get-Item $zip).Length -gt 10MB) { break }
    } catch {
        Write-Warning "失败：$($_.Exception.Message)"
    }
}

if (-not (Test-Path $zip) -or (Get-Item $zip).Length -lt 10MB) {
    throw "下载 ffmpeg 失败，请手动下载后把 ffmpeg.exe 放到 bin\"
}

Expand-Archive -Path $zip -DestinationPath $tmp -Force
$exe = Get-ChildItem -Path $tmp -Recurse -Filter "ffmpeg.exe" | Select-Object -First 1
if (-not $exe) { throw "压缩包里没找到 ffmpeg.exe" }

Copy-Item $exe.FullName $target -Force
Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue

Write-Host "已安装：$target" -ForegroundColor Green
& $target -version | Select-Object -First 1
