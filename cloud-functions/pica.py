"""PicaComic protocol adapted from JUKOMU/PicaComic-Api-Java (MIT).

Reference: 4858eac46177846c5f6c093028699bfc9250db92.
See docs/THIRD_PARTY_NOTICES.md for attribution and license.
"""
import hashlib
import hmac
import json
import os
import secrets
import time
from threading import Lock
from urllib.parse import quote, urlencode, urlsplit

from flask import has_request_context, request

from runtime import ApiError, budget, cache, http

API_KEY = "C69BAF41DA5ABD1FFEDC6D2FEA56B"
HMAC_KEY = "~d}$Q7$eIni=V)9\\RK/P.RM4;9[7|@/CA}b~OW!3?EV`:<>M7pddUBL5n|0/*Cn"
DEFAULT_DOMAINS = (
    "picaapi.go2778.com",
    "picacomic.com",
    "picaapi.acbbb.com",
    "picaapi.picacomic.com",
)
NONCE_CHARS = "ABCDEFGHJKMNPQRSTWXYZabcdefhijkmnprstwxyz2345678"


def signature(path, timestamp, nonce, method):
    payload = (path + str(timestamp) + nonce + method + API_KEY).lower()
    return hmac.new(HMAC_KEY.encode(), payload.encode(), hashlib.sha256).hexdigest()


def api_origins():
    configured = os.environ.get("PICA_API_URL")
    domains = [configured] if configured else os.environ.get("PICA_API_DOMAINS", ",".join(DEFAULT_DOMAINS)).split(",")
    origins = []
    for domain in domains:
        domain = domain.strip().rstrip("/")
        if not domain:
            continue
        origin = domain if "://" in domain else "https://" + domain
        parsed = urlsplit(origin)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username
                or parsed.password or parsed.path or parsed.query or parsed.fragment):
            raise ApiError(503, "PICA_API_URL / PICA_API_DOMAINS 必须为 HTTPS 域名，不含路径")
        if origin not in origins:
            origins.append(origin)
    if not origins:
        raise ApiError(503, "未配置可用的哔咔 API 域名")
    return origins


def image_quality():
    quality = os.environ.get("PICA_IMAGE_QUALITY", "medium").lower()
    if quality not in ("low", "medium", "high", "original"):
        raise ApiError(503, "PICA_IMAGE_QUALITY 必须为 low / medium / high / original")
    return quality


def caller_token():
    if not has_request_context():
        return None
    token = request.headers.get("Authorization")
    if token is None:
        for name in ("pica_token", "token", "authorization"):
            if name in request.cookies:
                token = request.cookies[name]
                break
    if token is None:
        return None
    token = token.strip()
    if token.lower() == "bearer":
        return ""
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    return token


def credentials():
    token = caller_token()
    if token is not None:
        return "caller", token, ""
    token = os.environ.get("PICA_TOKEN", "").strip()
    if token:
        if token.lower().startswith("bearer "):
            token = token[7:].strip()
        return "token", token, ""
    email = os.environ.get("PICA_EMAIL", "").strip()
    password = os.environ.get("PICA_PASSWORD", "")
    return ("account", email, password) if email or password else ("anonymous", "", "")


def cache_identity():
    # Include the effective account and upstream configuration even when clients
    # use the shared server login. Neither passwords nor tokens enter cache keys.
    values = [api_origins(), image_quality(), *credentials()]
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()


def media_url(media):
    if not isinstance(media, dict):
        raise ApiError(502, "哔咔图片信息缺失")
    direct = media.get("url") or media.get("imageUrl")
    if direct:
        url = direct
    else:
        server, path = media.get("fileServer"), media.get("path")
        if not isinstance(server, str) or not isinstance(path, str) or not server or not path:
            raise ApiError(502, "哔咔图片地址缺失")
        url = server.rstrip("/") + "/static/" + quote(path.lstrip("/"), safe="/%")
    if not isinstance(url, str):
        raise ApiError(502, "哔咔图片地址无效")
    if url.startswith("http://"):
        url = "https://" + url[7:]
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
        raise ApiError(502, "哔咔图片地址无效")
    return url


class PicaClient:
    def __init__(self, transport=http):
        self.transport = transport
        self._origin_lock = Lock()
        self._preferred_origin = None

    def headers(self, path, method, token=None):
        timestamp = str(int(time.time()))
        nonce = "".join(secrets.choice(NONCE_CHARS) for _ in range(32)).lower()
        headers = {
            "app-channel": "1",
            "app-uuid": "webUUIDv2",
            "app-version": "20251017",
            "app-platform": "android",
            "accept": "application/vnd.picacomic.com.v1+json",
            "Content-Type": "application/json; charset=UTF-8",
            "image-quality": image_quality(),
            "time": timestamp,
            "nonce": nonce,
            "signature": signature(path, timestamp, nonce, method),
        }
        if token:
            headers["authorization"] = token
        return headers

    def _request(self, method, path, token=None, body=None, params=None):
        path = path.lstrip("/")
        if params:
            path += "?" + urlencode(params)
        origins = api_origins()
        with self._origin_lock:
            preferred = self._preferred_origin
        if preferred in origins:
            origins.remove(preferred)
            origins.insert(0, preferred)
        for origin in origins:
            budget()
            try:
                response = self.transport.request(
                    method, origin + "/" + path,
                    headers=self.headers(path, method, token),
                    json=body, allow_redirects=False,
                )
            except self.transport.RequestException:
                continue
            status = response.status_code
            if status >= 500 or status == 408 or 300 <= status < 400:
                continue
            try:
                payload = response.json()
            except ValueError:
                # A blocked domain may return an HTML interstitial with HTTP 200.
                if 200 <= status < 300:
                    continue
                raise ApiError(502, "哔咔 API 返回了无效响应") from None
            if not isinstance(payload, dict):
                raise ApiError(502, "哔咔 API 返回了无效响应")
            code = payload.get("code", status)
            try:
                code = int(code)
            except (ValueError, TypeError):
                raise ApiError(502, "哔咔 API 状态码无效") from None
            if not 200 <= status < 300 or not 200 <= code < 300:
                error_status = status if not 200 <= status < 300 else code
                messages = {
                    400: "哔咔拒绝了请求，请检查账号或请求参数",
                    401: "哔咔登录已失效，请更新 Token 或检查服务端账号",
                    403: "哔咔账号无权访问此资源",
                    404: "哔咔漫画或章节不存在",
                    409: "哔咔内容正在更新，请稍后重试",
                    410: "哔咔资源已失效",
                    429: "哔咔请求过于频繁，请稍后重试",
                }
                raise ApiError(error_status if error_status in messages else 502,
                               messages.get(error_status, "哔咔 API 请求失败"))
            data = payload.get("data")
            if not isinstance(data, dict):
                raise ApiError(502, "哔咔 API 数据格式无效")
            with self._origin_lock:
                self._preferred_origin = origin
            return data
        raise ApiError(502, "无法连接哔咔 API，请检查部署区域或 PICA_API_DOMAINS")

    def _session_key(self, email, password):
        return cache.key(["pica-login-v1", api_origins(), email, password])

    def _account_token(self, email, password):
        if not email or not password:
            raise ApiError(503, "请同时配置 PICA_EMAIL 和 PICA_PASSWORD")
        def login():
            result = self._request("POST", "auth/sign-in", body={"email": email, "password": password})
            token = result.get("token")
            if not isinstance(token, str) or not token.strip():
                raise ApiError(502, "哔咔登录未返回 Token")
            # Match the Java client's atomic sign-in + profile contract.
            profile = self._request("GET", "users/profile", token=token)
            user = profile.get("user")
            if not isinstance(user, dict) or not (user.get("_id") or user.get("id")):
                raise ApiError(502, "哔咔登录未返回有效用户信息")
            return token.encode()
        token, _ = cache.load(self._session_key(email, password), login, 6 * 3600)
        return token.decode()

    def request(self, method, path, body=None, params=None):
        mode, value, password = credentials()
        if mode == "anonymous":
            raise ApiError(401, "请携带哔咔 Authorization Token，或配置 PICA_TOKEN / PICA_EMAIL + PICA_PASSWORD")
        if mode in ("caller", "token"):
            if not value:
                raise ApiError(401, "哔咔 Token 不能为空")
            return self._request(method, path, token=value, body=body, params=params)
        token = self._account_token(value, password)
        try:
            return self._request(method, path, token=token, body=body, params=params)
        except ApiError as error:
            if error.status != 401:
                raise
        # Only a server account can renew a session. Never replace caller tokens
        # with the server identity after an authentication failure.
        session_key = self._session_key(value, password)
        if cache.get(session_key) == token.encode():
            cache.delete(session_key)
        token = self._account_token(value, password)
        return self._request(method, path, token=token, body=body, params=params)

    def fetch_image(self, media):
        # Image fileServers receive no API signature, token or caller Cookie.
        response = self.transport.get(media_url(media))
        if response.status_code != 200:
            status = response.status_code
            raise ApiError(status if status in (403, 404, 410, 429) else 502, "哔咔图片下载失败")
        return response.content


client = PicaClient()
