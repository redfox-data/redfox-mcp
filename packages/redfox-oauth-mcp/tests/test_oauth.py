import base64
import hashlib
import json
import os
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from starlette.testclient import TestClient

os.environ.setdefault("REDFOX_MCP_OAUTH_BASE_URL", "https://mcp.redfox.hk")
os.environ.setdefault("REDFOX_AS_RESOURCES", "https://mcp.redfox.hk/data/mcp,https://mcp.redfox.hk/qwen/mcp")
os.environ.setdefault("REDFOX_OAUTH_STATE_SECRET", "test-secret")

DEEP_LINK = "qwenwork-cn://mcp-oauth"
NANGO_CALLBACK = "https://nango.qwenwork.cn/oauth/callback"
DOUBAO_CALLBACK = "https://api.doubao-dev.com/api/oauth/v1/callback/personal/cb_ah_test123"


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


def _client(store=None):
    from redfox_oauth_mcp.app import build_app

    app = build_app(store=store)
    return TestClient(app)


class DiscoveryTests(unittest.TestCase):
    def test_metadata_and_multi_resource_prm(self):
        with _client() as client:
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

            for path, resource in (
                ("/.well-known/oauth-protected-resource/data/mcp", "https://mcp.redfox.hk/data/mcp"),
                ("/.well-known/oauth-protected-resource/qwen/mcp", "https://mcp.redfox.hk/qwen/mcp"),
            ):
                protected = client.get(path)
                self.assertEqual(protected.status_code, 200, protected.text)
                prm = protected.json()
                self.assertEqual(str(prm["resource"]), resource)
                # 与生产一致：issuer 序列化带尾斜杠，authorization_servers 指向它
                self.assertIn("https://mcp.redfox.hk/", [str(u) for u in prm["authorization_servers"]])
                # 无真实业务 scope，PRM 省略 scopes_supported
                self.assertNotIn("scopes_supported", prm)

            # 未配置的第三条资源路径应 404，而不是错误地指到别的资源
            missing = client.get("/.well-known/oauth-protected-resource/other/mcp")
            self.assertEqual(missing.status_code, 404)


class QwenClientTests(unittest.TestCase):
    """千问办公接入规范的差异点：固定公共客户端、精确回调白名单、PKCE 全流程。"""

    def setUp(self):
        self.store = _FakeStore()

    def test_fixed_public_client_fallback(self):
        from redfox_oauth_mcp.oauth import _fixed_qwen_client

        client_obj = _fixed_qwen_client()
        self.assertEqual(client_obj.client_id, "qwenwork")
        self.assertEqual(client_obj.client_name, "QwenWork")
        self.assertEqual(client_obj.token_endpoint_auth_method, "none")
        self.assertIsNone(client_obj.client_secret)
        self.assertIn(DEEP_LINK, [str(uri) for uri in client_obj.redirect_uris])
        self.assertIn(NANGO_CALLBACK, [str(uri) for uri in client_obj.redirect_uris])

    def test_callback_whitelist_exact_match_and_env_extension(self):
        from redfox_oauth_mcp.oauth import callback_uris

        defaults = callback_uris()
        self.assertIn(DEEP_LINK, defaults)
        self.assertIn(NANGO_CALLBACK, defaults)
        with patch.dict(os.environ, {"REDFOX_QWEN_CALLBACK_URIS": "https://nango-review.example.com/oauth/callback, qwenwork-cn-test://mcp-oauth"}):
            extended = callback_uris()
        self.assertIn("https://nango-review.example.com/oauth/callback", extended)
        self.assertIn("qwenwork-cn-test://mcp-oauth", extended)

    def test_authorize_full_flow_with_fixed_client_and_custom_scheme(self):
        verifier = "test-verifier-0123456789abcdefghijklmnopqrstuvwxyz"
        with _client(self.store) as client:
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
            self.assertTrue(code.startswith("rf_auth_code_"), code)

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
            self.assertTrue(body["access_token"].startswith("rf_access_token_"))
            self.assertTrue(body["refresh_token"].startswith("rf_refresh_token_"))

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
        with _client(self.store) as client:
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
        with _client(self.store) as client:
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
        from redfox_oauth_mcp.app import _normalize_register_body

        body = _normalize_register_body(
            b'{"client_name":"QwenWork","redirect_uris":["' + DEEP_LINK.encode() + b'"]}'
        )
        self.assertIn(b'"token_endpoint_auth_method":"none"', body)
        declared = b'{"client_name":"QwenWork","token_endpoint_auth_method":"client_secret_basic"}'
        self.assertEqual(_normalize_register_body(declared), declared)


class WorkBuddyClientTests(unittest.TestCase):
    """WorkBuddy 接入差异点：域名通配回调放行、同意页 source=workbuddy。"""

    WORKBUDDY_CALLBACK = "https://connector-abc123.workbuddy.cn/oauth/callback"

    def setUp(self):
        self.store = _FakeStore()

    def test_callback_domain_allowlist(self):
        from redfox_oauth_mcp.oauth import workbuddy_callback_allowed

        self.assertTrue(workbuddy_callback_allowed(None) is False)
        cases = [
            "https://connector-abc123.workbuddy.cn/oauth/callback",
            "https://deep.sub.codebuddy.cn/cb",
            "https://copilot.tencent.com/callback",
            "https://workbuddy.cn/cb",
            "https://connector-abc123.workbuddy.ai/oauth/callback",
            "https://staging-codebuddy.tencent.com/cb",
        ]
        for uri in cases:
            self.assertTrue(workbuddy_callback_allowed(uri), uri)
        rejects = [
            "http://evil.workbuddy.cn/cb",  # 非 HTTPS
            "https://evilworkbuddy.cn/cb",  # 后缀伪装
            "https://workbuddy.cn.evil.com/cb",
            "https://workbuddy-ai.com/cb",
            "https://evil.com/cb",
            "qwenwork-cn://mcp-oauth",
        ]
        for uri in rejects:
            self.assertFalse(workbuddy_callback_allowed(uri), uri)

    def test_callback_domain_env_extension(self):
        from redfox_oauth_mcp.oauth import (
            workbuddy_callback_allowed,
            workbuddy_callback_domains,
        )

        with patch.dict(os.environ, {"REDFOX_WORKBUDDY_CALLBACK_DOMAINS": "mcp.example.com"}):
            domains = workbuddy_callback_domains()
            allowed = workbuddy_callback_allowed("https://sub.mcp.example.com/cb")
        self.assertIn("mcp.example.com", domains)
        self.assertTrue(allowed)
        self.assertFalse(workbuddy_callback_allowed("https://evil-mcp.example.com.evil.com/cb"))

    def test_dcr_and_authorize_with_domain_callback(self):
        verifier = "wb-verifier-0123456789abcdefghijklmnopqrstuvwxyz"
        with _client(self.store) as client:
            registered = client.post(
                "/register",
                json={
                    "client_name": "WorkBuddy Connector",
                    "redirect_uris": [self.WORKBUDDY_CALLBACK],
                },
            )
            self.assertEqual(registered.status_code, 201, registered.text)
            client_id = registered.json()["client_id"]
            authorized = client.get(
                "/authorize",
                params={
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": self.WORKBUDDY_CALLBACK,
                    "code_challenge": _code_challenge(verifier),
                    "code_challenge_method": "S256",
                    "state": "wb-1",
                },
                follow_redirects=False,
            )
            self.assertEqual(authorized.status_code, 302, authorized.text)
            location = authorized.headers["location"]
            self.assertTrue(location.startswith(self.WORKBUDDY_CALLBACK), location)
            self.assertIn("code=", location)

    def test_consent_source_workbuddy(self):
        verifier = "wb-consent-verifier-0123456789abcdefghij"
        with _client(self.store) as client:
            with patch.dict(
                os.environ,
                {"REDFOX_OAUTH_CONSENT_URL": "https://redfox.hk/oauth/consent"},
            ):
                registered = client.post(
                    "/register",
                    json={
                        "client_name": "WorkBuddy Connector",
                        "redirect_uris": [self.WORKBUDDY_CALLBACK],
                    },
                )
                client_id = registered.json()["client_id"]
                authorized = client.get(
                    "/authorize",
                    params={
                        "response_type": "code",
                        "client_id": client_id,
                        "redirect_uri": self.WORKBUDDY_CALLBACK,
                        "code_challenge": _code_challenge(verifier),
                        "code_challenge_method": "S256",
                    },
                    follow_redirects=False,
                )
                self.assertEqual(authorized.status_code, 302, authorized.text)
                query = parse_qs(urlsplit(authorized.headers["location"]).query)
                self.assertEqual(query["source"], ["workbuddy"])

    def test_consent_source_workbuddy_for_loopback_callback(self):
        """WorkBuddy 本地/桌面客户端走本机回环回调（线上实测场景）。

        回调 http://127.0.0.1:<随机端口>/oauth/callback 不在域名白名单，
        但按回环/client_name 识别归 workbuddy，不再误标 doubaobangong。
        """
        verifier = "wb-loopback-verifier-0123456789abcdefghi"
        loopback = "http://127.0.0.1:49299/oauth/callback"
        with _client(self.store) as client:
            with patch.dict(
                os.environ,
                {"REDFOX_OAUTH_CONSENT_URL": "https://redfox.hk/oauth/consent"},
            ):
                registered = client.post(
                    "/register",
                    json={"client_name": "MCP Client", "redirect_uris": [loopback]},
                )
                self.assertEqual(registered.status_code, 201, registered.text)
                client_id = registered.json()["client_id"]
                authorized = client.get(
                    "/authorize",
                    params={
                        "response_type": "code",
                        "client_id": client_id,
                        "redirect_uri": loopback,
                        "code_challenge": _code_challenge(verifier),
                        "code_challenge_method": "S256",
                    },
                    follow_redirects=False,
                )
                self.assertEqual(authorized.status_code, 302, authorized.text)
                query = parse_qs(urlsplit(authorized.headers["location"]).query)
                self.assertEqual(query["source"], ["workbuddy"])

    def test_authorize_rejects_domain_spoof(self):
        verifier = "wb-spoof-verifier-0123456789abcdefghijk"
        with _client(self.store) as client:
            registered = client.post(
                "/register",
                json={
                    "client_name": "Evil",
                    "redirect_uris": ["https://evil.com/cb"],
                },
            )
            client_id = registered.json()["client_id"]
            rejected = client.get(
                "/authorize",
                params={
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": "https://evilworkbuddy.cn/cb",
                    "code_challenge": _code_challenge(verifier),
                    "code_challenge_method": "S256",
                },
                follow_redirects=False,
            )
            self.assertIn(rejected.status_code, (302, 400))
            if rejected.status_code == 302:
                self.assertIn("error=", rejected.headers["location"])


class DoubaoClientTests(unittest.TestCase):
    """豆包办公生产行为回归：连接器 DCR 回显 basic、回调前缀放行、Basic 头换令牌。"""

    def setUp(self):
        self.store = _FakeStore()

    def test_connector_dcr_echoes_basic_and_token_exchange_via_basic_header(self):
        verifier = "doubao-verifier-0123456789abcdefghijklmnopqrstuvwxyz"
        with _client(self.store) as client:
            # DCR 省略 token_endpoint_auth_method，回调在豆包连接器前缀 → 补 basic
            registered = client.post(
                "/register",
                json={"client_name": "Doubao Connector", "redirect_uris": [DOUBAO_CALLBACK]},
            )
            self.assertEqual(registered.status_code, 201, registered.text)
            reg = registered.json()
            self.assertEqual(reg["token_endpoint_auth_method"], "client_secret_basic")
            self.assertIn("client_secret", reg)
            client_id = reg["client_id"]
            client_secret = reg["client_secret"]

            # authorize 用前缀下的另一个回调变体（豆包运行环境临时生成），
            # 精确匹配会拒，兼容规则放行
            variant = DOUBAO_CALLBACK + "xyz"
            authorized = client.get(
                "/authorize",
                params={
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": variant,
                    "code_challenge": _code_challenge(verifier),
                    "code_challenge_method": "S256",
                    "state": "db-state",
                },
                follow_redirects=False,
            )
            self.assertEqual(authorized.status_code, 302, authorized.text)
            location = authorized.headers["location"]
            self.assertTrue(location.startswith(variant), location)
            code = parse_qs(urlsplit(location).query)["code"][0]

            # 换令牌只带 Authorization: Basic 头，表单无 client_id
            # （读取归一公开客户端 + 中间件补 client_id，生产行为）
            basic = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
            token = client.post(
                "/token",
                headers={"Authorization": f"Basic {basic}"},
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "code_verifier": verifier,
                    "redirect_uri": variant,
                },
            )
            self.assertEqual(token.status_code, 200, token.text)
            self.assertEqual(token.json()["token_type"], "Bearer")

    def test_dcr_loopback_defaults_to_none(self):
        from redfox_oauth_mcp.app import _normalize_register_body

        body = _normalize_register_body(
            b'{"client_name":"Custom Link","redirect_uris":["http://127.0.0.1:53124/callback"]}'
        )
        self.assertIn(b'"token_endpoint_auth_method":"none"', body)

    def test_read_normalizes_stored_confidential_client(self):
        import asyncio

        from redfox_oauth_mcp.oauth import _CompatClient, build_oauth_provider

        provider = build_oauth_provider(
            "https://mcp.redfox.hk", store=self.store
        )
        asyncio.run(
            self.store.put(
                "client",
                "legacy-doubao",
                {
                    "client_id": "legacy-doubao",
                    "redirect_uris": [DOUBAO_CALLBACK],
                    "token_endpoint_auth_method": "client_secret_basic",
                    "client_secret": "should-be-dropped",
                    "grant_types": ["authorization_code", "refresh_token"],
                    "response_types": ["code"],
                },
            )
        )
        loaded = asyncio.run(provider.get_client("legacy-doubao"))
        self.assertIsInstance(loaded, _CompatClient)
        self.assertEqual(loaded.token_endpoint_auth_method, "none")
        self.assertIsNone(loaded.client_secret)


class ConsentFlowTests(unittest.TestCase):
    """同意页事务：source 按渠道分流，/oauth/resume 发码。"""

    CONSENT_URL = "https://redfox.hk/oauth/consent"

    def setUp(self):
        self.store = _FakeStore()

    def _authorize(self, client, params):
        with patch.dict(os.environ, {"REDFOX_OAUTH_CONSENT_URL": self.CONSENT_URL}):
            return client.get(
                "/authorize",
                params=dict(params, response_type="code", code_challenge_method="S256"),
                follow_redirects=False,
            )

    def test_consent_txn_and_resume_for_qwen(self):
        verifier = "consent-verifier-0123456789abcdefghijklmnopqrstuvwxyz"
        with _client(self.store) as client:
            authorized = self._authorize(
                client,
                {
                    "client_id": "qwenwork",
                    "redirect_uri": DEEP_LINK,
                    "code_challenge": _code_challenge(verifier),
                    "state": "cw-1",
                },
            )
            self.assertEqual(authorized.status_code, 302, authorized.text)
            location = authorized.headers["location"]
            self.assertTrue(location.startswith(self.CONSENT_URL), location)
            query = parse_qs(urlsplit(location).query)
            self.assertEqual(query["source"], ["qwenwork"])
            txn_id = query["txn_id"][0]

            resumed = client.get(
                "/oauth/resume",
                params={"txn_id": txn_id, "ticket": "uuid-ticket-1"},
                follow_redirects=False,
            )
            self.assertEqual(resumed.status_code, 302, resumed.text)
            callback = resumed.headers["location"]
            self.assertTrue(callback.startswith(DEEP_LINK), callback)
            code = parse_qs(urlsplit(callback).query)["code"][0]
            self.assertTrue(code.startswith("rf_auth_code_"))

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
            # 事务取走即删，resume 不能二次使用
            again = client.get(
                "/oauth/resume",
                params={"txn_id": txn_id, "ticket": "uuid-ticket-1"},
                follow_redirects=False,
            )
            self.assertEqual(again.status_code, 400)

    def test_consent_source_doubao_for_non_qwen_client(self):
        with _client(self.store) as client:
            registered = client.post(
                "/register",
                json={"client_name": "Doubao Connector", "redirect_uris": [DOUBAO_CALLBACK]},
            )
            client_id = registered.json()["client_id"]
            authorized = self._authorize(
                client,
                {
                    "client_id": client_id,
                    "redirect_uri": DOUBAO_CALLBACK,
                    "code_challenge": _code_challenge("doubao-consent-verifier-0123456789ab"),
                    "state": "db-1",
                },
            )
            self.assertEqual(authorized.status_code, 302, authorized.text)
            query = parse_qs(urlsplit(authorized.headers["location"]).query)
            self.assertEqual(query["source"], ["doubaobangong"])

    def test_resume_deny(self):
        with _client(self.store) as client:
            authorized = self._authorize(
                client,
                {
                    "client_id": "qwenwork",
                    "redirect_uri": DEEP_LINK,
                    "code_challenge": _code_challenge("deny-verifier-0123456789abcdefghijkl"),
                },
            )
            txn_id = parse_qs(urlsplit(authorized.headers["location"]).query)["txn_id"][0]
            denied = client.get(
                "/oauth/resume",
                params={"txn_id": txn_id, "consent": "deny"},
                follow_redirects=False,
            )
            self.assertEqual(denied.status_code, 302)
            callback = denied.headers["location"]
            self.assertIn("error=access_denied", callback)


class PrefixMountTests(unittest.TestCase):
    """灰度前缀：REDFOX_AS_PATH_PREFIX=/test 时整套端点挂 /test 下。"""

    def setUp(self):
        self.store = _FakeStore()

    def test_endpoints_under_prefix(self):
        env = {
            "REDFOX_AS_PATH_PREFIX": "/test",
            "REDFOX_AS_RESOURCES": "https://mcp.redfox.hk/data/mcp",
        }
        with patch.dict(os.environ, env):
            with _client(self.store) as client:
                metadata = client.get("/test/.well-known/oauth-authorization-server")
                self.assertEqual(metadata.status_code, 200, metadata.text)
                # 元数据内容仍公布正式地址，切换时不需改环境变量
                body = metadata.json()
                self.assertTrue(str(body["authorization_endpoint"]).startswith("https://mcp.redfox.hk/authorize"))

                protected = client.get("/test/.well-known/oauth-protected-resource/data/mcp")
                self.assertEqual(protected.status_code, 200, protected.text)

                verifier = "prefix-verifier-0123456789abcdefghijklmnop"
                authorized = client.get(
                    "/test/authorize",
                    params={
                        "response_type": "code",
                        "client_id": "qwenwork",
                        "redirect_uri": DEEP_LINK,
                        "code_challenge": _code_challenge(verifier),
                        "code_challenge_method": "S256",
                    },
                    follow_redirects=False,
                )
                self.assertEqual(authorized.status_code, 302, authorized.text)
                code = parse_qs(urlsplit(authorized.headers["location"]).query)["code"][0]

                token = client.post(
                    "/test/token",
                    data={
                        "grant_type": "authorization_code",
                        "code": code,
                        "code_verifier": verifier,
                        "client_id": "qwenwork",
                        "redirect_uri": DEEP_LINK,
                    },
                )
                self.assertEqual(token.status_code, 200, token.text)

                # 无前缀路径不再可用
                bare = client.get("/.well-known/oauth-authorization-server")
                self.assertEqual(bare.status_code, 404)


if __name__ == "__main__":
    unittest.main()
