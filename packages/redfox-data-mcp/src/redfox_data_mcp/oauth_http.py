"""在本服务上挂载 OAuth，而不是依赖 main 分支 core 的 serve()。

REDFOX_MCP_AUTH_MODE=oauth 或 multi 时启用。OAuth 端点不要求 API Key。
/mcp 同时接受 OAuth access token 和原来的 REDFOX_API_KEY 请求头。
"""

from __future__ import annotations

import argparse
import base64
import binascii
import hmac
import json
import logging
import os
from urllib.parse import parse_qsl, unquote, urlencode

from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send

from redfox_business_core.runtime import set_transport

from redfox_data_mcp.oauth import (
    DOUBAO_CALLBACK_PREFIX,
    build_auth,
    handle_oauth_resume,
)

# 复用 uvicorn 已配置的 handler，保证这条调试日志能出现在 CAP 的函数日志里
_log = logging.getLogger("uvicorn.error")

# 公开客户端换令牌不带 client_secret。SDK 的元数据只公布带密钥的两种方式，
# 豆包审核要求 token_endpoint_auth_methods_supported 包含 none。
_PUBLIC_CLIENT_AUTH_METHOD = "none"


class AcceptApiKeyMiddleware:
    """请求头里的 API Key 与 REDFOX_API_KEY 一致时，不再强制 OAuth Bearer。

    Key 不匹配（或服务端未配置 REDFOX_API_KEY）一律 401，不能让任意 x-api-key 头绕过鉴权。
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self._expected_key = os.getenv("REDFOX_API_KEY", "").strip()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") == "http" and _api_key_value(scope) and hasattr(self.app, "app"):
            if not self._expected_key or not hmac.compare_digest(
                _api_key_value(scope), self._expected_key
            ):
                await _send_unauthorized(send)
                return
            await self.app.app(scope, receive, send)
            return
        await self.app(scope, receive, send)


def _api_key_value(scope: Scope) -> str:
    headers = {
        key.decode("latin1").lower(): value.decode("latin1")
        for key, value in scope.get("headers") or []
    }
    return headers.get("redfox_api_key") or headers.get("x-api-key") or ""


async def _send_unauthorized(send: Send) -> None:
    await send(
        {
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"content-length", b"0"),
                (b"www-authenticate", b'Bearer error="invalid_token"'),
            ],
        }
    )
    await send({"type": "http.response.body", "body": b""})


def _wrap_mcp_route(app) -> None:
    for route in getattr(app, "routes", []):
        if getattr(route, "path", None) == "/mcp":
            route.app = AcceptApiKeyMiddleware(route.app)
            return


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
    _RegisterBodyMiddleware），未声明的归一为 none。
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

    SDK 对未声明的方式默认 client_secret_post 并颁发 secret，豆包两条接入流
    的实际行为不同：连接器（回调挂在 api.doubao-dev.com 前缀）配置的是
    client_secret_basic，但 DCR 请求省略该字段，预检比对配置与注册回显值
    会不匹配，默认补 basic；自定义链接（本机回环回调）是公开客户端，换令牌
    不带 secret，默认补 none。显式声明的一律原样放行。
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
    client_id，缺失即 401 "Missing client_id"（2026-11-16 换令牌 401 第三次
    根因）。表单已有 client_id 的请求原样透传；JSON 请求体（个别客户端会这么
    发，SDK 只解析表单编码）转为表单。附带一条请求形态日志（不含任何密钥）
    便于线上对账。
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


def build_app(mcp):
    configure(mcp)
    app = mcp.http_app(path="/mcp", stateless_http=False, transport="streamable-http")
    _wrap_mcp_route(app)
    _wrap_authorization_metadata(app)
    _wrap_register_route(app)
    _wrap_token_route(app)
    return app


def configure(mcp) -> None:
    install_public_client_metadata()
    mode = os.getenv("REDFOX_MCP_AUTH_MODE", "apikey").strip().lower()
    base_url = os.getenv("REDFOX_MCP_OAUTH_BASE_URL") or "https://mcp.redfox.hk"
    provider = build_auth(
        mode,
        base_url,
        resource_base_url=os.getenv("REDFOX_MCP_OAUTH_RESOURCE_BASE_URL") or None,
        issuer_url=os.getenv("REDFOX_MCP_OAUTH_ISSUER_URL") or None,
    )
    if provider is None:
        raise RuntimeError("OAuth 未启用")
    mcp.auth = provider

    @mcp.custom_route("/oauth/resume", methods=["GET"])
    async def _oauth_resume(request: Request):
        return await handle_oauth_resume(request, provider)


def serve(mcp) -> None:
    parser = argparse.ArgumentParser(prog="redfox-data-mcp", description="RedFox 数据 MCP")
    parser.add_argument("--transport", choices=["stdio", "http"], default=os.getenv("REDFOX_MCP_TRANSPORT", "stdio"))
    parser.add_argument("--host", default=os.getenv("REDFOX_MCP_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("REDFOX_MCP_PORT", "8000")))
    parser.add_argument("--path", default=os.getenv("REDFOX_MCP_PATH", "/mcp"))
    args = parser.parse_args()
    if args.transport != "http":
        from redfox_business_core import serve as core_serve

        core_serve(mcp, prog="redfox-data-mcp", description="RedFox 数据 MCP：find / describe / call / result")
        return
    set_transport("http")
    app = build_app(mcp)
    import uvicorn

    uvicorn.run(app, host=args.host, port=args.port)
