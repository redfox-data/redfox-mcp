# redfox-basic-mcp

面向零散用户直接测试的 RedFox 数据 MCP（基础渠道）。参照 redfox-qwen-mcp 开发，
OAuth 授权方式，工具面为 find / describe / call（无 result）。

能力范围：

- 只开放**同步数据查询**能力（搜索、详情、榜单、账号作品、评论等）
- 不提供异步能力：AI 搜索、图片/视频生成、视频文案提取等
- 不提供实时接口（如头条实时搜索）
- 过滤在 `search.py` 的 `load_catalog` 处统一执行，目录文件与 qwen 包同源，
  更新时先运行 `python scripts/extract_catalog.py` 重新生成 `catalog.json`

渠道标识：

- 调用上游时 `source=basic`（`dispatch.py` 的 `CALL_SOURCE`）
- 同意页与引导链接带 `source=basic`

工具：

- `find(query, platform, category)`：词面检索能力目录。打分按字段分层
  （能力名 > 摘要 > 编号/参数），「搜索」「获取」这类泛词降权，
  去掉平台名后的查询主体完整命中能力名时额外加分，让实词主导排序
- `describe(ids)`：读取能力参数、必填项与示例调用
- `call(capability, **kwargs)`：调用能力，参数不合法时不发起上游请求

OAuth：

- 与 redfox-qwen-mcp 同源的协议实现（DCR 动态注册 + 公开客户端 + PKCE S256，
  状态落账号侧后台表，见 oauth_store.py）
- 零散用户使用任意 MCP 客户端时走标准 DCR；不支持 DCR 的客户端用
  `REDFOX_OAUTH_FIXED_CLIENT_ID` 指定的预注册 client_id 兜底（默认 `basic`）
- 回调白名单默认为空，需要放行固定客户端回调时用
  `REDFOX_OAUTH_CALLBACK_URIS` 追加（逗号或换行分隔，精确匹配）
- 其余环境变量与 redfox-qwen-mcp 一致：`REDFOX_MCP_AUTH_MODE`、
  `REDFOX_MCP_OAUTH_BASE_URL`、`REDFOX_MCP_OAUTH_RESOURCE_BASE_URL`、
  `REDFOX_MCP_PATH`（多渠道共用域名时设 `/basic/mcp`）、
  `REDFOX_OAUTH_STATE_SECRET`、`REDFOX_OAUTH_STATE_BASE_URL`

本包不发布 PyPI，仅供本地 / 云部署使用。
