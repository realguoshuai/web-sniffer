# SaveFlow iOS App Store 独立开发变现规划（换 Mac 后启动）

> 记录日期：2026-12-02  
> 当前仓库角色：**0 → 1 功能验证原型（MVP）**，验证核心嗅探规则、iOS 18 极光磨砂视觉体系、HLS 转封装与小说 EPUB/TXT 归档流程。

---

## 一、战略定位

- **目标**：换 Mac 后以全新独立原生项目重启，上架 **iOS App Store**，面向大众用户通过 **买断 + 订阅（StoreKit 2）** 实现独立开发变现。
- **核心路线（路线 3）**：**SwiftUI 纯本地原生 App + 严格过审合规设计**，不依赖云端中转解析服务器（零带宽成本，毛利最大化）。

---

## 二、技术架构蓝图（新坑重写）

| 模块 | 原型版（当前 `web-sniffer`） | 正式上架版（iOS 原生 SwiftUI） |
| :--- | :--- | :--- |
| **UI 框架** | HTML/CSS/JS PWA | **SwiftUI + iOS 18 原生毛玻璃材质（`.ultraThinMaterial`）** |
| **网页渲染与嗅探** | Playwright (Chromium) + `yt-dlp` | **系统 `WKWebView` + `WKUserScript` / 媒体流拦截**（严格遵循 Apple 2.5.6） |
| **流媒体转封装** | 系统 `ffmpeg` 子进程 | **`AVFoundation` + LGPL 静态编译 `FFmpegKit`**（本地无损合并 `.m3u8` → `.mp4`） |
| **本地文件库** | 临时目录 + 浏览器下载 | **本地沙箱文件管理器**（文件夹分类、离线播放器、记忆进度、画中画 PiP、Wi-Fi 局域网互传） |
| **网页归档 / 电子书** | `novel_engine.py` (TXT / EPUB 3) | **原生 Swift 移植正文提取 + EPUB 3 打包**（复用原型版正则清洗与分页目录规则） |
| **商业化变现** | 无（个人私有） | **StoreKit 2**（免费基础嗅探 + Pro 订阅/买断解锁：无限批量、高清转封装、Wi-Fi 快传、隐私空间） |

---

## 三、App Store 过审合规铁律（Guideline 4.2 & 5.2.3）

1. **绝不内置 `yt-dlp` 或任何特定第三方平台解析器**：严禁在代码、文案、截图、关键词中出现 YouTube、B站、X/Twitter、TikTok、抖音等受版权保护的第三方平台名称与图标。
2. **产品正确定位**：定位为 **「隐私浏览器 + 本地媒体与文档离线管理器 + 播放器」**，强调帮助用户管理自有/授权媒体、网页长图与离线阅读归档。
3. **满足 Guideline 4.2 原生功能密度**：必须包含完整的原生多标签浏览器、书签/历史、本地文件夹管理、离线音视频播放器（倍速/画中画）、局域网 Wi-Fi 传输与系统相册/文件互通，绝不做网页套壳。
4. **合规与上架准备**：
   - Apple Developer Program（$99/年）；
   - 首发可先瞄准海外区/美区验证付费转化（免国内 App 备案），后续视情况补办工信部 ICP 备案进国区；
   - 使用 **LGPL** 编译配置的音视频库（避免 GPL 传染风险）。

---

## 四、可从当前原型直接复用的资产

- 视觉设计规范：iOS 18 Aurora Glassmorphism 浅色/深色配色、全套自定义矢量 SVG 图标与交互卡片布局（`frontend/style.css`、`frontend/index.html`）；
- 嗅探过滤规则：字体/埋点/SEO `sitemap.txt`/配置包过滤正则与扩展名白名单（`backend/sniffer.py`）；
- 小说与文档提取逻辑：GBK/UTF-8 编码自动识别、目录去重、续页拼接、广告清洗与 Apple Books 兼容 EPUB 3 结构（`backend/novel_engine.py`）。
