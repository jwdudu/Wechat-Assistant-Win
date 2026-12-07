# 微信聊天助手 · Windows 版

在 Windows 上**只读**读取本机微信 4.x 的聊天数据库，按会话查询、按关键词检索历史、导出 TXT/JSON，并处理图片、语音和公众号文章。

数据不出本机：不注入微信进程、不改内存、不联网上传聊天内容。

## 功能

| 能力 | 命令 | 说明 |
|---|---|---|
| 环境体检 | `doctor` | 依赖、账号目录、密钥覆盖情况、配置来源 |
| 免正文验证 | `verify` | 只验证库能否打开、表结构能否读取 |
| 会话列表 | `sessions` | 最近会话，含群聊与私聊 |
| 按名读消息 | `read` / `messages` | 指定会话最近 N 条，可正序、可带上下文 |
| 关键词检索 | `search` | 查全文索引，覆盖客户端本地保留的全部历史 |
| 导出 | `export` | TXT 或 JSON，可带附件路径 |
| 图片解密 | `image-key` / `decrypt-image` | 从本机配置推导图片密钥，把 `.dat` 解成可看的 JPG |
| 语音转写 | `read --transcribe-voice` | 读出 SILK、解码、交给本机 SenseVoice |
| 公众号正文 | `read --fetch-articles` | 把聊天里的文章卡片存成 Markdown |

## 工作原理与安全边界

三步，全部在本机完成：

1. **取钥** — `tools/extract_wechat_keys.py` 以 `PROCESS_VM_READ` 打开运行中的微信进程，只读取钥所需的内存区域，再对每个数据库做 HMAC-SHA512 校验确认密钥归属。不写目标内存、不注入、不 hook、不改注册表，普通用户权限即可，微信无需重启。
2. **保存** — `init` 逐库校验后，用当前 Windows 用户的 **DPAPI** 加密写入 `config.dpapi`。换用户或换机器都解不开。
3. **读取** — 之后所有命令用 SQLCipher 只读连接查询，按需依次尝试 `mode=ro` → `immutable=1` 快照 → 临时副本，三者都失败才报错。

唯一的对外网络请求是 `--fetch-articles`：它把文章 URL 发给 `mp.weixin.qq.com` 取正文。不加这个参数就不联网。

## 环境要求

- Windows 10 / 11（64 位）
- 微信桌面版 4.x，**需已登录并保持运行**（已验证 4.2.0.53）
- Python 3.13（64 位）
- 可选：`ffmpeg`（建议带 `libx265` 的完整构建，用于 wxgf/HEVC 图片转 JPG 和视频处理）
- 可选：本机 SenseVoice 服务（默认 `http://127.0.0.1:8003`），用于语音转写

## 安装

```powershell
git clone <本仓库地址> wechat-chat-assistant-windows
cd wechat-chat-assistant-windows

py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

没有 `py` 启动器时，第一条改成 `python -m venv .venv`（Python 需为 3.13、64 位）。

## 首次配置

1. 登录微信，**不要关闭**。
2. 取钥，输出形如 `数据库文件名=密钥` 的文本：

```powershell
.\.venv\Scripts\python.exe .\tools\extract_wechat_keys.py
```

3. 导入并加密保存：

```powershell
.\wechat.cmd --account-dir "<账号目录>\db_storage" --keys-file ".\keys_import.txt" init
```

`--account-dir` 不确定时先跑一次 `.\wechat.cmd --show-paths doctor` 看自动发现的账号目录。

4. 验证：

```powershell
.\wechat.cmd verify
.\wechat.cmd doctor
```

`verify` 返回 `verified: true` 即接通。导入成功后 `keys_import.txt` 这种明文凭据可以删除，需要时重跑取钥脚本即可。

## 常用命令

```powershell
.\wechat.cmd doctor                                   # 体检
.\wechat.cmd --json sessions --limit 10               # 最近 10 个会话
.\wechat.cmd --json read --user "群名或联系人" --limit 50
.\wechat.cmd --json read --user "某某" --limit 300 --oldest-first
.\wechat.cmd search --keyword "关键词" --days 180      # 翻更早的历史
.\wechat.cmd search --keyword "关键词" --deep           # 索引缺失时补解码正文
.\wechat.cmd export --user "精确会话名" --limit 100 --output ".\会话.txt"
.\wechat.cmd export --user "群名" --decrypt-images --output ".\群聊.json" --json
```

要点：

- `--user` 的名字匹配会先做 NFKC 折叠并忽略空格、表情、大小写，手打走形也能命中；归一化后仍有多个候选时才需要人工选定。
- `--json` 加在子命令前，输出结构化结果，便于后续处理。
- 每次导出请给新的目标文件或图片目录，避免覆盖上一次的结果。

## 输出与配置位置

| 内容 | 路径 |
|---|---|
| 加密配置 | `%LOCALAPPDATA%\wechat-chat-assistant-windows\config.dpapi` |
| 导出文件默认目录 | `~\Documents\wechat_chat_exports\` |
| 多账号 | 用 `--config` 指定独立配置文件，后续命令保持一致 |
| 多账号数据根 | 环境变量 `WECHAT_FILES_ROOT` 指向含各账号的 `xwechat_files` |

## 常见问题

**`doctor` 显示 `db_keys` 少于库总数**
微信新建了消息分片，那份库还没有密钥。重跑取钥脚本，再 `.\wechat.cmd init --merge`，约 20 秒，不用重启微信。

**`master_key: missing`**
预期状态，不是故障。Windows 版不保存 PBKDF2 主口令，新分片靠重跑取钥补齐。

**`verify` 在受限进程里全部 failed**
只读兜底会自动降级到快照或临时副本；三种都失败才报错，错误信息里会带原始原因。

**`read` 找不到会话名**
先 `sessions` 确认真实名字；名字里的表情、空格、大小写不影响匹配。同名的多个会话会列出候选而不是乱猜。

**`wxgf` 转 JPG 或视频处理失败**
PATH 里的 `ffmpeg` 需要带 `libx265`。可以用 `ffmpeg -hide_banner -encoders | findstr libx265` 自查。

**语音转写没结果**
需要本机 SenseVoice 在跑。服务不可达时该条会跳过并提示，不影响其余导出。

## 项目结构

```
wechat.cmd                     启动入口，调用项目内 Python 环境
wechat_chat_assistant.py       主程序：取数、解析、导出、诊断
test_windows.py                回归测试，自建临时加密库，21 项
requirements.txt               依赖
tools/extract_wechat_keys.py   从运行中的微信只读取钥
.agents/skills/                给 AI 助手用的技能说明与配置
```

仓库里不含测试素材、账号数据、导出结果和本地凭据；这些都在 `.gitignore` 里。

## 测试

```powershell
.\.venv\Scripts\python.exe -B test_windows.py
```

测试会自建临时加密数据库，覆盖消息解析、全文索引、图片解密、语音链路、导出、编码等；语音识别服务和文章网页使用模拟响应，图片与音频编解码实际执行。需要 `ffmpeg` 在 PATH 中（含 `libx265`）。全部通过时输出 `21/21 checks passed`。

## 来源

Windows 移植版，功能对齐 macOS 原版；两版共用同一套会话查询与消息解析逻辑，Windows 侧改为从运行中的微信只读取钥 + DPAPI 保存，替代 macOS 的 LLDB 截获路径。

## 许可

暂未指定开源许可，默认保留所有权利。需要用于其他场景请先联系作者。