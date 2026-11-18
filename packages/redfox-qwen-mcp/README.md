# redfox-qwen-mcp

红狐数据的千问办公（QwenWork）渠道 MCP 服务。与 redfox-data-mcp 同源同工具面（find / describe / call / result 四工具 + 同一目录），独立部署、互不依赖，只按千问办公连接器规范差异化实现 OAuth。

| 工具 | 作用 |
| --- | --- |
| `find` | 用一句话找能力，最多 6 条。按词匹配，没有匹配不换平台 |
| `describe` | 读 1 到 10 个能力的参数和示例 |
| `call` | 按能力编号调用一次。参数不合法时不请求上游 |
| `result` | 用 `call` 超时返回的 `taskId` 查询异步任务 |

## 千问办公接入要点

- 公共客户端：换令牌不带 `client_secret`，授权服务器元数据公布 `token_endpoint_auth_methods_supported` 含 `none`；
- 固定客户端兜底：DCR 不可用时 `client_id=qwenwork`（`client_name=QwenWork`）自动可用，无需预写注册表；
- 回调白名单精确匹配（不支持前缀/通配），默认放行生产深链 `qwenwork-cn://mcp-oauth`、Nango 代理 `https://nango.qwenwork.cn/oauth/callback`，以及文档列出的 dev / canary / review 变体；平台更新清单时用 `REDFOX_QWEN_CALLBACK_URIS` 追加（逗号或换行分隔）；
- 授权码 + PKCE（S256），token 端点下发 `refresh_token` 并支持轮换刷新；
- 未携带凭证的 `/mcp` 请求返回 401。

## 运行

```bash
export REDFOX_MCP_AUTH_MODE=oauth
export REDFOX_MCP_OAUTH_BASE_URL="https://mcp.redfox.hk"
export REDFOX_OAUTH_STATE_SECRET="与账号侧后台约定的共享密钥"
python -m redfox_qwen_mcp --transport http --host 0.0.0.0 --port 8080
```

API Key 模式（与 data-mcp 相同）：

```bash
export REDFOX_API_KEY="YOUR_API_KEY"
python -m redfox_qwen_mcp --transport http --host 0.0.0.0 --port 8080
```

目录由 `scripts/extract_catalog.py` 从现有 `redfox-*-mcp` 的 `server.py` 生成（与 data-mcp 同一份脚本）。
