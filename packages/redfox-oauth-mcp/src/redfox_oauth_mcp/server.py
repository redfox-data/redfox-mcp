"""公共授权服务器入口。

FC 启动命令：python3 -m redfox_oauth_mcp --host 0.0.0.0 --port 8080
（必须 --host 0.0.0.0，默认 127.0.0.1 FC 探测不到）
"""

from __future__ import annotations

import argparse
import os


def main() -> None:
    import uvicorn

    from redfox_oauth_mcp.app import build_app

    parser = argparse.ArgumentParser(
        prog="redfox-oauth-mcp", description="RedFox 公共 OAuth 授权服务器"
    )
    parser.add_argument("--host", default=os.getenv("REDFOX_MCP_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.getenv("REDFOX_MCP_PORT", "8080")))
    args = parser.parse_args()

    uvicorn.run(build_app(), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
