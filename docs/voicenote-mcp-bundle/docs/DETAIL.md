# VoiceNote MCP 连接器（配置型 bundle）

通过 `@deepseek-ai/dsh-mcp-client` 以 stdio 方式连接本机 VoiceNote MCP 服务器。

- 命令：`/Users/glennchou/Apps/voicenote/.venv/bin/python -m voicenote.mcp_server`
- 工作目录：`/Users/glennchou/Apps/voicenote`
- 单次工具调用超时：30 分钟（本地转写长录音需要几分钟到几十分钟）
- `failOnStartupError: true`：启动失败直接报错，便于调试；稳定后可改为 `false`

工具（`mcp__voicenote__*`，共 9 个）：
`sync_new_recordings`、`transcribe_file`、`list_transcripts`、`get_transcript`、
`get_my_speech`、`label_speaker`、`list_people`、`export_speaker_audio`、`assess_pronunciation`
