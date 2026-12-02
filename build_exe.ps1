$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$Py = "C:\Users\Lenovo\AppData\Local\Programs\Python\Python312\python.exe"
if (-not (Test-Path $Py)) {
    $Py = "python"
}

Write-Host "[1/5] Checking build dependencies (pyinstaller, pywebview, imageio-ffmpeg, pillow)..." -ForegroundColor Cyan
& $Py -m pip install -q pyinstaller pywebview imageio-ffmpeg pillow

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

Write-Host "[4/5] Building standalone GUI Windows app (dist\SaveFlow)..." -ForegroundColor Cyan
Remove-Item -Recurse -Force .\build, .\dist\SaveFlow -ErrorAction SilentlyContinue

& $Py -m PyInstaller `
    --noconfirm `
    --clean `
    --onedir `
    --windowed `
    --name SaveFlow `
    --icon SaveFlow.ico `
    --add-data "frontend;frontend" `
    --add-data "bin\ffmpeg.exe;bin" `
    --collect-data playwright `
    --collect-all webview `
    --collect-all clr_loader `
    --collect-all pythonnet `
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
    desktop_launcher.py

@"
SaveFlow 绿色便携桌面版（Windows 免安装 · 独立软件窗口）
=========================================================

使用方法：
1. 将整个 SaveFlow 文件夹复制到任意 Windows 10 / Windows 11 电脑；
2. 双击 SaveFlow.exe，直接弹出独立桌面软件窗口（无黑框控制台、无需打开浏览器）；
3. 无需安装 Python，无需安装 FFmpeg（已内置），自动复用系统自带 Edge / WebView2 内核；
4. 点击软件窗口右上角关闭按钮即可彻底退出，不留后台进程、不写注册表。

注意事项：
- 本程序仅监听本机 127.0.0.1，不会向外网暴露端口；
- 若通过网络/微信传到其他电脑，请先右键压缩包 → 属性 → 勾选“解除锁定”后再解压；
- 若遇到任何异常，可查看同目录下的 saveflow.log 日志文件。
"@ | Set-Content -Encoding UTF8 ".\dist\SaveFlow\使用说明.txt"

Write-Host "[5/5] Creating portable zip archive (dist\SaveFlow-Windows-Portable.zip)..." -ForegroundColor Cyan
$ZipPath = ".\dist\SaveFlow-Windows-Portable.zip"
Remove-Item -Force $ZipPath -ErrorAction SilentlyContinue
Compress-Archive -Path ".\dist\SaveFlow" -DestinationPath $ZipPath -CompressionLevel Optimal

Write-Host ""
Write-Host "Build completed!" -ForegroundColor Green
Write-Host "  Portable folder: $(Resolve-Path '.\dist\SaveFlow')"
Write-Host "  Portable zip:    $(Resolve-Path $ZipPath) ($([math]::Round((Get-Item $ZipPath).Length / 1MB, 1)) MB)"
