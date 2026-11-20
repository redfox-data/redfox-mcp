# redfox-oauth-mcp

RedFox 公共 OAuth 授权服务器（MCP 渠道共用）。

从 redfox-data-mcp / redfox-qwen-mcp 的授权层抽出独立部署：动态客户端注册
（DCR）、授权码 + PKCE、令牌签发与轮换、撤销、ASM/PRM 元数据、同意页事务
全部在本服务；业务 MCP 函数只按共享状态存储校验 Bearer 令牌。

- 状态落后台远端存储（`REDFOX_OAUTH_STATE_SECRET` / `REDFOX_OAUTH_STATE_BASE_URL`）
- 渠道差异（豆包回调前缀、千问回调白名单与固定 client_id）集中在 `oauth.py`
- 多业务资源 PRM 按 `REDFOX_AS_RESOURCES` 生成
- 灰度：`REDFOX_AS_PATH_PREFIX=/test` 时整套端点挂 /test 前缀，元数据仍公布正式地址

内网渠道实现，禁止发布 PyPI。
