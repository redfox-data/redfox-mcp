import base64
import hashlib
import os
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from starlette.testclient import TestClient

os.environ.setdefault("REDFOX_MCP_AUTH_MODE", "oauth")
os.environ.setdefault("REDFOX_MCP_OAUTH_BASE_URL", "https://mcp.redfox.hk")
os.environ.setdefault("REDFOX_OAUTH_STATE_SECRET", "test-secret")
os.environ.setdefault("REDFOX_API_KEY", "test-key")

# WorkBuddy 按 connector source 自动生成的回调形态：域名通配白名单放行
WORKBUDDY_CALLBACK = "https://connector.workbuddy.cn/oauth/callback"
CODEBUDDY_CALLBACK = "https://abc.dev.codebuddy.cn/oauth/callback"


class _FakeStore:
    """内存态状态存储，测试不触网。接口与 HttpOAuthStateStore 对齐。"""

    def __init__(self):
        self.data = {}

    async def put(self, kind, key, payload, expires_in=None):
        self.data[(kind, key)] = payload

    async def get(self, kind, key):
        return self.data.get((kind, key))

    async def take(self, kind, key):
        return self.data.pop((kind, key), None)

    async def delete(self, kind, key):
        self.data.pop((kind, key), None)


def _code_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


class OAuthRouteTests(unittest.TestCase):
    def test_discovery_and_api_key_still_reach_mcp(self):
        from redfox_workbuddy_mcp.oauth_http import build_app
        from redfox_workbuddy_mcp.server import mcp

        app = build_app(mcp)
        with TestClient(app) as client:
            metadata = client.get("/.well-known/oauth-authorization-server")
            self.assertEqual(metadata.status_code, 200, metadata.text)
            body = metadata.json()
            self.assertTrue(str(body["issuer"]).startswith("https://mcp.redfox.hk"))
            self.assertIn("/authorize", body["authorization_endpoint"])
            self.assertIn("/token", body["token_endpoint"])
            self.assertIn("/register", body["registration_endpoint"])
            methods = body["token_endpoint_auth_methods_supported"]
            self.assertEqual(methods[:2], ["client_secret_post", "client_secret_basic"])
            self.assertEqual(methods[-1], "none")
            protected = client.get("/.well-known/oauth-protected-resource/mcp")
            self.assertEqual(protected.status_code, 200, protected.text)
            self.assertIn("https://mcp.redfox.hk/mcp", protected.text)
            missing = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
            self.assertEqual(missing.status_code, 401)
            keyed = client.post(
                "/mcp",
                headers={
                    "REDFOX_API_KEY": "test-key",
                    "Accept": "application/json, text/event-stream",
                    "Content-Type": "application/json",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "t", "version": "0"},
                    },
                },
            )
            self.assertNotEqual(keyed.status_code, 401, keyed.text)
            # 任意 x-api-key 头不能绕过鉴权
            faked = client.post(
                "/mcp",
                headers={
                    "X-API-Key": "not-the-key",
                    "Accept": "application/json, text/event-stream",
                    "Content-Type": "application/json",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "t", "version": "0"},
                    },
                },
            )
            self.assertEqual(faked.status_code, 401)

    def test_workbuddy_path_conventions_are_served(self):
        """文档按 /oauth/* 与主机根 protected-resource 引用端点，别名都要能访问。"""
        from redfox_workbuddy_mcp.oauth_http import build_app
        from redfox_workbuddy_mcp.server import mcp

        app = build_app(mcp)
        mcp.auth._store = _FakeStore()
        with TestClient(app) as client:
            for path in (
                "/oauth/register",
                "/.well-known/oauth-protected-resource",
            ):
                response = client.get(path)
                self.assertNotEqual(response.status_code, 404, path)
            # /oauth/authorize 未带参数应与 /authorize 同样报错而不是 404
            authorize = client.get("/oauth/authorize", follow_redirects=False)
            self.assertNotEqual(authorize.status_code, 404, authorize.text)
            token = client.post(
                "/oauth/token",
                data={"grant_type": "authorization_code", "code": "missing", "code_verifier": "x", "client_id": "workbuddy", "redirect_uri": WORKBUDDY_CALLBACK},
            )
            self.assertNotEqual(token.status_code, 404, token.text)
            # 别名与主端点返回同一份元数据
            root_pr = client.get("/.well-known/oauth-protected-resource")
            path_pr = client.get("/.well-known/oauth-protected-resource/mcp")
            self.assertEqual(root_pr.json(), path_pr.json())


class WorkBuddyClientTests(unittest.TestCase):
    """WorkBuddy 接入规范的差异点：DCR 为主、回调域名通配、双客户端形态。"""

    def setUp(self):
        from redfox_workbuddy_mcp.oauth_http import build_app
        from redfox_workbuddy_mcp.server import mcp

        self.store = _FakeStore()
        self.app = build_app(mcp)
        mcp.auth._store = self.store
        self.mcp = mcp

    def test_fixed_client_fallback(self):
        from redfox_workbuddy_mcp.oauth import _fixed_workbuddy_client

        client = _fixed_workbuddy_client()
        self.assertEqual(client.client_id, "workbuddy")
        self.assertEqual(client.client_name, "WorkBuddy Connector")
        self.assertEqual(client.token_endpoint_auth_method, "none")
        self.assertIsNone(client.client_secret)

    def test_fixed_client_id_env_override(self):
        from redfox_workbuddy_mcp.oauth import _fixed_workbuddy_client, fixed_client_id

        with patch.dict(os.environ, {"REDFOX_OAUTH_FIXED_CLIENT_ID": "wb-test"}):
            self.assertEqual(fixed_client_id(), "wb-test")
            self.assertEqual(_fixed_workbuddy_client().client_id, "wb-test")

    def test_callback_domain_whitelist(self):
        from redfox_workbuddy_mcp.oauth import callback_domain_allowed

        self.assertTrue(callback_domain_allowed(WORKBUDDY_CALLBACK))
        self.assertTrue(callback_domain_allowed("https://api.workbuddy.cn/callback"))
        self.assertTrue(callback_domain_allowed("https://deep.sub.codebuddy.cn/cb?x=1"))
        self.assertTrue(callback_domain_allowed("https://copilot.tencent.com/oauth/callback"))
        self.assertTrue(callback_domain_allowed("https://connector.workbuddy.ai/oauth/callback"))
        self.assertTrue(callback_domain_allowed("https://staging-codebuddy.tencent.com/oauth/callback"))
        # 域名后缀伪装与明文 http 不放行
        self.assertFalse(callback_domain_allowed("https://evilworkbuddy.cn/callback"))
        self.assertFalse(callback_domain_allowed("https://workbuddy.cn.evil.com/callback"))
        self.assertFalse(callback_domain_allowed("https://workbuddy-ai.com/callback"))
        self.assertFalse(callback_domain_allowed("http://connector.workbuddy.cn/callback"))

    def test_callback_env_extras_exact_match(self):
        from redfox_workbuddy_mcp.oauth import callback_domain_allowed

        with patch.dict(os.environ, {"REDFOX_WORKBUDDY_CALLBACK_URIS": "https://nango.example.com/oauth/callback"}):
            self.assertTrue(callback_domain_allowed("https://nango.example.com/oauth/callback"))
        self.assertFalse(callback_domain_allowed("https://nango.example.com/oauth/callback"))

    def test_authorize_full_flow_with_generated_callback(self):
        verifier = "test-verifier-0123456789abcdefghijklmnopqrstuvwxyz"
        with TestClient(self.app) as client:
            response = client.get(
                "/authorize",
                params={
                    "response_type": "code",
                    "client_id": "workbuddy",
                    "redirect_uri": CODEBUDDY_CALLBACK,
                    "code_challenge": _code_challenge(verifier),
                    "code_challenge_method": "S256",
                    "state": "st-123",
                },
                follow_redirects=False,
            )
            self.assertEqual(response.status_code, 302, response.text)
            location = response.headers["location"]
            self.assertTrue(location.startswith(CODEBUDDY_CALLBACK), location)
            query = parse_qs(urlsplit(location).query)
            self.assertEqual(query["state"], ["st-123"])
            code = query["code"][0]

            token = client.post(
                "/token",
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "code_verifier": verifier,
                    "client_id": "workbuddy",
                    "redirect_uri": CODEBUDDY_CALLBACK,
                },
            )
            self.assertEqual(token.status_code, 200, token.text)
            body = token.json()
            self.assertEqual(body["token_type"], "Bearer")
            self.assertIn("access_token", body)
            self.assertIn("refresh_token", body)
            self.assertIn("expires_in", body)

            refreshed = client.post(
                "/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": body["refresh_token"],
                    "client_id": "workbuddy",
                },
            )
            self.assertEqual(refreshed.status_code, 200, refreshed.text)
            self.assertNotEqual(refreshed.json()["access_token"], body["access_token"])

    def test_dcr_register_then_authorize_with_secret_client(self):
        """server-side 机密客户端：DCR 声明 basic，注册回显声明值并存 secret。"""
        from redfox_workbuddy_mcp.oauth import _WorkBuddyCompatClient

        with TestClient(self.app) as client:
            registered = client.post(
                "/register",
                json={
                    "client_name": "WorkBuddy Connector",
                    "redirect_uris": [WORKBUDDY_CALLBACK],
                    "token_endpoint_auth_method": "client_secret_basic",
                    "grant_types": ["authorization_code", "refresh_token"],
                },
            )
            self.assertEqual(registered.status_code, 201, registered.text)
            body = registered.json()
            self.assertEqual(body["token_endpoint_auth_method"], "client_secret_basic")
            self.assertIn("client_secret", body)
            # 读取归一不能把机密客户端改成公开客户端
            stored = _WorkBuddyCompatClient.model_validate(self.store.data[("client", body["client_id"])])
            self.assertEqual(stored.token_endpoint_auth_method, "client_secret_basic")
            self.assertTrue(stored.client_secret)

            response = client.get(
                "/authorize",
                params={
                    "response_type": "code",
                    "client_id": body["client_id"],
                    "redirect_uri": WORKBUDDY_CALLBACK,
                    "code_challenge": _code_challenge("confidential-verifier-0123456789abcdef"),
                    "code_challenge_method": "S256",
                },
                follow_redirects=False,
            )
            self.assertEqual(response.status_code, 302, response.text)
            self.assertTrue(response.headers["location"].startswith(WORKBUDDY_CALLBACK))

    def test_dcr_register_defaults_to_public_client(self):
        from redfox_workbuddy_mcp.oauth_http import _normalize_register_body

        body = _normalize_register_body(
            b'{"client_name":"WorkBuddy Connector","redirect_uris":["' + WORKBUDDY_CALLBACK.encode() + b'"]}'
        )
        self.assertIn(b'"token_endpoint_auth_method":"none"', body)
        declared = b'{"client_name":"WorkBuddy Connector","token_endpoint_auth_method":"client_secret_basic"}'
        self.assertEqual(_normalize_register_body(declared), declared)

    def test_authorize_rejects_unlisted_redirect_uri(self):
        with TestClient(self.app) as client:
            response = client.get(
                "/authorize",
                params={
                    "response_type": "code",
                    "client_id": "workbuddy",
                    # 白名单外域名不放行
                    "redirect_uri": "https://evil.example.com/oauth/callback",
                    "code_challenge": _code_challenge("verifier-0123456789abcdefghijklmnop"),
                    "code_challenge_method": "S256",
                },
                follow_redirects=False,
            )
            self.assertEqual(response.status_code, 400, response.text)
            body = response.json()
            self.assertEqual(body["error"], "invalid_request")


class PrefixPathTests(unittest.TestCase):
    """REDFOX_MCP_PATH=/workbuddy/mcp：应用直接按带前缀路径挂载，FC 路由无需重写。"""

    def test_mcp_mounted_at_prefixed_path(self):
        from redfox_workbuddy_mcp.oauth_http import build_app
        from redfox_workbuddy_mcp.server import mcp

        with patch.dict(os.environ, {"REDFOX_MCP_PATH": "/workbuddy/mcp"}):
            app = build_app(mcp)
        with TestClient(app) as client:
            missing = client.post("/workbuddy/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
            self.assertEqual(missing.status_code, 401, missing.text)
            keyed = client.post(
                "/workbuddy/mcp",
                headers={
                    "REDFOX_API_KEY": "test-key",
                    "Accept": "application/json, text/event-stream",
                    "Content-Type": "application/json",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "t", "version": "0"},
                    },
                },
            )
            self.assertNotEqual(keyed.status_code, 401, keyed.text)


if __name__ == "__main__":
    unittest.main()
