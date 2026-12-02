# redfox-workbuddy-mcp

红狐数据的 WorkBuddy Connector 渠道 MCP 服务。与 redfox-data-mcp 同源同工具面（find / describe / call / result 四工具 + 同一目录），独立部署、互不依赖，按 WorkBuddy「MCP + Skill」接入模式与 `mcp_oauth`（DCR 动态注册）规范差异化实现 OAuth。

| 工具 | 作用 |
| --- | --- |
| `find` | 用一句话找能力，最多 6 条。按词匹配，没有匹配不换平台 |
| `describe` | 读 1 到 10 个能力的参数和示例 |
| `call` | 按能力编号调用一次。参数不合法时不请求上游 |
| `result` | 用 `call` 超时返回的 `taskId` 查询异步任务 |

## WorkBuddy 接入要点

- `mcp_oauth` 动态注册：`/register`（RFC 7591）开放 DCR，`/.well-known/oauth-protected-resource`（RFC 9728）与 `/.well-known/oauth-authorization-server`（RFC 8414）元数据齐备；另挂 `/oauth/register`、`/oauth/authorize`、`/oauth/token` 别名，按文档硬编码路径的客户端也能走通；
- 回调域名通配：WorkBuddy 按 connector `source` 自动生成回调 URI，无法逐条预注册，放行 `*.workbuddy.cn`、`*.codebuddy.cn`、`copilot.tencent.com`（HTTPS、多级子域名）；精确回调可用 `REDFOX_WORKBUDDY_CALLBACK_URIS` 追加（逗号或换行分隔）；
- 客户端形态双兼容：DCR 显式声明 `client_secret_basic/post` 的按机密客户端注册（server-side 模式持有 secret 换令牌），未声明的归一公开客户端（`token_endpoint_auth_methods_supported` 含 `none`，不带 secret 换令牌）；
- 固定客户端兜底：DCR 不可用时 `client_id=workbuddy` 自动可用（`REDFOX_OAUTH_FIXED_CLIENT_ID` 可覆盖）；
- 授权码 + PKCE（S256），token 端点下发 `refresh_token` 并支持轮换刷新；
- 未携带凭证的 `/mcp` 请求返回 401。

## 运行

```bash
export REDFOX_MCP_AUTH_MODE=oauth
export REDFOX_MCP_OAUTH_BASE_URL="https://mcp.redfox.hk"
export REDFOX_OAUTH_STATE_SECRET="与账号侧后台约定的共享密钥"
python -m redfox_workbuddy_mcp --transport http --host 0.0.0.0 --port 8080
```

API Key 模式（与 data-mcp 相同）：

```bash
export REDFOX_API_KEY="YOUR_API_KEY"
python -m redfox_workbuddy_mcp --transport http --host 0.0.0.0 --port 8080
```

目录由 `scripts/extract_catalog.py` 从现有 `redfox-*-mcp` 的 `server.py` 生成（与 data-mcp 同一份脚本）。
