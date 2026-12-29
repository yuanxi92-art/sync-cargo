# -*- coding: utf-8 -*-
"""鉴权层：把不同平台的认证方式做成可插拔的几种，统一往请求里注入凭据。

支持：无鉴权 / Basic / Bearer / API Key（Header·Query·Body）/ 自定义签名 /
先登录换 Token / OAuth2 客户端凭证。

签名是最容易踩坑的一环，所以做成「模板 + 算法」两段式：
    sign_template 里可以写 {api_key} {api_secret} {timestamp} {nonce}
    {params_sorted} 会自动拼成 k1=v1&k2=v2（按 key 排序、跳过空值）
再交给 MD5 / SHA1 / SHA256 / HMAC-* 计算，可选择大写或 Base64 输出。
"""
import base64
import hashlib
import hmac
import json
import time

import requests

from . import template as tpl
from .jsonx import resolve


class AuthError(Exception):
    pass


class Authenticator:
    def __init__(self, cfg, session, log=None, timeout=30):
        self.cfg = cfg or {}
        self.session = session
        self.log = log or (lambda m: None)
        self.timeout = max(5, int(timeout or 30))
        self._token = None
        self._token_exp = 0.0

    # ---------------------------------------------------------------- 对外
    @property
    def type(self):
        return (self.cfg.get("type") or "none").strip().lower()

    def decorate(self, headers, params, body, ctx):
        """就地修改 headers / params / body，ctx 是渲染用的上下文。"""
        kind = self.type
        if kind in ("", "none"):
            return
        if kind == "basic":
            # Basic 交给 requests 的 auth 参数，这里只把凭据放进 ctx 供签名用
            headers["__basic__"] = (self.cfg.get("username") or "", self.cfg.get("password") or "")
            return
        if kind == "bearer":
            token = self._render(self.cfg.get("token") or self.cfg.get("api_key") or "", ctx)
            if not token:
                raise AuthError("Bearer 模式缺少 Token")
            prefix = self.cfg.get("token_prefix")
            prefix = "Bearer " if prefix is None else prefix
            self._inject(headers, params, body, self.cfg.get("token_in") or "header",
                         self.cfg.get("token_header") or "Authorization",
                         (prefix + token) if prefix else token, token)
            return
        if kind == "api_key":
            key = self._render(self.cfg.get("api_key") or "", ctx)
            self._inject(headers, params, body, self.cfg.get("key_in") or "header",
                         self.cfg.get("key_name") or "X-API-Key", key, key)
            return
        if kind == "sign":
            self._apply_sign(headers, params, body, ctx)
            return
        if kind == "login_token":
            token = self._login_token(ctx)
            prefix = self.cfg.get("token_prefix")
            prefix = "Bearer " if prefix is None else prefix
            self._inject(headers, params, body, self.cfg.get("token_in") or "header",
                         self.cfg.get("token_header") or "Authorization",
                         (prefix + token) if prefix else token, token)
            return
        if kind == "oauth2":
            token = self._oauth_token(ctx)
            prefix = self.cfg.get("token_prefix")
            prefix = "Bearer " if prefix is None else prefix
            self._inject(headers, params, body, self.cfg.get("token_in") or "header",
                         self.cfg.get("token_header") or "Authorization",
                         (prefix + token) if prefix else token, token)
            return
        raise AuthError(f"未知鉴权类型：{kind}")

    def reset(self):
        self._token = None
        self._token_exp = 0.0

    # ---------------------------------------------------------------- 注入
    @staticmethod
    def _inject(headers, params, body, where, name, raw_value, token_value):
        where = (where or "header").lower()
        if where == "header":
            # requests 要求 header 值必须是 str/bytes；时间戳和数字型 extra_fields 要转成字符串
            headers[name] = raw_value if isinstance(raw_value, (str, bytes)) else str(raw_value)
        elif where == "query":
            params[name] = raw_value
        elif where == "body":
            if not isinstance(body, dict):
                raise AuthError(
                    f"请求体不是键值对象，无法把鉴权字段 {name} 写入 body；"
                    "请把 key_in/sign_in/timestamp_in/extra_in 改为 header 或 query，"
                    "或改用 json/form 等结构化请求体")
            body[name] = raw_value
        else:
            raise AuthError(f"注入位置不支持：{where}")

    def _render(self, value, ctx):
        return tpl.render(value, ctx) if isinstance(value, str) else value

    # ---------------------------------------------------------------- 签名
    def _apply_sign(self, headers, params, body, ctx):
        c = self.cfg
        unit = (c.get("timestamp_unit") or "s").lower()
        ts = int(time.time() * 1000) if unit == "ms" else int(time.time())
        nonce = c.get("nonce") or tpl.new_uuid()
        sctx = dict(ctx)
        sctx.update({
            "api_key": c.get("api_key") or "",
            "api_secret": c.get("api_secret") or "",
            "timestamp": ts,
            "ts": ts,
            "nonce": nonce,
            "params_sorted": tpl.params_sorted(params),
            "body_sorted": tpl.params_sorted(body or {}),
        })
        # 1) 时间戳与固定字段先落位，签名要覆盖到它们
        ts_name = (c.get("timestamp_name") or "").strip()
        ts_in = (c.get("timestamp_in") or c.get("sign_in") or "body").lower()
        if ts_name:
            self._inject(headers, params, body, ts_in, ts_name, ts, ts)
        extra = c.get("extra_fields") or {}
        if isinstance(extra, dict):
            extra_in = (c.get("extra_in") or ts_in or "body").lower()
            for k, v in extra.items():
                val = tpl.render(v, sctx) if isinstance(v, str) else v
                self._inject(headers, params, body, extra_in, k, val, val)
                sctx.setdefault(k, val)
        # 2) 拼签名原文
        raw_tpl = c.get("sign_template") or "{api_key}{api_secret}{timestamp}"
        sctx["params_sorted"] = tpl.params_sorted(params)
        sctx["body_sorted"] = tpl.params_sorted(body or {})
        raw = tpl.render(raw_tpl, sctx)
        sign = make_signature(raw, c.get("sign_algo") or "md5",
                              c.get("api_secret") or c.get("api_key") or "",
                              upper=bool(c.get("sign_upper", False)),
                              encode=(c.get("sign_encode") or "hex").lower())
        sign_in = (c.get("sign_in") or ts_in or "body").lower()
        sign_name = c.get("sign_name") or "sign"
        self._inject(headers, params, body, sign_in, sign_name, sign, sign)
        self.log(f"签名：{raw_tpl} → {raw[:40]}… → {sign[:16]}…")

    # ---------------------------------------------------------------- 登录取 token
    def _login_token(self, ctx):
        if self._token and time.time() < self._token_exp:
            return self._token
        c = self.cfg
        base = (c.get("login_base_url") or c.get("base_url") or "").rstrip("/")
        path = (c.get("login_path") or "").strip()
        if path.lower().startswith("http"):
            url = path
        elif path and base:
            url = base + (path if path.startswith("/") else "/" + path)
        else:
            url = base or path
        if not url:
            raise AuthError("登录取 Token 模式缺少登录地址")
        payload = c.get("login_payload") or {}
        if not isinstance(payload, dict) or not payload:
            if c.get("username") or c.get("password"):
                payload = {"username": "{username}", "password": "{password}"}
            else:
                raise AuthError("登录取 Token 模式缺少登录请求体")
        lctx = dict(ctx)
        lctx.update({"username": c.get("username") or "", "password": c.get("password") or "",
                     "api_key": c.get("api_key") or "", "api_secret": c.get("api_secret") or ""})
        rendered = tpl.render_deep(payload, lctx)
        headers = {}
        for k, v in (c.get("login_headers") or {}).items():
            headers[k] = tpl.render(v, lctx)
        btype = (c.get("login_body_type") or "json").lower()
        try:
            if btype == "form":
                resp = self.session.post(url, data=rendered, headers=headers, timeout=self.timeout)
            else:
                resp = self.session.post(url, json=rendered, headers=headers, timeout=self.timeout)
        except requests.RequestException as e:
            raise AuthError(f"登录请求失败：{e}")
        if resp.status_code != 200:
            raise AuthError(f"登录失败：HTTP {resp.status_code} {resp.text[:200]}")
        try:
            js = resp.json()
        except ValueError:
            raise AuthError(f"登录返回非 JSON：{resp.text[:200]}")
        token_path = c.get("token_path") or ""
        token = resolve(js, token_path) if token_path else None
        if not token:
            for p in ("$.data.token", "$.data.access_token", "$.token", "$.access_token",
                      "$.accessToken", "$.data.accessToken"):
                token = resolve(js, p)
                if token:
                    break
        if not token:
            raise AuthError(f"登录响应里找不到 token：{json.dumps(js, ensure_ascii=False)[:200]}")
        expire = int(c.get("token_expire_seconds") or 0)
        if not expire and c.get("token_expire_path"):
            try:
                expire = int(resolve(js, c.get("token_expire_path")) or 0)
            except (TypeError, ValueError):
                expire = 0
        self._token = str(token)
        self._token_exp = time.time() + (expire if expire > 0 else 3600 * 12)
        self.log("登录成功，已获取 Token")
        return self._token

    # ---------------------------------------------------------------- OAuth2
    def _oauth_token(self, ctx):
        if self._token and time.time() < self._token_exp:
            return self._token
        c = self.cfg
        url = c.get("token_url") or ""
        if not url:
            raise AuthError("OAuth2 缺少 token 地址")
        data = {
            "grant_type": c.get("grant_type") or "client_credentials",
            "client_id": c.get("client_id") or c.get("username") or "",
            "client_secret": c.get("client_secret") or c.get("password") or "",
        }
        if c.get("scope"):
            data["scope"] = c.get("scope")
        extra = c.get("oauth_extras") or {}
        if isinstance(extra, dict):
            data.update(extra)
        try:
            resp = self.session.post(url, data=data, timeout=self.timeout)
        except requests.RequestException as e:
            raise AuthError(f"OAuth2 取 Token 失败：{e}")
        if resp.status_code != 200:
            raise AuthError(f"OAuth2 取 Token 失败：HTTP {resp.status_code} {resp.text[:200]}")
        try:
            js = resp.json()
        except ValueError:
            raise AuthError(f"OAuth2 返回非 JSON：{resp.text[:200]}")
        token = js.get("access_token") or (js.get("data") or {}).get("access_token")
        if not token:
            raise AuthError(f"OAuth2 响应里没有 access_token：{json.dumps(js, ensure_ascii=False)[:200]}")
        try:
            expires = int(js.get("expires_in") or 3600)
        except (TypeError, ValueError):
            expires = 3600
        expires = max(0, expires)
        # 提前一点刷新，但短有效期（如 1~5 秒）按 90% 缓存，不能硬套 30 秒余量或 60 秒下限
        ttl = expires - min(30.0, expires * 0.1)
        self._token = str(token)
        self._token_exp = time.time() + max(0.0, ttl)
        self.log("OAuth2 Token 获取成功")
        return self._token


def make_signature(raw, algo, secret_key="", upper=False, encode="hex"):
    """按算法计算签名。raw 是拼好的原文，secret_key 只给 HMAC 用。"""
    algo = (algo or "md5").lower().replace("-", "_")
    data = (raw or "").encode("utf-8")
    key = (secret_key or "").encode("utf-8")
    if algo in ("md5", "sha1", "sha256", "sha512"):
        digest = hashlib.new(algo, data).digest()
    elif algo.startswith("hmac"):
        name = algo.split("_", 1)[-1] if "_" in algo else "sha256"
        name = {"md5": "md5", "sha1": "sha1", "sha256": "sha256", "sha512": "sha512"}.get(name, "sha256")
        digest = hmac.new(key, data, getattr(hashlib, name)).digest()
    else:
        raise AuthError(f"不支持的签名算法：{algo}")
    if (encode or "hex") == "base64":
        out = base64.b64encode(digest).decode("ascii")
    else:
        out = digest.hex()
    return out.upper() if upper else out
