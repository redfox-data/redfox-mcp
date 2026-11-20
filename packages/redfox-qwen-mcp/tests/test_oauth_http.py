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

DEEP_LINK = "qwenwork-cn://mcp-oauth"
NANGO_CALLBACK = "https://nango.qwenwork.cn/oauth/callback"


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
        from redfox_qwen_mcp.oauth_http import build_app
        from redfox_qwen_mcp.server import mcp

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


class QwenClientTests(unittest.TestCase):
    """千问办公接入规范的差异点：固定公共客户端、精确回调白名单、PKCE 全流程。"""

    def setUp(self):
        from redfox_qwen_mcp.oauth_http import build_app
        from redfox_qwen_mcp.server import mcp

        self.store = _FakeStore()
        self.app = build_app(mcp)
        mcp.auth._store = self.store
        self.mcp = mcp

    def test_fixed_public_client_fallback(self):
        from redfox_qwen_mcp.oauth import _fixed_qwen_client

        client = _fixed_qwen_client()
        self.assertEqual(client.client_id, "qwenwork")
        self.assertEqual(client.client_name, "QwenWork")
        self.assertEqual(client.token_endpoint_auth_method, "none")
        self.assertIsNone(client.client_secret)
        # 自定义协议深链与 Nango 代理回调都必须在白名单里
        self.assertIn(DEEP_LINK, [str(uri) for uri in client.redirect_uris])
        self.assertIn(NANGO_CALLBACK, [str(uri) for uri in client.redirect_uris])

    def test_callback_whitelist_exact_match_and_env_extension(self):
        from redfox_qwen_mcp.oauth import callback_uris

        defaults = callback_uris()
        self.assertIn(DEEP_LINK, defaults)
        self.assertIn(NANGO_CALLBACK, defaults)
        with patch.dict(os.environ, {"REDFOX_QWEN_CALLBACK_URIS": "https://nango-review.example.com/oauth/callback, qwenwork-cn-test://mcp-oauth"}):
            extended = callback_uris()
        self.assertIn("https://nango-review.example.com/oauth/callback", extended)
        self.assertIn("qwenwork-cn-test://mcp-oauth", extended)

    def test_authorize_full_flow_with_fixed_client_and_custom_scheme(self):
        verifier = "test-verifier-0123456789abcdefghijklmnopqrstuvwxyz"
        with TestClient(self.app) as client:
            response = client.get(
                "/authorize",
                params={
                    "response_type": "code",
                    "client_id": "qwenwork",
                    "redirect_uri": DEEP_LINK,
                    "code_challenge": _code_challenge(verifier),
                    "code_challenge_method": "S256",
                    "state": "st-123",
                },
                follow_redirects=False,
            )
            self.assertEqual(response.status_code, 302, response.text)
            location = response.headers["location"]
            self.assertTrue(location.startswith(DEEP_LINK), location)
            query = parse_qs(urlsplit(location).query)
            self.assertEqual(query["state"], ["st-123"])
            code = query["code"][0]

            token = client.post(
                "/token",
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "code_verifier": verifier,
                    "client_id": "qwenwork",
                    "redirect_uri": DEEP_LINK,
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
                    "client_id": "qwenwork",
                },
            )
            self.assertEqual(refreshed.status_code, 200, refreshed.text)
            self.assertNotEqual(refreshed.json()["access_token"], body["access_token"])

    def test_authorize_accepts_nango_proxy_callback(self):
        with TestClient(self.app) as client:
            response = client.get(
                "/authorize",
                params={
                    "response_type": "code",
                    "client_id": "qwenwork",
                    "redirect_uri": NANGO_CALLBACK,
                    "code_challenge": _code_challenge("another-verifier-0123456789abcdefghij"),
                    "code_challenge_method": "S256",
                },
                follow_redirects=False,
            )
            self.assertEqual(response.status_code, 302, response.text)
            self.assertTrue(response.headers["location"].startswith(NANGO_CALLBACK))

    def test_authorize_rejects_unlisted_redirect_uri(self):
        with TestClient(self.app) as client:
            response = client.get(
                "/authorize",
                params={
                    "response_type": "code",
                    "client_id": "qwenwork",
                    # 白名单只做精确匹配：多一个斜杠、换域名都不放行
                    "redirect_uri": NANGO_CALLBACK + "/extra",
                    "code_challenge": _code_challenge("verifier-0123456789abcdefghijklmnop"),
                    "code_challenge_method": "S256",
                },
                follow_redirects=False,
            )
            self.assertEqual(response.status_code, 400, response.text)
            body = response.json()
            self.assertEqual(body["error"], "invalid_request")

    def test_dcr_register_defaults_to_public_client(self):
        from redfox_qwen_mcp.oauth_http import _normalize_register_body

        body = _normalize_register_body(
            b'{"client_name":"QwenWork","redirect_uris":["' + DEEP_LINK.encode() + b'"]}'
        )
        self.assertIn(b'"token_endpoint_auth_method":"none"', body)
        declared = b'{"client_name":"QwenWork","token_endpoint_auth_method":"client_secret_basic"}'
        self.assertEqual(_normalize_register_body(declared), declared)


class PrefixPathTests(unittest.TestCase):
    """REDFOX_MCP_PATH=/qwen/mcp：应用直接按带前缀路径挂载，FC 路由无需重写。"""

    def test_mcp_mounted_at_prefixed_path(self):
        from redfox_qwen_mcp.oauth_http import build_app
        from redfox_qwen_mcp.server import mcp

        with patch.dict(os.environ, {"REDFOX_MCP_PATH": "/qwen/mcp"}):
            app = build_app(mcp)
        with TestClient(app) as client:
            missing = client.post("/qwen/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
            self.assertEqual(missing.status_code, 401, missing.text)
            keyed = client.post(
                "/qwen/mcp",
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
