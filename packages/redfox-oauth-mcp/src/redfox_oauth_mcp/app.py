"""公共授权服务器应用：挂 provider 路由 + 多资源 PRM + 渠道兼容中间件。

与业务包（redfox-data-mcp / redfox-qwen-mcp）的 oauth_http 差异：

- 没有 /mcp 端点，也没有 API Key 兼容通道——本服务只发令牌，不校验；
- PRM（RFC 9728）按 REDFOX_AS_RESOURCES 逐资源生成，每个业务 MCP 一条
  （/.well-known/oauth-protected-resource/data/mcp、/qwen/mcp ……），全部
  指向本授权服务器；
- 支持 REDFOX_AS_PATH_PREFIX 灰度前缀：设为 /test 时整套端点挂在
  /test/authorize、/test/token …… 下，元数据内容仍公布正式地址（由
  REDFOX_MCP_OAUTH_BASE_URL 决定），切换正式路由时不需要改环境变量。

环境变量：
  REDFOX_MCP_OAUTH_BASE_URL       公网基地址（issuer / 元数据端点），默认 https://mcp.redfox.hk
  REDFOX_MCP_OAUTH_ISSUER_URL     可选，issuer 与基地址不同时设置
  REDFOX_AS_RESOURCES             逗号分隔的业务 MCP 资源地址，逐条生成 PRM
  REDFOX_AS_PATH_PREFIX           可选，灰度前缀（如 /test）
  其余（状态存储、同意页）见 oauth_store.py / oauth.py
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import os
from urllib.parse import parse_qsl, unquote, urlencode

from mcp.server.auth.routes import create_protected_resource_routes
from pydantic import AnyHttpUrl
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import RedirectResponse
from starlette.routing import Mount, Route
from starlette.types import ASGIApp, Receive, Scope, Send

from redfox_oauth_mcp.oauth import (
    DOUBAO_CALLBACK_PREFIX,
    build_oauth_provider,
    handle_oauth_resume,
)

_log = logging.getLogger("uvicorn.error")

# 公开客户端换令牌不带 client_secret。SDK 的元数据只公布带密钥的两种方式，
# 豆包审核要求 token_endpoint_auth_methods_supported 包含 none。
_PUBLIC_CLIENT_AUTH_METHOD = "none"

_DEFAULT_BASE_URL = "https://mcp.redfox.hk"


def _advertise_public_client(metadata):
    """在授权服务器元数据末尾补上 none，不改变已有方式的顺序。"""
    methods = list(getattr(metadata, "token_endpoint_auth_methods_supported", None) or [])
    if _PUBLIC_CLIENT_AUTH_METHOD not in methods:
        methods.append(_PUBLIC_CLIENT_AUTH_METHOD)
        metadata.token_endpoint_auth_methods_supported = methods
    return metadata


def install_public_client_metadata() -> None:
    """让 /.well-known/oauth-authorization-server 公布公开客户端。

    SDK 在 build_metadata 里写死了 client_secret_post 和 client_secret_basic，
    这里补上 none。三种方式都已实现：显式声明按声明值注册（见
    _RegisterBodyMiddleware），未声明的按渠道归一。
    """
    import mcp.server.auth.routes as routes

    current = routes.build_metadata
    if getattr(current, "_redfox_public_client", False):
        return
    original = current

    def build_metadata(*args, **kwargs):
        return _advertise_public_client(original(*args, **kwargs))

    build_metadata._redfox_public_client = True  # type: ignore[attr-defined]
    routes.build_metadata = build_metadata


class _PublicClientMetadataMiddleware:
    """改写授权服务器元数据响应，保证对外公布 none。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        start: dict | None = None
        body = bytearray()

        async def buffer_send(message: dict) -> None:
            nonlocal start
            if message["type"] == "http.response.start":
                start = message
                return
            if message["type"] != "http.response.body":
                await send(message)
                return
            body.extend(message.get("body") or b"")
            if message.get("more_body"):
                return
            payload = _inject_public_client(bytes(body))
            headers = [
                (key, value)
                for key, value in (start or {}).get("headers") or []
                if key.lower() != b"content-length"
            ]
            headers.append((b"content-length", str(len(payload)).encode()))
            await send({**(start or {"type": "http.response.start", "status": 200}), "headers": headers})
            await send({"type": "http.response.body", "body": payload})

        await self.app(scope, receive, buffer_send)


def _inject_public_client(body: bytes) -> bytes:
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return body
    if not isinstance(payload, dict):
        return body
    methods = list(payload.get("token_endpoint_auth_methods_supported") or [])
    if _PUBLIC_CLIENT_AUTH_METHOD not in methods:
        methods.append(_PUBLIC_CLIENT_AUTH_METHOD)
        payload["token_endpoint_auth_methods_supported"] = methods
        return json.dumps(payload, separators=(",", ":")).encode()
    return body


class _RegisterBodyMiddleware:
    """DCR 请求体未声明 token_endpoint_auth_method 时按回调地址补默认值。

    SDK 对未声明的方式默认 client_secret_post 并颁发 secret，两个渠道的
    实际行为不同：豆包连接器（回调挂在 api.doubao-dev.com 前缀）配置的是
    client_secret_basic，但 DCR 请求省略该字段，预检比对配置与注册回显值
    会不匹配，默认补 basic；其余（豆包自定义链接的本机回环、千问办公）是
    公开客户端，换令牌不带 secret，默认补 none。显式声明的一律原样放行。
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http" or scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return
        chunks = bytearray()
        while True:
            message = await receive()
            if message["type"] != "http.request":
                break
            chunks.extend(message.get("body") or b"")
            if not message.get("more_body"):
                break
        body = _normalize_register_body(bytes(chunks))
        if len(body) != len(chunks):
            headers = [
                (key, value)
                for key, value in scope.get("headers") or []
                if key.lower() != b"content-length"
            ]
            headers.append((b"content-length", str(len(body)).encode()))
            scope = {**scope, "headers": headers}
        sent = False

        async def replay() -> dict:
            nonlocal sent
            if sent:
                return {"type": "http.disconnect"}
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}

        await self.app(scope, replay, send)


def _default_auth_method(payload: dict) -> str:
    redirect_uris = payload.get("redirect_uris") or []
    if any(
        isinstance(uri, str) and uri.startswith(DOUBAO_CALLBACK_PREFIX)
        for uri in redirect_uris
    ):
        return "client_secret_basic"
    return _PUBLIC_CLIENT_AUTH_METHOD


def _normalize_register_body(body: bytes) -> bytes:
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return body
    if not isinstance(payload, dict):
        return body
    if payload.get("token_endpoint_auth_method") is not None:
        return body
    payload["token_endpoint_auth_method"] = _default_auth_method(payload)
    return json.dumps(payload, separators=(",", ":")).encode()


class _TokenCompatMiddleware:
    """POST /token 表单缺 client_id 时，从 Authorization: Basic 头补进表单。

    豆包连接器按 client_secret_basic 惯例把 client_id 只放在 Authorization 头
    （RFC 6749 §2.3.1 客户端凭据位置），SDK 的 ClientAuthenticator 只读表单
    client_id，缺失即 401 "Missing client_id"。表单已有 client_id 的请求原样
    透传；JSON 请求体（个别客户端会这么发，SDK 只解析表单编码）转为表单。
    附带一条请求形态日志（不含任何密钥）便于线上对账。
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http" or scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return
        chunks = bytearray()
        while True:
            message = await receive()
            if message["type"] != "http.request":
                break
            chunks.extend(message.get("body") or b"")
            if not message.get("more_body"):
                break
        body = _inject_token_client_id(bytes(chunks), scope)
        if len(body) != len(chunks):
            headers = [
                (key, value)
                for key, value in scope.get("headers") or []
                if key.lower() != b"content-length"
            ]
            headers.append((b"content-length", str(len(body)).encode()))
            scope = {**scope, "headers": headers}
        sent = False

        async def replay() -> dict:
            nonlocal sent
            if sent:
                return {"type": "http.disconnect"}
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}

        await self.app(scope, replay, send)


def _inject_token_client_id(body: bytes, scope: Scope) -> bytes:
    headers = {
        key.decode("latin1").lower(): value.decode("latin1")
        for key, value in scope.get("headers") or []
    }
    content_type = headers.get("content-type", "")
    if "application/json" in content_type:
        try:
            payload = json.loads(body)
        except json.JSONDecodeError:
            _log_token_shape(headers, None, None)
            return body
        if not isinstance(payload, dict) or "grant_type" not in payload:
            _log_token_shape(headers, None, None)
            return body
        form = {str(k): str(v) for k, v in payload.items() if v is not None}
        modified = True
    elif "application/x-www-form-urlencoded" in content_type:
        form = dict(parse_qsl(body.decode("utf-8", "replace"), keep_blank_values=True))
        modified = False
    else:
        _log_token_shape(headers, None, None)
        return body

    if not form.get("client_id"):
        client_id = _client_id_from_basic(headers.get("authorization", ""))
        if client_id:
            form["client_id"] = client_id
            modified = True
    _log_token_shape(headers, form, form.get("client_id"))
    return urlencode(form).encode() if modified else body


def _client_id_from_basic(authorization: str) -> str:
    if not authorization.startswith("Basic "):
        return ""
    try:
        decoded = base64.b64decode(authorization[6:]).decode("utf-8")
    except (ValueError, UnicodeDecodeError, binascii.Error):
        return ""
    if ":" not in decoded:
        return ""
    client_id, _ = decoded.split(":", 1)
    return unquote(client_id)


def _log_token_shape(headers: dict, form: dict | None, client_id: str | None) -> None:
    authorization = headers.get("authorization", "")
    scheme = authorization.split(" ", 1)[0] if authorization else "-"
    keys = sorted(form.keys()) if form is not None else []
    shape = f"{client_id[:8]}.." if client_id else "-"
    _log.info(
        "token request: form_keys=%s auth_scheme=%s client_id=%s",
        keys,
        scheme,
        shape,
    )


def _wrap_token_route(app) -> None:
    for route in getattr(app, "routes", []):
        if getattr(route, "path", None) == "/token":
            route.app = _TokenCompatMiddleware(route.app)
            return


def _wrap_authorization_metadata(app) -> None:
    for route in getattr(app, "routes", []):
        if getattr(route, "path", None) == "/.well-known/oauth-authorization-server":
            route.app = _PublicClientMetadataMiddleware(route.app)
            return


def _wrap_register_route(app) -> None:
    for route in getattr(app, "routes", []):
        if getattr(route, "path", None) == "/register":
            route.app = _RegisterBodyMiddleware(route.app)
            return


def _resource_urls() -> list[str]:
    """REDFOX_AS_RESOURCES 逗号/换行分隔的业务 MCP 资源地址列表。"""
    raw = os.getenv("REDFOX_AS_RESOURCES", "")
    return [item.strip() for item in raw.replace(",", "\n").split("\n") if item.strip()]


def _protected_resource_routes(provider) -> list[Route]:
    """每个业务 MCP 资源一条 PRM 路由，authorization_servers 指向本服务。

    scopes_supported 传 provider 的 None（省略该字段，见 oauth.py 注释）。
    """
    routes: list[Route] = []
    for url in _resource_urls():
        routes.extend(
            create_protected_resource_routes(
                resource_url=AnyHttpUrl(url),
                authorization_servers=[provider.issuer_url],
                scopes_supported=provider.scopes_supported,
            )
        )
    return routes


def build_app(store=None) -> Starlette:
    """构造授权服务器应用。store 供测试注入假存储。"""
    install_public_client_metadata()
    base_url = (os.getenv("REDFOX_MCP_OAUTH_BASE_URL", "").strip() or _DEFAULT_BASE_URL)
    issuer_url = os.getenv("REDFOX_MCP_OAUTH_ISSUER_URL", "").strip() or None
    provider = build_oauth_provider(base_url, issuer_url=issuer_url, store=store)

    # provider.get_routes() 自带的 PRM 只覆盖单一 resource，丢弃后按
    # REDFOX_AS_RESOURCES 逐资源重建（多业务共用一个授权服务器的核心）。
    routes = [
        route
        for route in provider.get_routes()
        if not getattr(route, "path", "").startswith("/.well-known/oauth-protected-resource")
    ]
    routes.extend(_protected_resource_routes(provider))

    async def _resume(request: Request):
        return await handle_oauth_resume(request, provider)

    routes.append(Route("/oauth/resume", endpoint=_resume, methods=["GET"]))

    app = Starlette(routes=routes)
    _wrap_authorization_metadata(app)
    _wrap_register_route(app)
    _wrap_token_route(app)

    prefix = os.getenv("REDFOX_AS_PATH_PREFIX", "").strip()
    if prefix:
        # 灰度前缀：FC 域名路由把 /test/* 指到本函数即可整套联调，
        # 与正式路由零接触；元数据内容仍公布正式地址。
        return Starlette(routes=[Mount(prefix, app=app)])
    return app
