<div align="center">

<img src="gui/static/whale-girl-avatar.webp" alt="鲸鱼娘头像" width="96" />

# 🐳 微信群聊 AI 总结助手 · 鲸鱼娘看板

**简体中文** | [English](README.en.md)

[![Latest Release](https://img.shields.io/github/v/release/Mole-33/wechat-chat-summary?color=4d6bfe&label=最新版本)](https://github.com/Mole-33/wechat-chat-summary/releases/latest)
[![CI](https://img.shields.io/github/actions/workflow/status/Mole-33/wechat-chat-summary/ci.yml?branch=main&label=CI%20测试)](https://github.com/Mole-33/wechat-chat-summary/actions/workflows/ci.yml)
[![Platform](https://img.shields.io/badge/平台-Windows%2010%2F11%20x64-0078d4)](https://github.com/Mole-33/wechat-chat-summary/releases/latest)
[![WeChat](https://img.shields.io/badge/微信-4.x%20本地只读-07c160)](https://github.com/Mole-33/wechat-chat-summary/releases/latest)
[![License](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

> 面向 **Windows 10/11 + 微信 4.x** 的轻量级本地只读群聊统计与 AI 总结桌面工具。<br />单文件绿色 EXE（约 15.2 MB）双击即用，让**鲸鱼娘**把几千条水群消息浓缩成一页直给结论的清晰日报 ✨

<p>
  <img src="gui/static/whale-girl-banner.jpg" alt="DeepSeek 鲸鱼娘主题看板横幅" width="760" />
</p>

[⬇️ 下载最新版 EXE / ZIP](https://github.com/Mole-33/wechat-chat-summary/releases/latest) · [📋 更新日志](Changelog.txt) · [🇬🇧 English Docs](README.en.md)

</div>

---

## ✨ 核心亮点

<table>
  <tr>
    <td width="50%" valign="top">
      <strong>🤖 AI 群聊总结</strong><br />
      7 大内置场景模板（含极简省流）+ 自定义模板；自动提炼<strong>核心摘要、与我相关（@我/回复我）、话题演进、关键结论、待办清单、金句与氛围评分</strong>；支持「接上次总结」、跨群联合总览、智能降噪省 Token 与失败分片一键断点补全。
    </td>
    <td width="50%" valign="top">
      <strong>💬 检索 · 追问 · 粘贴即总结</strong><br />
      纯内存按关键词/发言人秒搜历史消息与共享资源（链接/文件/小程序/群公告）；支持自然语言多轮追问并附原文依据；无需连接微信也可直接粘贴聊天记录或会议纪要生成总结。
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <strong>📊 排行榜与极速导出</strong><br />
      单日 / 7 天周榜 / 30 天月榜统计、24 小时活跃分布、周期聚合热词（点击即搜）与互动关系榜；一键导出 <strong>4 套鲸鱼娘 2x 长图 PNG</strong>、微信纯文本、Markdown、<strong>Obsidian 批量笔记</strong>、HTML、CSV 与原子流式 <strong>Excel</strong>，支持一键脱敏分享。
    </td>
    <td width="50%" valign="top">
      <strong>🔌 全平台与本地离线模型</strong><br />
      内置 DeepSeek、OpenAI、通义千问、Kimi、Gemini、智谱、豆包、硅基流动、MiniMax、OpenRouter 等；国内 API 与国内 Webhook <strong>默认智能直连（开着 VPN 也不报 SSL EOF）</strong>；支持一键发现本机 <strong>Ollama / LM Studio / vLLM</strong> 零费用离线总结。
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <strong>⏰ 定时推送、提醒与 MCP</strong><br />
      连接后自动开启实时增量读取；支持关键词命中桌面/Webhook 提醒、每日/每周定时总结并自动推送至<strong>企业微信 / 钉钉 / 飞书</strong>；可选开启本机只读 <strong>MCP Server</strong> 供 Cursor / Claude / Antigravity 直接调用。
    </td>
    <td width="50%" valign="top">
      <strong>🐳 鲸鱼娘轻量体验</strong><br />
      深浅双主题一键切换，绿色免安装，提供单文件 EXE 与便携目录 ZIP 双形态发布；支持 Windows 无管理员权限开机自启与静默驻留系统托盘。
    </td>
  </tr>
</table>

---

## 🚀 3 步快速上手

1. **下载运行**：前往 [Releases 页面](https://github.com/Mole-33/wechat-chat-summary/releases/latest) 下载单文件版 `WeChatAISummary-v*-windows-x64.exe`（或解压便携版 `.zip`），双击后自动在默认浏览器打开看板。
2. **连接微信并选群**：保持微信 4.x 处于登录状态，点击「授权并连接本地数据库」，勾选要统计或总结的群聊/私聊并保存（连接后自动开启实时增量读取）。
3. **配置模型一键总结**：点右上角「AI 与代理设置」填入 API Key 后点「获取模型」（自动预选并保存推荐模型），或点击「自动发现本机 Ollama」，回到主页点击「立即开始总结」即可。

---

## 🛡 隐私与安全承诺

<table>
  <tr>
    <td width="110" align="center">
      <img src="gui/static/whale-girl-chibi.webp" alt="Q 版鲸鱼娘守护隐私" width="84" />
    </td>
    <td>
      <ul>
        <li><strong>纯本地只读</strong>：绝不注入或修改微信进程；数据库密钥仅驻留内存，临时解密副本在断开连接、安全退出或系统关机时自动彻底清除。</li>
        <li><strong>零正文落盘</strong>：聊天原文与 AI 总结不自动写入本地 SQLite，仅保存脱敏后的聚合统计与热词索引。</li>
        <li><strong>Windows DPAPI 加密</strong>：API Key、代理密码、Webhook 地址/密钥与 MCP 令牌均绑定当前 Windows 用户加密存储。</li>
        <li><strong>本机隔离与一键脱敏</strong>：仅监听 <code>127.0.0.1</code> 并强制会话令牌 + CSRF 校验；发送云端前支持自动遮蔽手机号、邮箱与密钥，对外分享支持一键匿名化成员昵称。</li>
      </ul>
    </td>
  </tr>
</table>

> 说明：使用云端大模型时，所选时间范围内的文字消息会发送至您自行配置的模型服务商；如需数据完全不出本机，请使用 Ollama / LM Studio 本地模型。

---

## ❓ 常见问题

<details>
<summary><b>1. 开着 VPN / 代理时能直接连接 DeepSeek 或国内 Webhook 吗？</b></summary>

可以。国内主流 AI 平台（DeepSeek、通义千问、智谱、豆包、硅基流动、Kimi、MiniMax 等）与国内 Webhook（企业微信 / 钉钉 / 飞书）均已内置**智能直连与双向自动回退**：日常开着 VPN 无需手动关闭也不会触发 SSL EOF 断连；若处于必须走系统代理的企业内网环境则自动回退系统代理。
</details>

<details>
<summary><b>2. 单文件 EXE 和便携目录 ZIP 应该选哪个？</b></summary>

两者功能完全一致：
- **单文件 EXE**（`WeChatAISummary-v*-windows-x64.exe`）：只有一个文件，拷贝随走随用，最省心。
- **便携目录 ZIP**（`WeChatAISummary-v*-windows-x64.zip`）：解压后直接运行，免二次自解压，冷启动更快。
</details>

<details>
<summary><b>3. 首次连接微信提示无法获取密钥或权限不足怎么办？</b></summary>

请确认微信 4.x 已登录且未处于锁屏状态；如果微信是以管理员身份运行的，右键本程序选择「以管理员身份运行」（或在看板提示中一键提权重启）即可。
</details>

---

## 🛠 源码运行与打包（开发者）

```powershell
# 1. 创建虚拟环境并启动
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe gui_app.py

# 2. 运行全量单元测试与前端语法检查
.\.venv\Scripts\python.exe -m pytest -q
node --check gui\static\app.js

# 3. 一键打包单文件 EXE + 便携 ZIP（输出至 dist/）
powershell -ExecutionPolicy Bypass -File .\tools\build_portable.ps1
```

---

## 📄 致谢与协议

- 微信 4.x 本地数据库读取兼容层基于 Apache-2.0 协议的 [wechatauto-replica](https://github.com/fanyuantaier/wechatauto-replica)，详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
- 完整版本演进记录请查看 [Changelog.txt](Changelog.txt)。
- 本项目采用 [MIT License](LICENSE) 开源。
