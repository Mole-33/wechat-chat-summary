<div align="center">

<img src="gui/static/whale-girl-avatar.webp" alt="Whale Girl Avatar" width="96" />

# 🐳 WeChat AI Chat Summary · Whale Girl Dashboard

[简体中文](README.md) | **English**

[![Latest Release](https://img.shields.io/github/v/release/Mole-33/wechat-chat-summary?color=4d6bfe&label=Release)](https://github.com/Mole-33/wechat-chat-summary/releases/latest)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%2F11%20x64-0078d4)](https://github.com/Mole-33/wechat-chat-summary/releases/latest)
[![WeChat](https://img.shields.io/badge/WeChat-4.x%20Read--Only-07c160)](https://github.com/Mole-33/wechat-chat-summary/releases/latest)
[![License](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

> A lightweight, local read-only WeChat 4.x group analytics & AI summary tool for **Windows 10/11**.<br />Double-click the standalone EXE and let **Whale Girl** distill thousands of noisy group messages into one clear briefing ✨

<p>
  <img src="gui/static/whale-girl-banner.jpg" alt="DeepSeek Whale Girl Theme Banner" width="760" />
</p>

[⬇️ Download Latest EXE / ZIP](https://github.com/Mole-33/wechat-chat-summary/releases/latest) · [📋 Changelog](Changelog.txt) · [🇨🇳 中文文档](README.md)

</div>

---

## ✨ Core Features

- **🤖 One-Click AI Group Summaries**: Pick any group(s) and time range (including incremental "Resume from Last Summary") to extract **Executive Summary, About Me (@mentions/replies), Topics, Decisions, Action Items, Quotes & Mood Score** — powered by parallel chunking, checkpoint resume, and smart token-saving compression.
- **💬 Cross-Group Search · Ask AI · Paste Mode**: Instant in-memory search by keyword/sender, zero-LLM resource extractor (links, files, mini-programs, notices), multi-turn Q&A with exact message citations, plus standalone Paste-Text summarization without connecting WeChat.
- **📊 Leaderboards & Fast Export**: Daily / 7-day / 30-day activity rankings, 24-hour heatmaps, hot-word clouds, and interaction graphs. Export **4 Whale-Girl 2x PNG poster themes**, WeChat plain-text briefs, Markdown, Obsidian notes, HTML, CSV, and streamed **Excel** — with one-click anonymized sharing.
- **🔌 Cloud & Local LLMs**: Works out of the box with DeepSeek, OpenAI, Qwen, Kimi, Gemini, Zhipu, Doubao, SiliconFlow, MiniMax, OpenRouter, custom OpenAI-compatible endpoints, and **one-click auto-discovery for local Ollama / LM Studio / vLLM** (zero API cost).
- **⏰ Scheduling, Keyword Alerts, Webhooks & MCP**: Real-time monitoring with desktop/Webhook alerts, daily/weekly scheduled summaries pushed to **WeCom / DingTalk / Feishu**, plus an optional read-only local **MCP Server** for Cursor, Claude Desktop, and other AI clients.
- **🐳 Lightweight Whale Girl UI**: Light/Dark theme toggle, Windows system tray integration, and a lean ~14.6 MB single-file portable EXE with zero installation.

---

## 🚀 Quick Start (3 Steps)

1. **Download & Launch**: Grab `WeChatAISummary-v*-windows-x64.exe` (single-file) or the portable `.zip` from [Releases](https://github.com/Mole-33/wechat-chat-summary/releases/latest) and double-click to open the local dashboard in your default browser.
2. **Connect & Select Groups**: Keep WeChat 4.x logged in, click **Connect Local Database**, and pick the groups you want to track (live monitoring starts automatically).
3. **Add Your AI Model & Summarize**: Open **Settings** to enter an API key (or auto-discover local Ollama), choose a time range, and click **Start Summary**.

---

## 🛡 Privacy & Security

<table>
  <tr>
    <td width="110" align="center">
      <img src="gui/static/whale-girl-chibi.webp" alt="Chibi Whale Girl Privacy Guard" width="84" />
    </td>
    <td>
      <ul>
        <li><strong>Local Read-Only</strong>: Never injects or modifies WeChat; DB keys stay in memory only and temp decrypted copies are wiped on disconnect or exit.</li>
        <li><strong>Zero Message-Body Persistence</strong>: Raw chat messages and AI summaries are never stored in SQLite — only aggregate stats are saved.</li>
        <li><strong>Windows DPAPI Encryption</strong>: API keys, proxy passwords, Webhook URLs/secrets, and MCP tokens are encrypted per Windows user via DPAPI.</li>
        <li><strong>Loopback Lock & PII Redaction</strong>: Binds strictly to <code>127.0.0.1</code> with per-session token/CSRF protection and optional pre-send redaction for phones, emails, and secrets.</li>
      </ul>
    </td>
  </tr>
</table>

> Note: When using cloud LLMs, messages within your chosen range are sent to your configured provider. Use local Ollama / LM Studio if you want 100% offline processing.

---

## 🛠 Run from Source & Build (Developers)

```powershell
# 1. Create venv and run
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe gui_app.py

# 2. Run test suite
.\.venv\Scripts\python.exe -m pytest -q

# 3. Build single-file EXE + portable ZIP (outputs to dist/)
powershell -ExecutionPolicy Bypass -File .\tools\build_portable.ps1
```

---

## 📄 Credits & License

- WeChat 4.x database compatibility layer is based on [wechatauto-replica](https://github.com/fanyuantaier/wechatauto-replica) (Apache-2.0); see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
- Full release history is available in [Changelog.txt](Changelog.txt).
- Licensed under the [MIT License](LICENSE).
