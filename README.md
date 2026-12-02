# SaveFlow · iOS 网页媒体与文件全能嗅探 PWA

面向现代 iOS Safari（iOS 16+）的个人私有网页资源嗅探下载 Web App，支持主流平台多清晰度解析、普通小众网页动态视频/音频/图片/文档压缩包嗅探、整页长截图及 SSE 实时进度条，一键保存至 iOS「相册」与「文件」。

## 核心能力

- **三层智能嗅探分流**：
  1. **直链秒识别**：直接粘贴 `.pdf` / `.zip` / `.mp4` / `.mp3` / `.m3u8` 链接时免启浏览器秒出结果；
  2. **`yt-dlp` 平台多清晰度解析**：主流站点自动提取多清晰度选项、纯音频与封面，支持 DASH 音视频自动合并；
  3. **Playwright 通用深度嗅探**：专攻普通小众网页，拦截主页面与嵌套 `iframe` 的视频（`.m3u8`/`.mp4`）、音频（`.mp3`/`.m4a`/`.flac`）、高清图片与文件/压缩包（`PDF/ZIP/RAR/7z/Office/EPUB`），并自动过滤脚本死链。
- **省流量手机直连优先**：图片画廊优先由手机直连源站加载（防盗链自动降级代理）；直链视频/文件自动检测 `direct_ok`，支持「手机直下（0 服务器流量）」与「代理下载」双轨。
- **电子书与连载小说打包**：支持 `.txt`/`.epub`/`.mobi`/`.azw3`/`.fb2`/`.chm`/`.torrent` 与 `magnet:` 磁力链接嗅探；中文 GBK `.txt` 一键转 UTF-8 防乱码；内置连载小说目录识别、自选章节范围与 SSE 实时抓取，导出 **UTF-8 `.txt`** 或 **Apple Books `.epub`**。
- **SSE 实时进度与取消**：HLS 无损转 MP4、`yt-dlp` 合并、视频一键**提取 MP3** 均实时显示百分比/进度，并支持一键取消终止后台进程。
- **整页高清长截图**：一键抓取整页 JPEG 高清长图（带高度防 OOM 保护），直接存入 iOS 相册或文件。
- **防盗链透传 & 自定义 Cookie**：自动透传抓包时的 `Referer` / `User-Agent`；高级区支持临时粘贴你自己已登录站点的 Cookie（仅内存透传，不落盘、不记录日志）。
- **公网安全防线**：强制 `ACCESS_PIN` 口令（HMAC 签名 `HttpOnly` Cookie + 防爆破限流）+ 严格 SSRF 防护（拦截私网/本机 IP 与重定向绕过）。

## 部署到 Railway（推荐，自带永久 HTTPS + 闲置自动休眠）

项目已内置 `Dockerfile` 与 `railway.json`（默认开启 `sleepApplication: true` 闲置自动休眠省额度，自动适配 Railway 动态 `$PORT`）。

1. 将本目录推送到 GitHub 私有仓库并在 Railway 导入；
2. 在 Railway 服务 **Variables** 中配置：
   - `ACCESS_PIN`：你的私有访问口令
   - `SESSION_SECRET`：32 位以上随机字符串（保证休眠唤醒后 iPhone 30 天内免重登）
3. 在 **Settings → Networking → Public Networking** 点击 **Generate Domain** 生成永久 HTTPS 链接；
4. 用 iPhone Safari 打开该链接 → **分享 → 添加到主屏幕** 即可作为桌面 App 使用。

## 打包 Windows 绿色便携版（免安装、可复制到任意 Win10/11 电脑）

```powershell
powershell -ExecutionPolicy Bypass -File .\build_exe.ps1
```

构建产物位于：
- `dist\SaveFlow\`（绿色免安装文件夹，双击 `SaveFlow.exe` 自动以独立桌面窗口启动，内置 `ffmpeg.exe`，自动调用目标电脑系统自带 Edge/Chrome 内核）
- `dist\SaveFlow-Windows-Portable.zip`（可直接复制/发送给其他 Windows 电脑解压即用）

