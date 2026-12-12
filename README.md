# SaveFlow · 全能网页媒体与文件嗅探（iOS PWA + Windows 绿色便携版）

面向现代 iOS Safari（iOS 16+）与 Windows 桌面的个人私有网页资源嗅探与下载工具。采用 **iOS 18 极光磨砂玻璃 UI（浅色 / 深色双模式）**，支持主流平台多清晰度解析、普通小众网页视频/音频/高清图/PDF/压缩包/种子磁力嗅探、手机连载小说分页目录打包（TXT / EPUB）、整页长截图与 SSE 实时进度条。

---

## 核心特性

### 1. 三层智能嗅探分流
- **直链秒识别**：直接粘贴 `.pdf` / `.zip` / `.mp4` / `.mp3` / `.m3u8` / Dropbox 等公开分享直链，免启动浏览器 1 秒返回下载卡片。
- **`yt-dlp` 主流平台多清晰度解析**：自动识别支持的大站并归档多清晰度（1080p / 720p 等）、纯音频与封面图，DASH 音视频分离流自动调用 `ffmpeg` 无损合并封装。
- **Playwright 通用深度嗅探**：专攻普通小众网页，穿透主页面与嵌套 `iframe` 捕获动态 `.m3u8` / `.mp4`、音频（`.mp3` / `.m4a` / `.flac` / `.ogg`）、高清图片、文档与压缩包（`PDF / ZIP / RAR / 7z / Office / EPUB / MOBI / AZW3 / TORRENT`）及 `magnet:` 磁力链接；自动过滤脚本死链、占位域名、埋点 beacon、网页字体（`.ttf/.woff2`）与 SEO 地图（`sitemap.txt`）。

### 2. 省流量「手机直连优先」双轨架构
- **图片画廊 & 大图弹窗**：优先使用 `referrerpolicy="no-referrer"` 由设备直连源站加载（0 服务器出站流量），遇到防盗链拦截时自动无缝降级走服务端代理。
- **直链视频 / 音频 / 文件**：后端自动探测源站是否支持无 Referer 访问，通过后标注 **`可直连 · 0流量`** 并优先提供「手机直下」，同时保留「代理存文件」作为防盗链与网络兜底。

### 3. 电子书与连载小说全套打包
- **现成电子书直链**：支持 `.txt` / `.epub` / `.mobi` / `.azw3` / `.fb2` / `.chm` / `.djvu` / `.rtf`；老旧中文 GBK `.txt` 支持一键**自动转 UTF-8 下载**，在 iPhone 上永不乱码。
- **在线连载小说抓包**：
  - 点「开始嗅探」也会自动检测连载小说并弹出快捷横幅，或直接点「小说抓包」；
  - 自动识别中文 `GBK / GB18030 / UTF-8` 编码、自动跟进手机简介页的「全部章节目录」、自动解析 `onclick="location.href=..."` 并合并 `<option>` 多分页目录；
  - 抓取每章时自动拼接同章续页（如 `1.html → 1_2.html`）并清洗常见广告与反阅读模式提示；
  - 支持自选起止章节范围（单次上限 500 章），实时展示逐章抓取进度，一键导出 **UTF-8 `.txt`** 或兼容 **Apple Books / 微信读书的标准 EPUB 3**。

### 4. SSE 实时进度、音频提取与整页长截图
- **统一异步任务引擎**：HLS 无损转 MP4、`yt-dlp` 合并、视频一键**提取 MP3**、小说打包均通过 SSE 实时推送进度百分比与体积，并支持一键**取消并终止后台进程**。
- **整页高清长截图**：一键生成带 `16000px` 防 OOM 保护的 JPEG 整页长图，直接存入 iOS 相册或文件。
- **iOS 保存体验优化**：支持单视频与多图（最多 20 张）调用 Web Share API 存入 iOS「相册」（内置手势超时后的「已就绪 · 点此存相册」二次轻点兜底），大文件流式直入「文件」App，多图支持一键打包 `.zip`。

### 5. 安全与隐私防线
- **公网强制口令**：通过 `ACCESS_PIN` 启用 HMAC-SHA256 签名 `HttpOnly` Cookie 鉴权（30 天有效）与防爆破错误限流。
- **严格 SSRF 防护**：协议白名单（仅 `http/https`）、拦截私网/回环 IP 与多跳重定向绕过；仅允许代理本次嗅探登记过的 `media_id`。
- **自定义 Cookie（可选）**：如需抓取你自己已登录站点的资源，可在折叠区临时粘贴 Cookie——粘贴一次即记住，下次自动复用。
- **内置 Cookie（可选）**：把 Cookie 预置进 App，打开即用、无需再粘贴。按**域名隔离**保存，`x.com` 的 Cookie 只会发往 x.com，不会泄露给其他站点。两种来源，优先级高的在前：
  1. 环境变量 `DEFAULT_COOKIE`（云部署如 Railway 用这个）
  2. 桌面版放在 `SaveFlow.exe` 同目录的 `cookie.txt`（或用 `COOKIE_FILE` 自定义路径）

  文件格式为 `域名 空格 Cookie`，一行一条，支持 `#` 注释；也接受纯 JSON `{"x.com": "auth_token=..."}`：

  ```text
  # x.com auth_token 约 3 个月有效，过期需重取
  x.com auth_token=xxxx; ct0=yyyy
  ```

  请求里手动粘贴的 Cookie 优先级最高，会覆盖内置值。`cookie.txt` 已在 `.gitignore` 中，**不会进入仓库**。

---

## 目录结构

```text
web-sniffer/
├── backend/
│   ├── config.py          # 环境变量与运行配置
│   ├── security.py        # SSRF 防护与 PIN 鉴权/限流
│   ├── ytdlp_engine.py    # yt-dlp 平台多清晰度解析
│   ├── sniffer.py         # 直链探测、Playwright 深度抓包、长截图、直连检测
│   ├── novel_engine.py    # 编码检测、分页目录合并、续页拼接、TXT/EPUB 生成
│   ├── media_service.py   # 防盗链流式代理、HLS 转封装、TXT 转 UTF-8、图片打 ZIP
│   ├── job_manager.py     # SSE 实时进度任务管理器与取消机制
│   └── main.py            # FastAPI 路由与静态 PWA 托管
├── frontend/
│   ├── index.html         # iOS 18 极光磨砂 PWA 结构
│   ├── style.css          # 浅色/深色双主题与玻璃态样式
│   ├── app.js             # 无构建原生 ESM 交互逻辑
│   ├── manifest.json      # PWA 清单
│   └── icon.svg           # 矢量桌面图标
├── tests/
│   └── test_sniffer.py    # 23 项端到端与安全自动化测试
├── desktop_launcher.py    # Windows 桌面便携版启动器（免口令、独立窗口）
├── build_exe.ps1          # Windows 绿色便携版一键打包脚本（内置 FFmpeg）
├── Dockerfile             # 云端容器镜像（内置 Chromium + FFmpeg）
├── railway.json           # Railway 自动构建与闲置休眠配置
└── requirements.txt
```

---

## 方式一：部署到 Railway（推荐，iPhone 随时访问）

仓库已内置 `Dockerfile` 与 `railway.json`（默认开启 `sleepApplication: true` 闲置自动休眠省额度，自动适配 Railway 动态 `$PORT` 与单并发 1 GB 内存优化）。

1. 登录 [Railway](https://railway.com/)，点击 **New project → Deploy from GitHub Repo**，选择本仓库；
2. 在服务的 **Variables** 标签页配置 2 个环境变量：
   - `ACCESS_PIN`：你的私有访问口令（建议 8–16 位字母数字）
   - `SESSION_SECRET`：32 位以上随机字符串（保证容器休眠唤醒后 iPhone 30 天内免重新输入口令）
3. 进入 **Settings → Networking → Public Networking**，点击 **Generate Domain**（端口选择 `7860`，或在 Variables 显式配置 `PORT` 与之匹配）生成永久 HTTPS 域名；
4. 用 **iPhone Safari** 打开该 HTTPS 地址 → 点击底部 **分享 → 添加到主屏幕** → 打开桌面图标输入 `ACCESS_PIN` 即可使用。

---

## 方式二：打包 Windows 绿色便携版（免安装、拷到其他电脑即用）

在 Windows 10 / 11 上执行一键打包脚本：

```powershell
powershell -ExecutionPolicy Bypass -File .\build_exe.ps1
```

打包完成后会默认输出到 `D:\Apps\save-flow`（可用 `-DistRoot` 自定义）：
- `D:\Apps\save-flow\app\`：绿色免安装运行目录，双击 `SaveFlow.exe` 自动找空闲本地端口（仅监听 `127.0.0.1`，免口令），并以独立无地址栏 Chrome/Edge 桌面窗口打开；
- `D:\Apps\save-flow\release\save-flow-win-x64-portable.zip`：完整便携分发包，直接复制到其他 Windows 10/11 电脑解压即可双击使用。

> 便携版已内置 `ffmpeg.exe`，浏览器抓包会自动复用目标电脑系统自带的 **Chrome / Microsoft Edge** 内核，无需安装 Python，也无需额外下载 300 MB Chromium。关闭软件窗口后服务自动优雅退出，不留后台进程、不写注册表。

---

## 本地开发与自动化测试

```powershell
pip install -r requirements.txt pytest
playwright install chromium

# 运行全部 23 项自动化测试
pytest -v

# 纯本地单机启动（仅绑定 127.0.0.1）
$env:ACCESS_PIN="123456"
uvicorn backend.main:app --host 127.0.0.1 --port 7860
```
