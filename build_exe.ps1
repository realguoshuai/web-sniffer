param(
    [string]$DistRoot = "D:\Apps\save-flow"
)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$AppDir = Join-Path $DistRoot "app"
$ReleaseDir = Join-Path $DistRoot "release"
$WorkDir = Join-Path $env:TEMP "save_flow_build"
$StageDir = Join-Path $WorkDir "stage"
New-Item -ItemType Directory -Force -Path $DistRoot, $ReleaseDir | Out-Null

$Py = "C:\Users\Lenovo\AppData\Local\Programs\Python\Python312\python.exe"
if (-not (Test-Path $Py)) {
    $Py = "python"
}

Write-Host "[1/5] Checking build dependencies (pyinstaller, imageio-ffmpeg, pillow)..." -ForegroundColor Cyan
& $Py -m pip install -q pyinstaller imageio-ffmpeg pillow

Write-Host "[2/5] Preparing bundled ffmpeg.exe..." -ForegroundColor Cyan
New-Item -ItemType Directory -Force -Path ".\bin" | Out-Null
$FfmpegDst = Join-Path $PSScriptRoot "bin\ffmpeg.exe"
if (-not (Test-Path $FfmpegDst)) {
    $FfmpegSrc = & $Py -c "import imageio_ffmpeg; print(imageio_ffmpeg.get_ffmpeg_exe())"
    Copy-Item -Force $FfmpegSrc $FfmpegDst
}
Write-Host "      FFmpeg ready: $FfmpegDst ($([math]::Round((Get-Item $FfmpegDst).Length / 1MB, 1)) MB)"

Write-Host "[3/5] Generating SaveFlow.ico..." -ForegroundColor Cyan
& $Py -c @"
from PIL import Image, ImageDraw

size = 256
img = Image.new('RGBA', (size, size), (0, 0, 0, 0))
draw = ImageDraw.Draw(img)

for y in range(size):
    t = y / (size - 1)
    r = int(59 * (1 - t) + 124 * t)
    g = int(130 * (1 - t) + 58 * t)
    b = int(246 * (1 - t) + 237 * t)
    draw.line([(0, y), (size, y)], fill=(r, g, b, 255))

mask = Image.new('L', (size, size), 0)
ImageDraw.Draw(mask).rounded_rectangle([(0, 0), (size - 1, size - 1)], radius=58, fill=255)
img.putalpha(mask)

d = ImageDraw.Draw(img)
w = 18
d.line([(128, 60), (128, 150)], fill=(255, 255, 255, 255), width=w)
d.line([(90, 114), (128, 152)], fill=(255, 255, 255, 255), width=w)
d.line([(166, 114), (128, 152)], fill=(255, 255, 255, 255), width=w)
d.line([(72, 174), (72, 192), (184, 192), (184, 174)], fill=(255, 255, 255, 255), width=w, joint='curve')

img.save('SaveFlow.ico', format='ICO', sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)])
"@

Write-Host "[4/5] Building standalone GUI Windows app ($AppDir)..." -ForegroundColor Cyan
Remove-Item -Recurse -Force $WorkDir, $AppDir -ErrorAction SilentlyContinue

$FrontendSrc = Join-Path $PSScriptRoot "frontend"
$IconPath = Join-Path $PSScriptRoot "SaveFlow.ico"
$EntryPy = Join-Path $PSScriptRoot "desktop_launcher.py"

& $Py -m PyInstaller `
    --noconfirm `
    --clean `
    --onedir `
    --windowed `
    --name SaveFlow `
    --icon $IconPath `
    --distpath $StageDir `
    --workpath $WorkDir `
    --specpath $WorkDir `
    --add-data "$FrontendSrc;frontend" `
    --add-data "$FfmpegDst;bin" `
    --collect-data playwright `
    --collect-submodules yt_dlp `
    --exclude-module IPython `
    --exclude-module jedi `
    --exclude-module parso `
    --exclude-module prompt_toolkit `
    --exclude-module patchright `
    --exclude-module pytest `
    --exclude-module tkinter `
    --exclude-module matplotlib `
    --exclude-module numpy `
    --exclude-module webview `
    --exclude-module pythonnet `
    --exclude-module clr_loader `
    --hidden-import uvicorn.logging `
    --hidden-import uvicorn.loops `
    --hidden-import uvicorn.loops.auto `
    --hidden-import uvicorn.protocols `
    --hidden-import uvicorn.protocols.http `
    --hidden-import uvicorn.protocols.http.auto `
    --hidden-import uvicorn.protocols.websockets `
    --hidden-import uvicorn.protocols.websockets.auto `
    --hidden-import uvicorn.lifespan `
    --hidden-import uvicorn.lifespan.on `
    $EntryPy
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller failed with exit code $LASTEXITCODE"
}

@"
SaveFlow 绿色便携桌面版（Windows 免安装 · 独立软件窗口）
=========================================================

使用方法：
1. 将整个 SaveFlow 文件夹复制到任意 Windows 10 / Windows 11 电脑；
2. 双击 SaveFlow.exe，直接弹出独立桌面软件窗口（无黑框控制台、与日常浏览器完全隔离不冲突）；
3. 无需安装 Python，无需安装 FFmpeg（已内置），自动复用系统自带 Edge / Chrome 内核；
4. 点击软件窗口右上角关闭按钮即可彻底退出，不留后台进程、不写注册表。

注意事项：
- 本程序仅监听本机 127.0.0.1，不会向外网暴露端口；
- 若通过网络/微信传到其他电脑，请先右键压缩包 → 属性 → 勾选“解除锁定”后再解压；
- 若遇到任何异常，可查看同目录下的 saveflow.log 日志文件。
"@ | Set-Content -Encoding UTF8 (Join-Path $StageDir "SaveFlow\使用说明.txt")

Write-Host "[5/5] Installing app/ and creating release archive..." -ForegroundColor Cyan
$ZipPath = Join-Path $ReleaseDir "save-flow-win-x64-portable.zip"
Remove-Item -Force $ZipPath -ErrorAction SilentlyContinue
Compress-Archive -Path (Join-Path $StageDir "SaveFlow") -DestinationPath $ZipPath -CompressionLevel Optimal

Remove-Item -Recurse -Force $AppDir -ErrorAction SilentlyContinue
Copy-Item -Recurse -Force (Join-Path $StageDir "SaveFlow") $AppDir
Remove-Item -Recurse -Force $WorkDir -ErrorAction SilentlyContinue

Write-Host ""
Write-Host "Build completed!" -ForegroundColor Green
Write-Host "  App folder:      $(Resolve-Path $AppDir)"
Write-Host "  Release archive: $(Resolve-Path $ZipPath) ($([math]::Round((Get-Item $ZipPath).Length / 1MB, 1)) MB)"
