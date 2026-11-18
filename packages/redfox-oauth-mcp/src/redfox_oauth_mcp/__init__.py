"""RedFox 公共 OAuth 授权服务器。

从 redfox-data-mcp / redfox-qwen-mcp 的授权层抽出，独立部署，服务所有
OAuth 渠道 MCP（豆包办公、千问办公、后续新增渠道）。状态仍落后台
（oauth_store），业务函数按存储里的令牌校验 Bearer，与授权服务器解耦。

内网渠道实现，禁止发布 PyPI。
"""

__version__ = "0.1.0"
