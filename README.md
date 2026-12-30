<div align="center">

<img src="gui/static/whale-girl-avatar.webp" alt="鲸鱼娘头像" width="96" />

# 🐳 微信群聊 AI 总结助手 · 鲸鱼娘看板

**简体中文** | [English](README.en.md)

[![Latest Release](https://img.shields.io/github/v/release/Mole-33/wechat-chat-summary?color=4d6bfe&label=最新版本)](https://github.com/Mole-33/wechat-chat-summary/releases/latest)
[![Platform](https://img.shields.io/badge/平台-Windows%2010%2F11%20x64-0078d4)](https://github.com/Mole-33/wechat-chat-summary/releases/latest)
[![WeChat](https://img.shields.io/badge/微信-4.x%20本地只读-07c160)](https://github.com/Mole-33/wechat-chat-summary/releases/latest)
[![License](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

> 面向 **Windows 10/11 + 微信 4.x** 的轻量级本地只读群聊统计与 AI 总结工具。<br />双击单文件 EXE 即开即用，让**鲸鱼娘**帮你把几千条水群消息浓缩成一页清晰日报 ✨

<p>
  <img src="gui/static/whale-girl-banner.jpg" alt="DeepSeek 鲸鱼娘主题看板横幅" width="760" />
</p>

[⬇️ 下载最新版 EXE / ZIP](https://github.com/Mole-33/wechat-chat-summary/releases/latest) · [📋 更新日志](Changelog.txt) · [🇬🇧 English Docs](README.en.md)

</div>

---

## ✨ 核心功能

- **🤖 一键 AI 群聊总结**：自由选择群聊与时间段（支持「接上次总结」增量续读），自动提炼**核心摘要、与我相关（@我/回复我）、主要话题、关键结论、待办清单、群聊金句与氛围评分**；长记录并发分段 + 断点续跑 + 智能降噪省 Token。
- **💬 跨群搜索 · 问问群聊 · 粘贴即总结**：纯内存按关键词/发言人秒搜历史消息与共享资源（链接/文件/小程序/群公告），支持自然语言多轮追问并附原文依据；无需连接微信也可直接粘贴聊天或会议记录生成总结。
- **📊 群聊排行榜与极速导出**：支持单日 / 周榜 / 月榜发言统计、24 小时活跃分布、热词云与互动关系榜；一键导出 **4 套鲸鱼娘高清海报长图 PNG**、微信纯文本日报、Markdown、Obsidian 笔记、HTML、CSV 与超快流式 **Excel**，支持**一键脱敏分享**。
- **🔌 全平台大模型 + 本地免费模型**：内置 DeepSeek、OpenAI、通义千问、Kimi、Gemini、智谱、豆包、硅基流动、MiniMax、OpenRouter 及自定义接口，支持**一键发现本机 Ollama / LM Studio / vLLM** 零费用离线总结。
- **⏰ 自动定时、关键词提醒与推送**：支持实时读取、关键词命中桌面/Webhook 提醒、每日/每周定时总结并自动推送至**企业微信 / 钉钉 / 飞书**，亦可选开启只读 **MCP Server** 供 Cursor / Claude Desktop 等 AI 客户端直接调用。
- **🐳 DeepSeek 鲸鱼娘轻量看板**：深浅双主题随心切换，单文件绿色 EXE（约 14.6 MB）免安装，内置系统托盘驻留。

---

## 🚀 3 步快速上手

1. **下载打开**：前往 [Releases 页面](https://github.com/Mole-33/wechat-chat-summary/releases/latest) 下载单文件版 `WeChatAISummary-v*-windows-x64.exe`（或解压便携版 `.zip`），双击运行后自动打开默认浏览器看板。
2. **连接并选群**：保持微信 4.x 已登录，点击「授权并连接本地数据库」，勾选需要统计或总结的群聊（连接后自动开启后台实时读取）。
3. **填 Key 开总结**：点右上角「设置」选择 AI 平台填入 API Key（或点击自动发现本机 Ollama），回到主页选好时间范围，点击「开始总结」即可！

---

## 🛡 隐私与安全承诺

<table>
  <tr>
    <td width="110" align="center">
      <img src="gui/static/whale-girl-chibi.webp" alt="Q 版鲸鱼娘守护隐私" width="84" />
    </td>
    <td>
      <ul>
        <li><strong>纯本地只读</strong>：不注入、不修改微信进程；数据库密钥仅驻留内存，临时解密副本在断开或退出时自动清除。</li>
        <li><strong>零正文落盘</strong>：聊天原文与 AI 总结永不写入本地 SQLite，仅保存聚合统计数据。</li>
        <li><strong>系统级加密</strong>：API Key、代理密码、Webhook 与 MCP 令牌均由 Windows DPAPI 绑定当前用户加密保存。</li>
        <li><strong>脱敏与防越权</strong>：仅监听 <code>127.0.0.1</code> 并强制会话令牌校验；云端总结前支持一键遮蔽手机号、邮箱与密钥。</li>
      </ul>
    </td>
  </tr>
</table>

> 提示：选择云端大模型时，所选时间范围内的文字消息会发送至您配置的模型服务商；如需完全不出本机，请使用 Ollama / LM Studio 本地模型。

---

## 🛠 源码运行与打包（开发者）

```powershell
# 1. 创建环境并运行
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe gui_app.py

# 2. 运行单元测试
.\.venv\Scripts\python.exe -m pytest -q

# 3. 一键打包单文件 EXE + 便携 ZIP（输出至 dist/）
powershell -ExecutionPolicy Bypass -File .\tools\build_portable.ps1
```

---

## 📄 致谢与协议

- 微信 4.x 本地数据库读取兼容层基于 Apache-2.0 协议的 [wechatauto-replica](https://github.com/fanyuantaier/wechatauto-replica)，详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
- 完整版本演进记录请查看 [Changelog.txt](Changelog.txt)。
- 本项目采用 [MIT License](LICENSE) 开源。
