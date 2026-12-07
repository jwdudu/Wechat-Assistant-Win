# 本地配置与验证

从加载的 SKILL.md 定位脚本。全局参数 `--config`、`--keys-file`、`--account-dir`、`--json`、`--show-paths` 必须放在子命令前。

配置优先级：显式 `--config` > 环境变量 `WECHAT_CHAT_CONFIG` > `%LOCALAPPDATA%\wechat-chat-assistant-windows\config.dpapi`。配置文件用 Windows DPAPI 加密，密文与当前 Windows 用户绑定，复制到别的账号或别的机器都解不开。同一台电脑的多个 Agent 可共享现有配置，免于重复提取或复制密钥。

`doctor` 检查依赖和配置状态。`verify` 从配置加载密钥，通过 `SELECT count(*) FROM sqlite_master` 验证四个必要库；不查询联系人和消息行，不输出密钥、账号标识或表名。失败返回非零。需要真实会话验证时，按用户指定的单个会话做小窗口查询。

`init` 导入 `--keys-file` 指定的凭据文件（默认 `~\Documents\wechat_keys.txt`），每行一个 `数据库文件名=密钥`。导入前逐库用 page1 HMAC 校验，验证不通过则整次导入失败且保留原有配置。`init --merge` 追加新密钥并保留图片凭据，`init --force` 整个替换，只用于换号。配置缺失时读命令明确要求先运行 `init`，不隐式写入配置。安装测试使用 `doctor` 和 `verify`。

密钥文件是明文中间产物，导入成功后即可删除：配置里已是 DPAPI 密文，需要时用 `tools/extract_wechat_keys.py` 重新生成。不要把它放进版本库、同步网盘、压缩包或模型上下文。用户可以只给一个本地文件路径供脚本读取，无需粘贴密钥值。

`voice_transcripts.dpapi` 与配置同目录，用同一套 DPAPI 保护，缓存转写结果；删除它会触发重新转写，不影响密钥。