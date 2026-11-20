"""RedFox MCP 共享基础设施 — 各平台 MCP server 的统一运行时与启动入口"""

from redfox_business_core.runtime import (
    API_KEY_GUIDE,
    API_KEY_GUIDE_HTTP,
    TASK_PENDING_MSG,
    api_key_from_headers,
    call,
    get_client,
    is_done,
    poll,
    require_api_key_enabled,
    run_task,
    set_transport,
)
from redfox_business_core.server import create_server, serve

__all__ = [
    "API_KEY_GUIDE",
    "API_KEY_GUIDE_HTTP",
    "TASK_PENDING_MSG",
    "api_key_from_headers",
    "call",
    "get_client",
    "is_done",
    "poll",
    "require_api_key_enabled",
    "run_task",
    "set_transport",
    "create_server",
    "serve",
]
