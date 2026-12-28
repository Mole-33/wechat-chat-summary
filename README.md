# 微信群聊 AI 总结助手

面向 64 位 Windows 10/11 与微信 4.x 的本地只读群聊统计和 AI 总结工具。双击 EXE 后会使用 Windows 默认浏览器打开本地看板。

版本更新记录请查看 [Changelog.txt](Changelog.txt)。

## 功能

- 用户选择当前微信账号以及一个或多个群聊，已连接后自动锁定连接按钮防止误触并在后台自动启动本地增量实时读取，支持随时断开清理临时副本。
- 从微信 4.x 本地 SQLCipher 数据库读取历史文字与富消息（**引用回复、网页/公众号链接、群文件、合并转发记录、小程序与群公告**），支持跨群纯内存关键词与**按发言人组合检索**（空格=且、`|`=或、一键导出 MD/TXT/JSON 聊天记录、一键聚焦 AI 总结）、**离线历史话题索引回溯**（基于本地 SQLite 聚合热词，零正文落盘）、**「资源清单」零 AI 费用提取器**（一键汇总并按类型筛选群内链接、文件、小程序、群公告与转发记录，可复制 Markdown 资源表）、**「AI 问问群聊」**（支持跨群多轮上下文追问、总结卡片一键带入上下文追问与原文证据溯源）以及 **「粘贴文本总结」**（无需连接微信即可总结私聊/会议/转发记录），针对 4 MiB 预分配常驻 WAL 与高频 checkpoint 启用增量页指纹同步。
- 保留发言排行（支持**单日 / 近 7 天周榜 / 近 30 天月榜**切换、群员搜索、“我”标识、趣味勋章、一键复制微信群文字简报）、字数、活跃时段、**本地高频热词云（点击即搜）**、**今日高频互动关系榜（引用回复 / @提及）**、**近 14 天活跃趋势图**、历史缓存日期离线回查与 Excel 手动导出（内置公式注入转义、非法字符清洗、32,767 字符上限截断、冻结表头与文件占用自动降级命名）。
- 支持任意起止时间、快捷时段（近 1 小时 / 今天 / 昨天 / 近 24 小时 / 本周 / 近 7 天）、「🔖 接上次总结」阅读书签续读与**最近 N 条消息上限**，内置 6 套场景总结模板、**可复用自定义模板管理（最多 20 套）**、**分群独立模板绑定**、**全局排除机器人/水群词降噪过滤**、自定义补充提示词与**云端发送前隐私脱敏**（手机号/邮箱/证件号/银行卡/API 密钥），自动提炼 **「与我相关（@我/回复我）」** 板块与**群聊氛围温度计**，可摘录群聊金句、一键生成**跨群联合总览**、逐条勾选并会话内持久化待办事项，以及切换查看本次会话最近 20 条总结记录。
- 长记录按 Token **并发分段总结**并进行**多轮分层合并**，内置**内存级分段断点续跑缓存**（单段失败重跑复用已完成分段免重复计费）、**同参数重复总结 0 Token 去重**（支持「强制重跑」）、防提示词注入、占位符防幻觉、连发刷屏折叠降噪、超长单条切分与总结途中**一键取消**，实时展示单调进度、耗时与会话累计 Token 用量；支持**一键脱敏分享导出**（匿名化群员昵称 `成员A/B` + 敏感凭据遮蔽，支持 Markdown / HTML）。
- 支持 OpenAI、DeepSeek、Kimi (Moonshot)、Google Gemini、通义千问、智谱、豆包、硅基流动、MiniMax、OpenRouter 及自定义兼容接口，内置 **一键自动发现本机 Ollama / LM Studio / vLLM**（自动配置免 Key 与本地直连绕过代理），并可在折叠高级参数中配置超时、分段 Token、并发数、采样温度与 JSON 模式。
- 内置可选 **本机只读 MCP Server（`POST /mcp`，JSON-RPC 2.0 Streamable HTTP）**：默认关闭，启用后经独立 DPAPI 加密 Bearer 令牌鉴权并可选强制 PII 脱敏，暴露 **9 个只读工具**（含周期周/月榜、零费用群内资源清单提取与离线历史话题检索）及 **3 套开箱即用 MCP Prompts**（支持批处理请求与脱敏总结输出），一键复制配置即可供 Cursor、Claude Desktop、Antigravity、Windsurf 等 AI 客户端直接检索与总结微信群聊/私聊。
- 支持多个平台配置、模型列表获取、手动模型名、删除配置、自动记住当前平台，以及带鉴权的 HTTP/HTTPS 代理（支持单独清空代理密码）。
- 支持应用运行期间的 **每天 / 仅工作日 / 每周周报** 定时增量总结（含 15 分钟休眠唤醒补触发窗口）、**1 对 1 私聊会话可选加载**、**实时关键词监控提醒**（高亮标签、「仅看提醒」筛选、按群冷却防刷屏桌面通知）与**多平台 Webhook 推送**（企业微信 / 钉钉加签 / 飞书卡片加签 / 通用 JSON，支持手动推送、定时自动推送与关键词命中自动推送）。
- 支持一键复制/保存 **4 套主题 2x 高清总结海报长图 PNG**（深海鲸鱼 / 早报纸媒 / 极简白卡 / 极客终端，可直接 Ctrl+V 发群）、一键复制**微信纯文本日报**（无 Markdown 噪声、自动省略空小节）、**Obsidian / 本地笔记库一键归档**（带 YAML Frontmatter 与 Tasks 复选框，亦可选定时自动归档）、Markdown / Obsidian / 可打印 HTML / JSON / 纯文本下载，以及带 Ed25519 签名、仓库绑定与 SHA-256 校验的更新检查。
- 看板采用 DeepSeek 风格与 Q 版大鲸鱼视觉，支持深色/浅色双主题切换、原生 Windows 系统托盘（关闭标签页后可双击托盘随时重开看板或右键安全退出）、可选 Windows 当前用户开机自启动、非敏感配置备份导入导出、可排序发言排行榜、日期快捷步进、多群总结快捷导航与批量复制、一键复制待办清单。

## 隐私与安全设计

- **仅内存持钥**：微信数据库密钥每次启动从当前微信进程重新取得，仅驻留内存，不写入磁盘。
- **临时副本自动清理**：解密工作副本位于系统临时目录，断开连接或退出应用时清理；解密采用临时文件原子替换。
- **零正文落库**：原始消息正文和 AI 总结不写入应用数据库；应用仅在 SQLite WAL 模式下通过显式读写事务持久化聚合统计（群名、成员昵称、每日条数/字数/时段）与最小化调度位置。
- **本地加密存储**：API Key、代理密码与 Webhook 地址/加签密钥均使用 Windows DPAPI 绑定当前 Windows 用户加密保存；代理 URL 中的内嵌凭据会自动剥离，绝不以明文写入 `settings.json`；密钥文件损坏时自动备份为 `secrets.bin.bak` 防止覆盖丢失。
- **本地看板防护**：本地 HTTP 服务仅监听 `127.0.0.1`，每次启动生成随机一次性会话令牌并换取 `HttpOnly; SameSite=Strict` Cookie；强制校验 `Host`、`Origin`、`Sec-Fetch-Site` 与 HTTP `Content-Security-Policy`（含 `script-src 'self'` 与 `frame-ancestors 'none'`），防范跨站请求与 DNS 重绑定。
- **更新安全校验**：更新包及所有 HTTP 重定向跳点均限制在 GitHub 官方 HTTPS 白名单内，限制最大体积（500 MB），先写入临时文件并核验 Ed25519 签名与 SHA-256 后再原子落盘。
- **数据边界**：云端调用会发送用户确认范围内的原始昵称与文字消息，具体留存规则由所选服务商决定；Excel、Markdown 或 TXT 只有用户主动导出时才会写入磁盘。

本工具不注入、不修改微信进程，只读取本机当前用户明确授权的数据。微信升级可能改变数据库结构；请勿将“只读”理解为对账号风险或兼容性的绝对保证。

## 源码运行

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe gui_app.py
```

> 说明：`core/reporter.py` 仅在命令行表格打印时按需加载 `rich`，桌面 GUI 与便携版构建无需安装 `rich`。

## 测试与 CI

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

- 仓库内置 [.github/workflows/ci.yml](.github/workflows/ci.yml)，在 `main` 分支的 `push` / `pull_request` 上自动运行 Windows Python 3.11 / 3.12 语法检查、完整 `pytest` 测试套件与前端 `node --check gui/static/app.js`。
- 仓库内置 [.github/workflows/release.yml](.github/workflows/release.yml)，在推送/合并到 `main` 或推送 `v*` 标签时自动跑通测试、通过 PyInstaller 打包 Windows x64 便携版压缩包，并自动创建或更新对应的 GitHub Release（若在仓库 Secrets 中配置了 `UPDATE_SIGNING_PRIVATE_KEY`，将一并生成并上传 Ed25519 签名清单 `update-manifest.json`）。
- 真实微信测试默认跳过。只有在用户明确授权了测试群和时间范围后，才可设置 `WECHAT_REAL_TEST=1` 运行 `tests/test_integration.py`。测试不得输出正文。

## 构建便携版

```powershell
powershell -ExecutionPolicy Bypass -File .\tools\build_portable.ps1
```

产物位于 `dist/WeChatAISummary-v<版本>-windows-x64.exe`（单文件免解压绿色版 EXE，内置 Q 版大鲸鱼图标与版本信息）以及 `dist/WeChatAISummary/` 和 `dist/WeChatAISummary-v<版本>-windows-x64.zip`（目录解压秒开便携版 ZIP；脚本末尾会自动输出两者的 SHA-256 校验值，并在打包前自动清理日志与隐私文件）。

## 签名更新

首次开发时运行 `tools/generate_update_keys.py` 生成 Ed25519 密钥。私钥位于被 Git 忽略的 `.secrets/`，绝不能提交或上传。发布 ZIP 后使用：

```powershell
.\.venv\Scripts\python.exe tools\build_update_manifest.py `
  --asset "dist\WeChatAISummary-v1.2-windows-x64.zip" `
  --url "https://github.com/Mole-33/wechat-chat-summary/releases/download/v1.2/WeChatAISummary-v1.2-windows-x64.zip" `
  --version "1.2" --adapter-version "wechat4-1.2.2.3" `
  --private-key ".secrets\update-signing-key.pem" `
  --output "dist\update-manifest.json"
```

把 ZIP 与 `update-manifest.json` 一起上传到 GitHub Release（或在仓库 Settings → Secrets and variables → Actions 中配置 `UPDATE_SIGNING_PRIVATE_KEY` 为私钥 PEM 内容，由 `release.yml` 自动签发上传）。应用只会下载签名有效且 SHA-256 匹配的更新包。

## 第三方组件

微信 4.x 数据库兼容层基于 Apache-2.0 许可的 [wechatauto-replica](https://github.com/fanyuantaier/wechatauto-replica)，详见 `THIRD_PARTY_NOTICES.md` 和 `vendor/LICENSE.wechatauto-replica`。

## License

MIT
