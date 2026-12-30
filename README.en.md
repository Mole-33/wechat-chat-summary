<div align="center">

<img src="gui/static/whale-girl-avatar.webp" alt="Whale Girl Avatar" width="96" />

# 🐳 WeChat AI Chat Summary · Whale Girl Dashboard

[简体中文](README.md) | **English**

[![Latest Release](https://img.shields.io/github/v/release/Mole-33/wechat-chat-summary?color=4d6bfe&label=Release)](https://github.com/Mole-33/wechat-chat-summary/releases/latest)
[![CI](https://img.shields.io/github/actions/workflow/status/Mole-33/wechat-chat-summary/ci.yml?branch=main&label=CI)](https://github.com/Mole-33/wechat-chat-summary/actions/workflows/ci.yml)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%2F11%20x64-0078d4)](https://github.com/Mole-33/wechat-chat-summary/releases/latest)
[![WeChat](https://img.shields.io/badge/WeChat-4.x%20Read--Only-07c160)](https://github.com/Mole-33/wechat-chat-summary/releases/latest)
[![License](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

> A lightweight, local read-only WeChat 4.x group analytics & AI summary app for **Windows 10/11**.<br />Double-click the standalone EXE (~15.2 MB) and let **Whale Girl** distill thousands of noisy group messages into one crisp, decision-ready briefing ✨

<p>
  <img src="gui/static/whale-girl-banner.jpg" alt="DeepSeek Whale Girl Theme Banner" width="760" />
</p>

[⬇️ Download Latest EXE / ZIP](https://github.com/Mole-33/wechat-chat-summary/releases/latest) · [📋 Changelog](Changelog.txt) · [🇨🇳 中文文档](README.md)

</div>

---

## ✨ Key Capabilities

<table>
  <tr>
    <td width="50%" valign="top">
      <strong>🤖 AI Group Summaries</strong><br />
      7 built-in templates (including a token-saving Concise mode) + custom prompts; extracts <strong>Executive Summary, About Me (@mentions/replies), Topic Evolution, Decisions, Action Items, Quotes &amp; Mood Score</strong> — with incremental "Resume from Last Summary", cross-group briefings, smart compression, parallel chunking, and 1-click partial checkpoint resume.
    </td>
    <td width="50%" valign="top">
      <strong>💬 Search · Ask AI · Paste Mode</strong><br />
      Instant in-memory search by keyword/sender and zero-LLM shared resource extractor (links, files, mini-programs, notices); multi-turn Q&amp;A with verbatim citations; standalone Paste-Text summarization without connecting WeChat.
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <strong>📊 Leaderboards &amp; Fast Export</strong><br />
      Daily / 7-day / 30-day activity rankings, 24-hour heatmaps, clickable period hot words, and interaction graphs. Export <strong>4 Whale-Girl 2x PNG poster themes</strong>, WeChat plain text, Markdown, <strong>batch Obsidian notes</strong>, HTML, CSV, and atomic streamed <strong>Excel</strong> — with 1-click anonymized sharing.
    </td>
    <td width="50%" valign="top">
      <strong>🔌 Cloud &amp; Offline LLMs</strong><br />
      Built-in support for DeepSeek, OpenAI, Qwen, Kimi, Gemini, Zhipu, Doubao, SiliconFlow, MiniMax, OpenRouter &amp; custom endpoints. Smart direct bypass keeps domestic China APIs &amp; Webhooks reliable <strong>even while a VPN is on</strong> (with auto fallback), plus 1-click discovery for local <strong>Ollama / LM Studio / vLLM</strong> (zero API cost).
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <strong>⏰ Scheduling, Alerts &amp; MCP</strong><br />
      Auto live monitoring, keyword alerts via desktop/Webhook, daily/weekly scheduled summaries pushed to <strong>WeCom / DingTalk / Feishu</strong>, plus an optional read-only local <strong>MCP Server</strong> for Cursor, Claude Desktop, and Antigravity.
    </td>
    <td width="50%" valign="top">
      <strong>🐳 Lightweight Whale Girl UI</strong><br />
      Light/Dark theme toggle, zero-install standalone single-file EXE &amp; portable ZIP builds, plus non-admin Windows startup with silent system-tray mode.
    </td>
  </tr>
</table>

---

## 🚀 Quick Start (3 Steps)

1. **Download & Launch**: Grab `WeChatAISummary-v*-windows-x64.exe` (single-file) or the portable `.zip` from [Releases](https://github.com/Mole-33/wechat-chat-summary/releases/latest) and double-click to open the dashboard in your default browser.
2. **Connect & Pick Chats**: Keep WeChat 4.x logged in, click **Connect Local Database**, and select the groups or private chats to track (live incremental reading starts automatically).
3. **Configure AI & Summarize**: Open **Settings**, enter an API key and click **Fetch Models** (recommended model is auto-selected & saved) — or auto-discover local Ollama — then click **Start Summary**.

---

## 🛡 Privacy & Security

<table>
  <tr>
    <td width="110" align="center">
      <img src="gui/static/whale-girl-chibi.webp" alt="Chibi Whale Girl Privacy Guard" width="84" />
    </td>
    <td>
      <ul>
        <li><strong>Local Read-Only</strong>: Never injects or modifies WeChat; DB keys live in memory only and decrypted temp copies are automatically wiped on disconnect, exit, or Windows shutdown.</li>
        <li><strong>Zero Message-Body Persistence</strong>: Raw chat logs and AI summaries are never written to SQLite — only aggregate stats and hot-word indices are stored.</li>
        <li><strong>Windows DPAPI Encryption</strong>: API keys, proxy passwords, Webhook URLs/secrets, and MCP tokens are encrypted per Windows user via DPAPI.</li>
        <li><strong>Loopback Lock & PII Redaction</strong>: Binds strictly to <code>127.0.0.1</code> with per-session token & CSRF checks; optional pre-send redaction for phone numbers, emails, and secrets plus 1-click nickname anonymization when sharing.</li>
      </ul>
    </td>
  </tr>
</table>

> Note: When using cloud LLMs, messages within your chosen range are sent to your configured provider. Use local Ollama / LM Studio if you need 100% offline processing.

---

## ❓ FAQ

<details>
<summary><b>1. Do I need to turn off my VPN to connect to DeepSeek or domestic Webhooks?</b></summary>

No. Major domestic China AI APIs (DeepSeek, Qwen, Zhipu, Doubao, SiliconFlow, Kimi, MiniMax, etc.) and Webhooks (WeCom / DingTalk / Feishu) automatically bypass conflicting system VPN proxies to avoid `SSL UNEXPECTED_EOF_WHILE_READING`, while falling back to the system proxy on corporate networks.
</details>

<details>
<summary><b>2. Single-file EXE vs. Portable ZIP — which should I choose?</b></summary>

Both have identical features:
- **Standalone EXE** (`WeChatAISummary-v*-windows-x64.exe`): One portable file, zero extraction needed.
- **Portable ZIP** (`WeChatAISummary-v*-windows-x64.zip`): Unzip once for faster cold startup with zero self-extraction overhead.
</details>

<details>
<summary><b>3. What if connecting to WeChat fails with permission or key errors?</b></summary>

Ensure WeChat 4.x is logged in and unlocked. If WeChat was launched as Administrator, run this app as Administrator as well (or use the 1-click elevation prompt in the dashboard).
</details>

---

## 🛠 Run from Source & Build (Developers)

```powershell
# 1. Create venv and launch
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe gui_app.py

# 2. Run full test suite & JS syntax check
.\.venv\Scripts\python.exe -m pytest -q
node --check gui\static\app.js

# 3. Build single-file EXE + portable ZIP (outputs to dist/)
powershell -ExecutionPolicy Bypass -File .\tools\build_portable.ps1
```

---

## 📄 Credits & License

- WeChat 4.x database compatibility layer is based on [wechatauto-replica](https://github.com/fanyuantaier/wechatauto-replica) (Apache-2.0); see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
- Full release history is available in [Changelog.txt](Changelog.txt).
- Licensed under the [MIT License](LICENSE).
