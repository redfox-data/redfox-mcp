"""OAuth 授权层，协议逻辑复用 fastmcp，状态落后台（公共授权服务器）。

从 redfox-data-mcp（豆包办公）与 redfox-qwen-mcp（千问办公）的授权层合并
抽出。渠道差异集中在本模块的客户端兼容规则里，协议与存储行为两个渠道
完全一致：

- 豆包办公：DCR 未声明 auth method 时按回调前缀智能默认（连接器 →
  client_secret_basic，回环/其它 → none）；redirect_uri 放行
  api.doubao-dev.com 回调前缀；同意页 source=doubaobangong。
- 千问办公：固定 client_id=qwenwork 预注册兜底（公共客户端）；回调地址
  精确白名单（qwenwork-cn:// 自定义协议 + Nango 代理回调）；DCR 未声明
  一律归一 none；同意页 source=qwenwork。
- WorkBuddy Connector：回调按域名白名单放行（*.workbuddy.cn、
  *.codebuddy.cn、copilot.tencent.com，回调由平台自动生成无法逐条预注册）；
  同意页 source=workbuddy。

状态落后台远端存储（oauth_store.py），动态客户端、同意页事务、授权码、
访问/刷新令牌不落进程内存。存储键格式、令牌前缀（rf_）、TTL 与豆包线上
部署逐字节一致——切换路由到本服务后，存量客户端与令牌不受影响。

未设置 REDFOX_OAUTH_CONSENT_URL 时 /authorize 直接自动发码（stub 用户），
供灰度自检；生产设置同意页地址后走 txn + /oauth/resume。
"""

from __future__ import annotations

import os
import secrets
import time
from typing import Any, Dict, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyHttpUrl, AnyUrl, model_validator
from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse, Response

from fastmcp.server.auth.providers.in_memory import InMemoryOAuthProvider

from redfox_oauth_mcp.oauth_store import HttpOAuthStateStore, build_state_store


def _stub_user_id() -> str:
    """未接同意页时的 stub 身份。生产走同意页 + ticket，不经过这里。"""
    return os.getenv("REDFOX_OAUTH_STUB_USER_ID", "redfox-test-user")


_AUTH_CODE_TTL_SECONDS = 5 * 60
_ACCESS_TOKEN_TTL_SECONDS = 60 * 60


class _PendingConsent:
    """一次 /authorize 暂存的原始参数，等同意页带着 ticket 回来再发 code。"""

    def __init__(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> None:
        scopes = list(params.scopes or [])
        if client.scope:
            allowed = set(client.scope.split())
            scopes = [item for item in scopes if item in allowed]
        self.client_id = client.client_id or ""
        self.redirect_uri = str(params.redirect_uri)
        self.redirect_uri_provided_explicitly = params.redirect_uri_provided_explicitly
        self.state = params.state
        self.scopes = scopes
        self.code_challenge = params.code_challenge
        self.resource = params.resource

    def to_payload(self) -> Dict[str, Any]:
        return {
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "redirect_uri_provided_explicitly": self.redirect_uri_provided_explicitly,
            "state": self.state,
            "scopes": self.scopes,
            "code_challenge": self.code_challenge,
            "resource": self.resource,
        }

    @classmethod
    def from_payload(cls, payload: Dict[str, Any]) -> "_PendingConsent":
        pending = cls.__new__(cls)
        pending.client_id = str(payload.get("client_id") or "")
        pending.redirect_uri = str(payload.get("redirect_uri") or "")
        pending.redirect_uri_provided_explicitly = bool(
            payload.get("redirect_uri_provided_explicitly")
        )
        pending.state = payload.get("state")
        pending.scopes = [str(item) for item in payload.get("scopes") or []]
        pending.code_challenge = str(payload.get("code_challenge") or "")
        pending.resource = payload.get("resource")
        return pending


# 同意页来源按渠道区分，便于红狐侧统计与页面差异化。
DOUBAO_CONSENT_SOURCE = "doubaobangong"
QWEN_CONSENT_SOURCE = "qwenwork"
WORKBUDDY_CONSENT_SOURCE = "workbuddy"


def _consent_page_url() -> str:
    return os.getenv("REDFOX_OAUTH_CONSENT_URL", "").strip()


def _with_txn(consent_url: str, txn_id: str, source: str) -> str:
    """同意页地址补上 txn_id 与渠道 source。"""
    parts = urlsplit(consent_url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query.setdefault("source", source)
    query["txn_id"] = txn_id
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


# 豆包办公客户端的回调地址由运行环境临时生成，DCR 与 /authorize 两次提交的不一定一致，
# SDK 默认的精确匹配会拒掉。按豆包接入文档 7.1.3 的临时加白建议，放行该前缀
# （限定 HTTPS、Host 与完整路径前缀，不做通配）。
DOUBAO_CALLBACK_PREFIX = "https://api.doubao-dev.com/api/oauth/v1/callback/personal/cb_ah_"


# 千问办公客户端以公共客户端身份发起授权，不持有 client_secret。DCR 不可用时
# 使用固定 client_id=qwenwork，按文档要求提前预注册（get_client 兜底返回）。
QWEN_CLIENT_ID = "qwenwork"
QWEN_CLIENT_NAME = "QwenWork"

# 回调白名单按千问办公文档精确匹配，不支持前缀匹配或通配。默认放行生产环境的
# 桌面端深链和 Web 端 Nango 代理回调，以及文档列出的开发 / Canary / Review App
# 变体。平台更新回调清单时，用 REDFOX_QWEN_CALLBACK_URIS 追加（逗号或换行分隔），
# 不需要改代码。
QWEN_CALLBACK_URIS: list[str] = [
    "qwenwork-cn://mcp-oauth",
    "qwenwork-cn-dev://mcp-oauth",
    "qwenwork-cn-canary://mcp-oauth",
    "https://nango.qwenwork.cn/oauth/callback",
    "https://nango-cn-main-3uvzij.mulerun.cn/oauth/callback",
]


def callback_uris() -> list[str]:
    """默认白名单 + REDFOX_QWEN_CALLBACK_URIS 追加项，去重保持顺序。"""
    uris = list(QWEN_CALLBACK_URIS)
    extra = os.getenv("REDFOX_QWEN_CALLBACK_URIS", "")
    for item in extra.replace(",", "\n").split("\n"):
        item = item.strip()
        if item and item not in uris:
            uris.append(item)
    return uris


def _is_qwen_client(client_id: Optional[str], redirect_uri: AnyUrl | None) -> bool:
    """按 client_id / 回调地址识别千问办公客户端，同意页 source 据此分流。"""
    if client_id == QWEN_CLIENT_ID:
        return True
    return redirect_uri is not None and str(redirect_uri) in callback_uris()


# WorkBuddy Connector 文档要求服务方把回调域名加入白名单并支持多级子域
# 通配：*.workbuddy.cn、*.workbuddy.ai、*.codebuddy.cn、copilot.tencent.com、
# staging-codebuddy.tencent.com。回调 URI 由 WorkBuddy 系统按 connector source
# 自动生成，无法逐条预注册，故按域名放行；HTTPS + 域名后缀匹配（裸域与其
# 任意层级子域），协议、路径、查询串不限制。
WORKBUDDY_CALLBACK_DOMAINS: list[str] = [
    "workbuddy.cn",
    "workbuddy.ai",
    "codebuddy.cn",
    "copilot.tencent.com",
    "staging-codebuddy.tencent.com",
]


def workbuddy_callback_domains() -> list[str]:
    """默认域名 + REDFOX_WORKBUDDY_CALLBACK_DOMAINS 追加项（逗号或换行分隔）。"""
    domains = list(WORKBUDDY_CALLBACK_DOMAINS)
    extra = os.getenv("REDFOX_WORKBUDDY_CALLBACK_DOMAINS", "")
    for item in extra.replace(",", "\n").split("\n"):
        item = item.strip().lower()
        if item and item not in domains:
            domains.append(item)
    return domains


def workbuddy_callback_allowed(redirect_uri: AnyUrl | None) -> bool:
    """回调 URI 是否落在 WorkBuddy 域名白名单内。"""
    if redirect_uri is None:
        return False
    parts = urlsplit(str(redirect_uri))
    if parts.scheme.lower() != "https" or not parts.netloc:
        return False
    host = parts.netloc.rsplit("@", 1)[-1].split(":")[0].lower()
    for domain in workbuddy_callback_domains():
        if host == domain or host.endswith("." + domain):
            return True
    return False


def _is_loopback_uri(redirect_uri: AnyUrl | None) -> bool:
    """回调是否为本机回环（127.0.0.1 / localhost / ::1，端口任意）。"""
    if redirect_uri is None:
        return False
    parts = urlsplit(str(redirect_uri))
    if parts.scheme.lower() not in ("http", "https"):
        return False
    host = parts.netloc.rsplit("@", 1)[-1].split(":")[0].strip("[]").lower()
    return host in ("127.0.0.1", "localhost", "::1")


# WorkBuddy 本地/桌面客户端 DCR 动态注册后用本机回环回调换码（端口随机，
# 实测 http://127.0.0.1:<port>/oauth/callback），域名白名单判不中会误标
# doubaobangong；client_name 含 workbuddy/codebuddy 或回环回调都归 workbuddy。
# 豆包自定义链接同样走回环，会被归成 workbuddy 品牌页——source 只影响同意页
# 展示与统计，不影响发码，属可接受取舍；豆包连接器走域名前缀仍归 doubaobangong。
WORKBUDDY_CLIENT_NAME_HINTS = ("workbuddy", "codebuddy")


def workbuddy_client_hinted(
    client_name: Optional[str], redirect_uri: AnyUrl | None
) -> bool:
    """是否应把该客户端按 WorkBuddy 渠道分流（域名白名单 / client_name / 回环）。"""
    name = (client_name or "").lower()
    if any(hint in name for hint in WORKBUDDY_CLIENT_NAME_HINTS):
        return True
    if workbuddy_callback_allowed(redirect_uri):
        return True
    return _is_loopback_uri(redirect_uri)


def _fixed_qwen_client() -> "_CompatClient":
    """未走 DCR 时的预注册公开客户端：固定 client_id、回调白名单、无 secret。"""
    return _CompatClient(
        client_id=QWEN_CLIENT_ID,
        client_name=QWEN_CLIENT_NAME,
        redirect_uris=callback_uris(),
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        token_endpoint_auth_method="none",
    )


class _CompatClient(OAuthClientInformationFull):
    """合并各渠道的客户端兼容规则，读取归一与校验放宽。

    - redirect_uri：豆包回调前缀、千问回调白名单精确命中时放行（自定义协议
      qwenwork-cn:// 多数校验器默认只认 HTTPS，需显式放行）；WorkBuddy
      按域名白名单放行（平台自动生成回调无法逐条预注册）；其余回落 SDK
      的注册值精确匹配；
    - scope：OAuth 2.0 可选参数，客户端可能动态追加 scope，与注册值不一定
      一致，SDK 默认按注册值精确匹配、不符即 invalid_scope 拒掉，这里放行，
      交由 provider 下游按 client.scope 裁剪；
    - 读取时归一公开客户端：豆包连接器与千问办公都按公开客户端行为换令牌
      （不带 client_secret），按密文客户端校验会直接 401（2026-11-16 豆包
      第二次 401 根因）；DCR 响应仍按注册请求回显声明值，平台预检不受影响。
    """

    def validate_redirect_uri(self, redirect_uri: AnyUrl | None) -> AnyUrl:
        if redirect_uri is not None:
            text = str(redirect_uri)
            if text.startswith(DOUBAO_CALLBACK_PREFIX) or text in callback_uris():
                return redirect_uri
        if workbuddy_callback_allowed(redirect_uri):
            return redirect_uri
        return super().validate_redirect_uri(redirect_uri)

    def validate_scope(self, requested_scope: str | None) -> list[str] | None:
        if not requested_scope:
            return None
        scopes = [item for item in requested_scope.split(" ") if item]
        return scopes or None

    @model_validator(mode="after")
    def _force_public_client(self) -> "_CompatClient":
        # 线上目前没有真机密客户端，读取时一律归一公开客户端；将来接入真机密
        # 客户端时再按 client_id/回调前缀细分。
        if self.token_endpoint_auth_method in (
            "client_secret_post",
            "client_secret_basic",
        ):
            self.token_endpoint_auth_method = "none"
            self.client_secret = None
            self.client_secret_expires_at = None
        return self


class RedFoxOAuthProvider(InMemoryOAuthProvider):
    """fastmcp 内置 InMemoryOAuthProvider 之上，把全部状态换成后台远端存储。

    覆盖：register_client/get_client（client）、authorize（txn/code）、
    授权码 load/exchange（code，take 一次有效）、访问/刷新令牌签发与撤销
    （access/refresh）。协议行为与父类一致，只改状态落点。

    设置 REDFOX_OAUTH_CONSENT_URL 后，/authorize 不再直接发码，而是 302 到红狐同意页
    （source 按渠道分流）；同意页带回 ticket 后由 /oauth/resume 发 code。
    未设置时保持 stub 自动发码，灰度自检脚本不受影响。
    """

    def __init__(
        self,
        *args: Any,
        store: Optional[HttpOAuthStateStore] = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._store = store if store is not None else build_state_store()

    @property
    def scopes_supported(self) -> list[str] | None:  # type: ignore[override]
        # 各渠道均无真实业务 scope，PRM 里省略该字段，
        # 避免客户端对空数组执行“动态追加 scopes_supported”逻辑。
        return None

    # ---- 客户端注册（DCR） ----
    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        # token_endpoint_auth_method 以 DCR 请求为准：显式声明 basic/post 的按
        # 机密客户端注册、保留 SDK 颁发的 secret（豆包连接器预检要求注册响应
        # 原样回显声明值）；未声明的已在 HTTP 层按渠道归一（豆包连接器前缀补
        # basic、其余补 none），公开客户端换令牌不带 secret 也能通过。
        if (
            client_info.scope is not None
            and self.client_registration_options is not None
            and self.client_registration_options.valid_scopes is not None
        ):
            requested_scopes = set(client_info.scope.split())
            valid_scopes = set(self.client_registration_options.valid_scopes)
            if requested_scopes - valid_scopes:
                raise ValueError(
                    f"Requested scopes are not valid: {', '.join(requested_scopes - valid_scopes)}"
                )
        if client_info.client_id is None:
            raise ValueError("client_id is required for client registration")
        await self._store.put(
            "client", client_info.client_id, client_info.model_dump(mode="json")
        )

    async def get_client(self, client_id: str) -> Optional[OAuthClientInformationFull]:
        payload = await self._store.get("client", client_id)
        if payload is not None:
            return _CompatClient.model_validate(payload)
        if client_id == QWEN_CLIENT_ID:
            # DCR 不可用 / 未注册时，千问办公使用固定 client_id=qwenwork。
            # 文档要求提前注册该客户端，这里以无状态兜底实现，多实例部署
            # 不需要每个实例都先写一次注册表。
            return _fixed_qwen_client()
        return None

    # ---- 授权（/authorize） ----
    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        consent_url = _consent_page_url()
        if not consent_url:
            # 未接同意页：stub 自动发码，并绑定固定测试用户。
            scopes = self._allowed_scopes(client, params)
            code = await self._issue_code(client, params, scopes, _stub_user_id())
            return construct_redirect_uri(
                str(params.redirect_uri), code=code, state=params.state
            )

        source = (
            QWEN_CONSENT_SOURCE
            if _is_qwen_client(client.client_id, params.redirect_uri)
            else WORKBUDDY_CONSENT_SOURCE
            if workbuddy_client_hinted(client.client_name, params.redirect_uri)
            else DOUBAO_CONSENT_SOURCE
        )
        txn_id = secrets.token_urlsafe(24)
        pending = _PendingConsent(client, params)
        await self._store.put("txn", txn_id, pending.to_payload())
        return _with_txn(consent_url, txn_id, source)

    async def take_pending(self, txn_id: str) -> Optional[Dict[str, Any]]:
        """取走并删除一条同意页事务；不存在或已过期返回 None。"""
        return await self._store.take("txn", txn_id)

    async def finish_consent(self, pending: _PendingConsent, user_id: str) -> str:
        """验过 ticket 后发授权码，并 302 回 OAuth 客户端回调。"""
        code = f"rf_auth_code_{secrets.token_hex(16)}"
        auth_code = AuthorizationCode(
            code=code,
            client_id=pending.client_id,
            redirect_uri=pending.redirect_uri,
            redirect_uri_provided_explicitly=pending.redirect_uri_provided_explicitly,
            scopes=pending.scopes,
            expires_at=time.time() + _AUTH_CODE_TTL_SECONDS,
            code_challenge=pending.code_challenge,
            resource=pending.resource,
        )
        await self._store.put(
            "code",
            code,
            {"auth_code": auth_code.model_dump(mode="json"), "user_id": user_id},
        )
        return construct_redirect_uri(
            str(pending.redirect_uri), code=code, state=pending.state
        )

    def deny_consent(self, pending: _PendingConsent) -> str:
        return construct_redirect_uri(
            str(pending.redirect_uri),
            error="access_denied",
            state=pending.state,
        )

    # ---- 授权码换令牌（/token，一次有效） ----
    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> Optional[AuthorizationCode]:
        payload = await self._store.get("code", authorization_code)
        if payload is None:
            return None
        auth_code = AuthorizationCode.model_validate(payload.get("auth_code"))
        if auth_code.client_id != client.client_id:
            return None
        if auth_code.expires_at < time.time():
            await self._store.delete("code", authorization_code)
            return None
        return auth_code

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        payload = await self._store.take("code", authorization_code.code)
        if payload is None:
            raise TokenError(
                "invalid_grant", "Authorization code not found or already used."
            )
        user_id = payload.get("user_id")
        return await self._issue_tokens(client, authorization_code.scopes, user_id)

    # ---- 刷新令牌（/token refresh，轮换） ----
    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> Optional[RefreshToken]:
        payload = await self._store.get("refresh", refresh_token)
        if payload is None:
            return None
        token_obj = RefreshToken.model_validate(payload)
        if token_obj.client_id != client.client_id:
            return None
        if token_obj.expires_at is not None and token_obj.expires_at < time.time():
            await self.revoke_token(token_obj)
            return None
        return token_obj

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        original_scopes = set(refresh_token.scopes)
        requested_scopes = set(scopes)
        if not requested_scopes.issubset(original_scopes):
            raise TokenError(
                "invalid_scope",
                "Requested scopes exceed those authorized by the refresh token.",
            )
        # take 保证轮换原子性：两个实例并发刷新时只有一个成功
        payload = await self._store.take("refresh", refresh_token.token)
        if payload is None:
            raise TokenError("invalid_grant", "refresh token does not exist")
        old_access = payload.get("access_token")
        if old_access:
            await self._store.delete("access", old_access)
        return await self._issue_tokens(client, scopes, refresh_token.subject)

    # ---- 访问令牌校验（Bearer） ----
    async def load_access_token(self, token: str) -> Optional[AccessToken]:  # type: ignore[override]
        payload = await self._store.get("access", token)
        if payload is None:
            return None
        token_obj = AccessToken.model_validate(payload)
        if token_obj.expires_at is not None and token_obj.expires_at < time.time():
            await self._store.delete("access", token)
            return None
        return token_obj

    # ---- 撤销（/revoke，连同配对令牌） ----
    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        if isinstance(token, AccessToken):
            payload = await self._store.take("access", token.token)
            if payload and payload.get("refresh_token"):
                await self._store.delete("refresh", payload["refresh_token"])
        elif isinstance(token, RefreshToken):
            payload = await self._store.take("refresh", token.token)
            if payload and payload.get("access_token"):
                await self._store.delete("access", payload["access_token"])

    # ---- 内部工具 ----
    def _allowed_scopes(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> list[str]:
        scopes = list(params.scopes or [])
        if client.scope:
            allowed = set(client.scope.split())
            scopes = [item for item in scopes if item in allowed]
        return scopes

    async def _issue_code(
        self,
        client: OAuthClientInformationFull,
        params: AuthorizationParams,
        scopes: list[str],
        user_id: str,
    ) -> str:
        if client.client_id is None:
            raise AuthorizeError(
                error="invalid_client", error_description="Client ID is required"
            )
        code = f"rf_auth_code_{secrets.token_hex(16)}"
        auth_code = AuthorizationCode(
            code=code,
            client_id=client.client_id,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            scopes=scopes,
            expires_at=time.time() + _AUTH_CODE_TTL_SECONDS,
            code_challenge=params.code_challenge,
            resource=params.resource,
        )
        await self._store.put(
            "code",
            code,
            {"auth_code": auth_code.model_dump(mode="json"), "user_id": user_id},
        )
        return code

    async def _issue_tokens(
        self,
        client: OAuthClientInformationFull,
        scopes: list[str],
        user_id: Optional[str],
    ) -> OAuthToken:
        if client.client_id is None:
            raise TokenError("invalid_client", "Client ID is required")
        access_token_value = f"rf_access_token_{secrets.token_hex(32)}"
        refresh_token_value = f"rf_refresh_token_{secrets.token_hex(32)}"
        access_expires_at = int(time.time() + _ACCESS_TOKEN_TTL_SECONDS)
        access = AccessToken(
            token=access_token_value,
            client_id=client.client_id,
            scopes=scopes,
            expires_at=access_expires_at,
        )
        refresh = RefreshToken(
            token=refresh_token_value,
            client_id=client.client_id,
            scopes=scopes,
            expires_at=None,
        )
        if user_id:
            # 资源属主（红狐 user_id）同时写进 subject 与 claims。
            # 业务函数侧 fastmcp 的 get_access_token() 把 SDK AccessToken 转成
            # fastmcp AccessToken 时逐字段重建、只保留 claims、丢弃 subject，
            # 因此 claims 才是工具调用侧可靠读取 user_id 的通道。
            access.subject = user_id
            access.claims = {"redfox_user_id": user_id}
            refresh.subject = user_id
        # 配对信息一并存进 payload，撤销时删掉成对令牌
        await self._store.put(
            "access",
            access_token_value,
            {**access.model_dump(mode="json"), "refresh_token": refresh_token_value},
        )
        await self._store.put(
            "refresh",
            refresh_token_value,
            {**refresh.model_dump(mode="json"), "access_token": access_token_value},
        )
        return OAuthToken(
            access_token=access_token_value,
            token_type="Bearer",
            expires_in=_ACCESS_TOKEN_TTL_SECONDS,
            refresh_token=refresh_token_value,
            scope=" ".join(scopes),
        )


# ---------------------------------------------------------------------------
# 组装
# ---------------------------------------------------------------------------
def build_oauth_provider(
    base_url: str,
    resource_base_url: Optional[str] = None,
    issuer_url: Optional[str] = None,
    store: Optional[HttpOAuthStateStore] = None,
) -> RedFoxOAuthProvider:
    """构造 OAuth provider。DCR 必须显式 enabled=True，否则 /register 不挂载。

    注意：InMemoryOAuthProvider.__init__ 不接受 issuer_url（仅基类 OAuthProvider 接受），
    故构造后再设 provider.issuer_url；get_routes() 在 run 时才读取，等效于构造期传入。
    """
    provider = RedFoxOAuthProvider(
        base_url=base_url,
        resource_base_url=resource_base_url,
        client_registration_options=ClientRegistrationOptions(enabled=True),
        revocation_options=RevocationOptions(enabled=True),
        store=store,
    )
    if issuer_url:
        provider.issuer_url = (
            AnyHttpUrl(issuer_url) if isinstance(issuer_url, str) else issuer_url
        )
    return provider


async def handle_oauth_resume(request: Request, provider: RedFoxOAuthProvider) -> Response:
    """同意页回调：ticket 在调试期直接当作红狐 user uuid。

    生产应改为调用账号侧验票接口，用一次性 ticket 换 user_id，不要信任浏览器传来的 uuid。
    事务取走即删，过期事务由后台判断并返回 None。
    """
    txn_id = request.query_params.get("txn_id", "")
    payload = await provider.take_pending(txn_id)
    if payload is None:
        return PlainTextResponse("授权事务不存在或已过期", status_code=400)
    pending = _PendingConsent.from_payload(payload)
    if request.query_params.get("consent") == "deny":
        return RedirectResponse(provider.deny_consent(pending), status_code=302)

    ticket = request.query_params.get("ticket", "").strip()
    if not ticket:
        return PlainTextResponse("缺少 ticket", status_code=400)

    return RedirectResponse(await provider.finish_consent(pending, ticket), status_code=302)
