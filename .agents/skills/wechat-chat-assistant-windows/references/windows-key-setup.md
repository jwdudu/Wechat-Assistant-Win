# Windows 首次取得数据库密钥

仅在安全配置缺失、且本机没有可用的 `wechat_keys.txt` 时使用。

本文只适用于 Windows 微信 4.x（`Weixin.exe`）。macOS 的过程见原交付包，两者不通用：Mac 依赖关闭 SIP + LLDB 读取派生口令，Windows 不需要，也不需要管理员权限、不需要退出或重启微信。

把下文 `<PROJECT_DIR>` 换成本次加载的 SKILL.md 所在项目根的绝对路径。

## 前置条件

开始前确认：

- 微信已安装，且目标账号**处于登录状态**（密钥只在已登录进程的内存里）。
- 使用当前登录的 Windows 用户运行即可，**不需要管理员**。
- 用户不会把密钥粘贴到对话里；密钥只写到本机文件。
- 用户知情：脚本会只读扫描微信进程内存，不改数据、不注入、不改注册表。

若目标账号当前未登录，先让用户登录该账号再执行；未登录账号的库不在内存中，取不到密钥。

## 运行取钥脚本

```powershell
cd "<PROJECT_DIR>"
.\.venv\Scripts\python.exe .\tools\extract_wechat_keys.py
```

脚本行为：

1. 枚举 `Weixin.exe` 进程，用 `PROCESS_VM_READ` 只读打开。
2. 在进程内存定位 WCDB 的 `com.Tencent.WCDB.Config.Cipher` 配置对象；该对象里的密钥字面量经固定掩码异或混淆，脚本按掩码还原出 `x'<64位密钥><32位盐值>'`。
3. 用 SQLCipher 4 的 page1 HMAC-SHA512 规则，把每个候选密钥对每个库逐一校验；校验通过才认为属于该库。
4. 写出 `数据库文件名=密钥` 的明文文本，默认落在账号目录同级。

脚本不打印密钥值，只报告匹配到的库名与输出路径。约 10–20 秒完成，微信保持可用。

## 校验与导入

```powershell
.\wechat.cmd --account-dir "账号目录\db_storage" --keys-file "上一步输出的 keys.txt" init
.\wechat.cmd verify
```

`init` 会再逐库校验一次，通过后用 DPAPI 保存配置。`verify` 只查 schema，不读正文，返回 `verified: true` 说明所列库都能解密。

`init --merge` 追加并保留已有字段（含图片凭据），`init --force` 整个替换，只用于换号。

导入成功后那份明文 `keys.txt` 可以删除：配置里已是 DPAPI 密文，需要时重跑脚本即可。不要把它放进版本库、同步网盘或压缩包。

## 关于 `master_key`

Mac 版会从 LLDB 拦截的 PBKDF2 调用里取出一次口令，写成 `master_key = x'...'`，之后新分片在本地推导密钥。Windows 版**不复刻这一步**，原因是：

- 该口令只在启动派生密钥时短暂出现在调用栈上，静态内存里没有可直接取用的副本；要拿它必须挂钩进程内的 KDF 调用，属于注入，和本项目"只读、不干预微信"的边界冲突。
- 每库密钥是 `PBKDF2-HMAC-SHA512(口令, 库文件前 16 字节, 256000, 32)`，由口令单向推出，已知每库密钥无法反推口令。

等价做法：微信新开分片时，`doctor` 的 `dbs_without_key` 会列出缺密钥的库，重跑一次取钥脚本再 `init --merge` 即可。Windows 的提取不重启、不关权限，成本约 20 秒，比 Mac 的一次性口令更省事，结果一致：新分片可读。

`doctor` 里 `master_key: missing` 是预期状态，不代表故障。

## 新分片与换号

- 新分片（`message_1.db`、`media_1.db` 等）：重跑取钥脚本 → `init --merge` → `verify`。
- 换号或重装微信：用 `--config` 指定新配置文件，重新取钥后 `init`；旧账号的配置文件保留即可，互不影响。
- 多账号同时存在时，每次只处理当前登录的那个：未登录账号的密钥不在内存里。

## 图片密钥

图片解密另有一套：`image-key` 从本机 `%APPDATA%\Tencent\xwechat\net*\kvcomm` 文件名里的数字种子 + 账号 wxid 推导 AES 与 XOR 值，抽样跨月校验后写入同一份 DPAPI 配置，不需要管理员，也不需要本文件的提取脚本。

```powershell
.\wechat.cmd image-key
```

校验失败或换号后用 `.\wechat.cmd image-key --force` 重新推导。

## 失败处理

- 未发现 `Weixin.exe`：先登录微信。
- 匹配数为 0：确认登录的是目标账号；确认微信版本为 4.x；把 `--account-dir` 指到该账号的 `db_storage` 再试。
- 缺少必需库（`session.db`/`contact.db`/`message_0.db`）：多为账号目录选错，或多账号混用。
- 反复失败时停止重试，如实报告已尝试的路径和范围，不猜测密钥。

## 安全边界

- 只读：`OpenProcess` 仅申请读取权限；不写目标内存、不注入、不 hook、不改注册表、不修改数据库文件。
- 数据库以共享读方式打开前 4096 字节做校验，微信可继续运行。
- 密钥文件是明文中间产物，导入后即可删除；配置由 DPAPI 绑定当前 Windows 用户。
- 取到的密钥只用于本机只读查询，不写入可分发的 Skill 包、不上传。