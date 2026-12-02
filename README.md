# SaveFlow · iOS 网页视频与图片资源嗅探 PWA

面向现代 iOS Safari（iOS 16+）的个人私有网页媒体嗅探下载 Web App，重点支持普通小众网页里的动态视频流（`.m3u8` / `.mp4` / 嵌套 `iframe`）与高清图片抓取，支持保存至 iOS「相册」与「文件」。

## 核心能力

- **Playwright 通用深度嗅探**：拦截主页面与所有嵌套 `iframe` 的网络响应，自动滚动与尝试触发播放器加载，同时支持 DOM 与内嵌脚本兜底提取。
- **防盗链请求头透传**：自动记录抓取时的 `Referer` / `User-Agent` / `Cookie`，代理预览与下载自动透传。
- **HLS `.m3u8` 无损转 MP4**：后端调用 `ffmpeg` 将分段流无损封装为带 `faststart` 的标准 `.mp4`，适配 iOS 相册与播放。
- **iOS 双保存通道**：
  - **存到相册**：调用 Web Share API（支持单视频与最多 20 张图片批量存入相册，内置 iOS 手势超时后的“已就绪·点此存相册”兜底）。
  - **存到文件**：流式直下或打包 `.zip` 存入 iOS「文件」App，不受 Safari 内存上限限制。
- **公网安全防线**：强制 PIN 口令（HMAC 签名 `HttpOnly` Cookie + 暴力破解限流）+ 严格 SSRF 防护（拦截私网/本机 IP 与重定向绕过）。

## 部署到 Railway（推荐，自带永久 HTTPS 链接 + 闲置自动休眠）

项目已内置 `Dockerfile` 与 `railway.json`（已默认开启 `sleepApplication: true` 闲置自动休眠省额度，且自动适配 Railway 动态 `$PORT`）。

1. **上传代码到 GitHub（建议建 Private 私有仓库）**：
   - 将本目录所有文件推送到一个新的 GitHub 仓库（如 `web-sniffer`）。
2. **在 Railway 一键导入部署**：
   - 在 Railway 首页点击 **GitHub**（或 **New project → Deploy from GitHub Repo**），选择你的 `web-sniffer` 仓库。
   - Railway 会自动识别 `Dockerfile` 与 `railway.json` 并开始构建（首次安装 Chromium 约 2–4 分钟）。
3. **设置私有访问口令（必须）**：
   - 进入该服务的 **Variables** 标签页，添加 2 个环境变量：
     - `ACCESS_PIN`：你的私有访问口令（例如 8–16 位字母数字组合）
     - `SESSION_SECRET`：任意 32 位随机字符串（确保容器休眠唤醒后，手机 30 天内免重复输口令）
4. **生成永久 HTTPS 域名**：
   - 进入 **Settings → Networking → Public Networking**，点击 **Generate Domain**；
   - Railway 会生成一个永久 HTTPS 地址（如 `https://web-sniffer-production.up.railway.app`）。
5. **安装到 iPhone 桌面**：
   - 在 iPhone Safari 打开该 HTTPS 链接 → 点击底部 **分享图标 → 添加到主屏幕**；
   - 以后直接点桌面图标使用（闲置休眠后首次打开等待约 3–8 秒即可自动唤醒）。

## 纯本地单机运行测试（仅绑定 `127.0.0.1`）

```powershell
$env:ACCESS_PIN="123456"
uvicorn backend.main:app --host 127.0.0.1 --port 7860
```
