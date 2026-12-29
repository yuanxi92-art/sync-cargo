# -*- coding: utf-8 -*-
"""通用 HTTP 数据源：把「一次接口长什么样」完全交给配置。

配置覆盖四件事（和 Airbyte / Singer 的做法一致，只是换成 JSON + 中文界面）：
    1. 请求怎么发      method / path / body_type / headers / params / body 模板
    2. 怎么鉴权        auth.type（见 auth.py）
    3. 怎么翻页        pagination.style（7 种）
    4. 记录在哪        records_path + response 校验

翻页状态机统一用 state 字典驱动，每种风格只负责三件事：
    inject(state) -> 往请求里塞参数
    advance(records, meta, state) -> 算出下一页的状态
    done(records, meta, state) -> 是否该停
"""
import datetime
import json
import re
import time

import requests
from requests.adapters import HTTPAdapter

from . import template as tpl
from .auth import AuthError, Authenticator
from .jsonx import load_json_text, resolve, resolve_list

try:  # urllib3 可选，拿不到就不用它的重试（我们自己管）
    from urllib3.util.retry import Retry
except Exception:  # pragma: no cover
    Retry = None

_LINK_NEXT_RE = re.compile(r'<([^>]+)>\s*;\s*rel="?next"?', re.I)


class SourceError(Exception):
    pass


class HttpSource:
    def __init__(self, src_cfg, runtime_cfg=None, log=None):
        self.cfg = src_cfg or {}
        self.rt = runtime_cfg or {}
        self.log = log or (lambda m: None)
        self.timeout = max(5, int(self.rt.get("timeout") or 30))
        self.retries = max(1, int(self.rt.get("retries") or 3))
        self.retry_backoff = float(self.rt.get("retry_backoff") or 1.5)
        self.interval_ms = int(self.rt.get("interval_ms") or 0)
        self.verify_ssl = bool(self.rt.get("verify_ssl", True))
        self.session = self._make_session()
        # 登录 / OAuth 取 Token 走 session.post，不显式传 verify，这里统一带上 SSL 校验策略
        self.session.verify = self.verify_ssl
        self.auth = Authenticator(self.cfg.get("auth") or {}, self.session, self.log,
                                  self.timeout)
        auth_cfg = self.cfg.get("auth") or {}
        if not auth_cfg.get("base_url"):
            # 登录地址缺省沿用数据源 base_url
            auth_cfg["base_url"] = self.cfg.get("base_url") or ""

    # ---------------------------------------------------------------- 会话
    def _make_session(self):
        s = requests.Session()
        if Retry is not None:
            # 重试由本类控制，便于暂停/停止与被限流时退避
            s.mount("https://", HTTPAdapter(max_retries=Retry(total=0, connect=0, read=0),
                                            pool_connections=4, pool_maxsize=4))
            s.mount("http://", HTTPAdapter(max_retries=Retry(total=0, connect=0, read=0),
                                           pool_connections=4, pool_maxsize=4))
        return s

    def close(self):
        try:
            self.session.close()
        except Exception:
            pass

    # ---------------------------------------------------------------- 配置
    def pag_cfg(self):
        p = dict(self.cfg.get("pagination") or {})
        p.setdefault("style", "none")
        p.setdefault("page_size", int(self.rt.get("page_size") or 200))
        p.setdefault("max_pages", int(self.rt.get("max_pages") or 50))
        p.setdefault("start", 1)
        p.setdefault("offset_start", 0)
        p.setdefault("stop_when_short", True)
        p["page_size"] = max(1, int(p.get("page_size") or 200))
        p["max_pages"] = max(1, int(p.get("max_pages") or 50))
        return p

    def body_type(self):
        bt = (self.cfg.get("body_type") or "").strip().lower()
        if bt:
            return bt
        return "none" if (self.cfg.get("method") or "GET").upper() == "GET" else "form"

    def base_url(self):
        return (self.cfg.get("base_url") or "").rstrip("/")

    def endpoint(self):
        return self.cfg.get("path") or ""

    def full_url(self, override=None):
        if override:
            if override.lower().startswith("http"):
                return override
            return self.base_url() + (override if override.startswith("/") else "/" + override)
        path = self.endpoint()
        if path.lower().startswith("http"):
            return path
        if not path:
            return self.base_url()
        return self.base_url() + (path if path.startswith("/") else "/" + path)

    # ---------------------------------------------------------------- 渲染上下文
    def _ctx(self, state, extra=None):
        p = self.pag_cfg()
        now = datetime.datetime.now()
        last_run = ""
        inc = self.cfg.get("incremental") or {}
        ctx = tpl.base_ctx({
            "page": state.get("page", p.get("start", 1)),
            "offset": state.get("offset", p.get("offset_start", 0)),
            "limit": state.get("limit", p.get("page_size")),
            "page_size": p.get("page_size"),
            "size": p.get("page_size"),
            "cursor": state.get("cursor") or "",
            "last_run": inc.get("last_value") or "",
            "now": now,
            "today": now.replace(hour=0, minute=0, second=0, microsecond=0),
        })
        ctx.update({
            "api_key": (self.cfg.get("auth") or {}).get("api_key") or "",
            "api_secret": (self.cfg.get("auth") or {}).get("api_secret") or "",
            "username": (self.cfg.get("auth") or {}).get("username") or "",
            "password": (self.cfg.get("auth") or {}).get("password") or "",
        })
        if extra:
            ctx.update(extra)
        return ctx

    def _static_params(self, ctx):
        """配置里的固定/可变参数：支持 [{name,value,enabled}] 与 {k:v} 两种写法。"""
        out = {}
        raw = self.cfg.get("params")
        if isinstance(raw, dict):
            for k, v in raw.items():
                val = tpl.render(v, ctx) if isinstance(v, str) else v
                if val not in (None, ""):
                    out[k] = val
            return out
        for item in (raw or []):
            if not isinstance(item, dict):
                continue
            name = (item.get("name") or "").strip()
            if not name or item.get("enabled") is False:
                continue
            val = item.get("value")
            if isinstance(val, str):
                val = tpl.render(val, ctx)
            if val in (None, ""):
                continue
            out[name] = val
        return out

    # ---------------------------------------------------------------- 请求
    def _build(self, state, extra_ctx=None, force_size=None):
        p = self.pag_cfg()
        ctx = self._ctx(state, extra_ctx)
        method = (self.cfg.get("method") or "GET").upper()
        url = self.full_url(state.get("next_url"))
        headers = {}
        for k, v in (self.cfg.get("headers") or {}).items():
            headers[k] = tpl.render(v, ctx) if isinstance(v, str) else v
        headers.setdefault("User-Agent", "ApiSyncTool/2.0")
        headers.setdefault("Accept", "application/json")

        params = self._static_params(ctx)
        raw_text = self.cfg.get("body_raw")
        if self.body_type() == "raw" and isinstance(raw_text, str) and raw_text.strip():
            body = tpl.render(raw_text, ctx)      # 原始文本请求体（界面上填的是 body_raw）
        else:
            body = self.cfg.get("body")
            if isinstance(body, dict):
                body = tpl.render_deep(body, ctx)
            elif isinstance(body, str):
                body = tpl.render(body, ctx)
            else:
                body = {}

        # 翻页参数注入：默认 GET 走 query，其它走 body
        inject = (p.get("inject") or ("query" if method == "GET" else "body")).lower()
        size = force_size or p.get("page_size")
        style = (p.get("style") or "none").lower()
        body_type = self.body_type()
        raw_body = body_type == "raw" and isinstance(body, str)
        raw_injected = []          # [(参数名, 可用的 body_raw 模板变量名)]

        def put(name, value, ctx_names=()):
            nonlocal body
            if not name:
                return
            if raw_body and inject in ("body", "both"):
                # raw 请求体是字符串，不能被 dict 赋值覆盖；必须由 body_raw 模板渲染
                raw_injected.append((name, tuple(ctx_names) or (name,)))
                if inject == "both":
                    params[name] = value
                return
            if inject == "both":
                params[name] = value
                if isinstance(body, dict):
                    body[name] = value
            elif inject == "query":
                params[name] = value
            else:
                if not isinstance(body, dict):
                    body = {}
                body[name] = value

        if style == "page":
            put(p.get("page_param") or "page", state.get("page", p.get("start", 1)), ("page",))
            if p.get("size_param"):
                put(p["size_param"], size, ("size", "page_size", "limit"))
        elif style == "offset":
            put(p.get("offset_param") or "offset",
                state.get("offset", p.get("offset_start", 0)), ("offset",))
            if p.get("limit_param"):
                put(p["limit_param"], size, ("limit", "size", "page_size"))
        elif style in ("cursor", "record_cursor"):
            cur = state.get("cursor")
            if cur not in (None, "") or p.get("inject_first"):
                put(p.get("cursor_param") or "cursor", cur if cur is not None else "", ("cursor",))
        # next_link / link_header / none 不加翻页参数

        if raw_injected:
            src_text = raw_text if isinstance(raw_text, str) else ""
            for name, ctx_names in raw_injected:
                ok = any(re.search(r"\{\s*" + re.escape(v) + r"\s*(?::|\})", src_text)
                         for v in ctx_names)
                if not ok:
                    aliases = " / ".join("{" + v + "}" for v in ctx_names)
                    raise SourceError(
                        f"raw 原始文本请求体不能自动写入翻页参数 {name}；"
                        f"请在 body_raw 中使用模板变量 {aliases}，或把 pagination.inject 改为 query")

        # body 序列化
        body_type = self.body_type()
        data = None
        json_body = None
        files = None
        if method not in ("GET", "HEAD"):
            if body_type == "json":
                json_body = body if isinstance(body, dict) else {}
            elif body_type == "raw":
                data = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
            elif body_type == "form":
                data = body if isinstance(body, dict) else {}
            elif body_type == "multipart":
                files = self._multipart(body)
            elif body_type == "none":
                if isinstance(body, dict) and body:
                    data = body  # 配置了字段却没选类型，按表单发，避免静默丢参
        else:
            # GET 但配置了请求体字段：仍然放进 query，避免签名参数丢失
            if isinstance(body, dict) and body:
                for k, v in body.items():
                    params.setdefault(k, v)

        auth_tuple = None
        self.auth.decorate(headers, params, body, ctx)
        # auth 可能往 body 注入（签名/API Key），重新指向
        if method not in ("GET", "HEAD"):
            if body_type == "json":
                json_body = body if isinstance(body, dict) else {}
            elif body_type in ("form", "none"):
                data = body if isinstance(body, dict) else {}
            elif body_type == "multipart":
                files = self._multipart(body)
            elif body_type == "raw":
                data = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
        else:
            if isinstance(body, dict):
                for k, v in body.items():
                    params.setdefault(k, v)
        auth_tuple = headers.pop("__basic__", None)

        return {
            "method": method, "url": url, "headers": headers, "params": params,
            "data": data, "json": json_body, "files": files,
            "auth": auth_tuple, "ctx": ctx,
        }

    @staticmethod
    def _multipart(body):
        """multipart 表单字段：值统一转字符串，dict/list 转 JSON 文本（对齐开放平台的 list 字段）。"""
        out = {}
        if not isinstance(body, dict):
            return out
        for k, v in body.items():
            if isinstance(v, (dict, list)):
                v = json.dumps(v, ensure_ascii=False)
            elif isinstance(v, bool):
                v = "1" if v else "0"
            elif v is None:
                v = ""
            out[str(k)] = (None, str(v))
        return out

    def _send(self, req, should_stop=None):
        last = None
        for attempt in range(1, self.retries + 1):
            if should_stop and should_stop():
                raise SourceError("已停止")
            try:
                resp = self.session.request(
                    req["method"], req["url"], headers=req["headers"],
                    params=req["params"], data=req["data"], json=req["json"],
                    files=req.get("files"), auth=req["auth"],
                    timeout=self.timeout, verify=self.verify_ssl,
                )
            except requests.RequestException as e:
                last = e
                if attempt < self.retries:
                    wait = min(self.retry_backoff ** attempt, 15)
                    self.log(f"请求异常（第 {attempt}/{self.retries} 次）：{e}，{wait:.1f}s 后重试")
                    self._sleep(wait, should_stop)
                    continue
                raise SourceError(f"请求失败：{e}")
            if resp.status_code == 429 or 500 <= resp.status_code < 600:
                last = SourceError(f"HTTP {resp.status_code}: {resp.text[:200]}")
                if attempt < self.retries:
                    wait = self._retry_after(resp) or min(self.retry_backoff ** attempt, 15)
                    self.log(f"HTTP {resp.status_code}（第 {attempt}/{self.retries} 次），"
                             f"{wait:.1f}s 后重试")
                    self._sleep(wait, should_stop)
                    continue
            return resp
        raise SourceError(f"请求失败：{last}")

    @staticmethod
    def _retry_after(resp):
        try:
            v = resp.headers.get("Retry-After")
            return float(v) if v else None
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _sleep(seconds, should_stop=None):
        end = time.time() + max(0.0, seconds)
        while time.time() < end:
            if should_stop and should_stop():
                raise SourceError("已停止")
            time.sleep(min(0.2, end - time.time()))

    # ---------------------------------------------------------------- 解析
    def parse_response(self, resp):
        text = resp.text or ""
        if not (200 <= resp.status_code < 300):
            raise SourceError(f"HTTP {resp.status_code}：{text[:300]}")
        js = None
        try:
            js = resp.json()
        except ValueError:
            js = load_json_text(text)
        if js is None:
            raise SourceError(f"返回内容不是 JSON：{text[:300]}")
        rc = self.cfg.get("response") or {}
        code_path = (rc.get("code_path") or "").strip()
        if code_path:
            code = resolve(js, code_path)
            success = rc.get("success_values")
            if success is None:
                success = [0, "0", 1, "1", 200, "200", "success", True]
            allowed = {str(x).lower() for x in (success or [])}
            if code is not None and str(code).lower() not in allowed:
                msg = resolve(js, rc.get("message_path") or "") if rc.get("message_path") else None
                raise SourceError(f"接口返回失败：code={code} {msg or ''}".strip())
        records = resolve_list(js, self.cfg.get("records_path") or "")
        total = None
        if rc.get("total_path"):
            try:
                total = int(resolve(js, rc["total_path"]) or 0) or None
            except (TypeError, ValueError):
                total = None
        meta = {
            "records": records, "total": total, "raw": js, "status": resp.status_code,
            "elapsed": getattr(resp, "elapsed", None),
            "headers": dict(resp.headers),
        }
        p = self.pag_cfg()
        style = (p.get("style") or "none").lower()
        if style == "cursor" and p.get("cursor_path"):
            meta["cursor"] = resolve(js, p["cursor_path"])
        if style == "next_link" and p.get("next_link_path"):
            meta["next_url"] = resolve(js, p["next_link_path"])
        if style == "link_header":
            m = _LINK_NEXT_RE.search(resp.headers.get("Link") or "")
            if m:
                meta["next_url"] = m.group(1)
        return meta

    # ---------------------------------------------------------------- 翻页
    def iter_pages(self, should_stop=None, on_page=None, max_records=None):
        p = self.pag_cfg()
        style = (p.get("style") or "none").lower()
        state = {
            "page": int(p.get("start") or 1),
            "offset": int(p.get("offset_start") or 0),
            "cursor": p.get("initial_cursor") or "",
            "next_url": None,
        }
        seen_cursors = set()
        seen_links = set()
        pages = 0
        got = 0
        total = None
        strict_total = bool(p.get("strict_total"))

        def check_total():
            if strict_total and total and got < total:
                raise SourceError(f"分页提前结束：已取 {got} 条，接口声明共 {total} 条")

        while pages < int(p.get("max_pages") or 50):
            if should_stop and should_stop():
                return
            req = self._build(state)
            t0 = time.time()
            resp = self._send(req, should_stop)
            meta = self.parse_response(resp)
            records = meta.get("records") or []
            pages += 1
            got += len(records)
            if meta.get("total"):
                total = meta["total"]
            meta.update({"page": pages, "state_page": state.get("page"),
                         "state_offset": state.get("offset"),
                         "took": round(time.time() - t0, 2), "url": req["url"],
                         "params": req["params"], "count": len(records)})
            if on_page:
                try:
                    on_page(pages, len(records), total)
                except TypeError:
                    on_page(pages, len(records))
            yield records, meta

            if style == "none":
                break
            if not records:
                break
            if max_records and got >= max_records:
                return
            if p.get("stop_when_short", True) and len(records) < int(p.get("page_size") or 1):
                break
            if style == "page":
                state["page"] = int(state.get("page") or 1) + 1
            elif style == "offset":
                step = len(records) or int(p.get("page_size") or 1)
                state["offset"] = int(state.get("offset") or 0) + step
            elif style == "cursor":
                cur = meta.get("cursor")
                if cur in (None, ""):
                    break
                key = str(cur)
                if key in seen_cursors:
                    self.log("游标未变化，已停止翻页（避免死循环）")
                    break
                seen_cursors.add(key)
                state["cursor"] = cur
            elif style == "next_link":
                nxt = meta.get("next_url")
                if not nxt or str(nxt) in seen_links:
                    break
                seen_links.add(str(nxt))
                state["next_url"] = str(nxt)
            elif style == "link_header":
                nxt = meta.get("next_url")
                if not nxt or str(nxt) in seen_links:
                    break
                seen_links.add(str(nxt))
                state["next_url"] = str(nxt)
            elif style == "record_cursor":
                field = p.get("cursor_field") or ""
                if not field:
                    break
                vals = [r.get(field) for r in records if isinstance(r, dict)]
                vals = [v for v in vals if v not in (None, "")]
                if not vals:
                    break
                agg = (p.get("cursor_agg") or "max").lower()
                try:
                    new = max(vals) if agg == "max" else min(vals)
                except TypeError:
                    new = max(map(str, vals)) if agg == "max" else min(map(str, vals))
                if str(new) == str(state.get("cursor")):
                    self.log("记录游标未推进，已停止翻页")
                    break
                state["cursor"] = new
            else:
                break
            if int(p.get("max_pages") or 50) <= pages:
                self.log(f"已达最大页数 {p.get('max_pages')}，停止翻页")
            if self.interval_ms:
                self._sleep(self.interval_ms / 1000.0, should_stop)
        check_total()

    # ---------------------------------------------------------------- 测试
    def test(self):
        """发一次最小请求，确认地址、鉴权、响应结构都对得上。"""
        p = self.pag_cfg()
        t0 = time.time()
        try:
            req = self._build({"page": p.get("start") or 1,
                               "offset": p.get("offset_start") or 0,
                               "cursor": p.get("initial_cursor") or ""},
                              force_size=1)
            resp = self._send(req)
            meta = self.parse_response(resp)
            elapsed = round(time.time() - t0, 2)
            recs = meta.get("records") or []
            sample = recs[0] if recs and isinstance(recs[0], dict) else None
            return {
                "ok": True, "url": req["url"], "status": meta.get("status"),
                "elapsed": elapsed, "count": len(recs), "total": meta.get("total"),
                "keys": list(sample.keys())[:30] if sample else [],
                "params": req["params"], "raw_head": json.dumps(
                    meta.get("raw"), ensure_ascii=False)[:600],
            }
        except (SourceError, AuthError) as e:
            return {"ok": False, "elapsed": round(time.time() - t0, 2), "error": str(e)}
        except Exception as e:  # 配置写错时也要给出可读提示
            return {"ok": False, "elapsed": round(time.time() - t0, 2),
                    "error": f"{type(e).__name__}: {e}"}

    def preview(self, max_records=20):
        """取第一页若干条，供「字段自动识别」和界面预览用。"""
        p = self.pag_cfg()
        limit = max(1, min(int(max_records or 20), 200))
        out = {"ok": False, "records": [], "total": None, "url": "", "error": ""}
        try:
            req = self._build({"page": p.get("start") or 1,
                               "offset": p.get("offset_start") or 0,
                               "cursor": p.get("initial_cursor") or ""},
                              force_size=limit)
            out["url"] = req["url"]
            resp = self._send(req)
            meta = self.parse_response(resp)
            recs = (meta.get("records") or [])[:limit]
            out.update({"ok": True, "records": recs, "total": meta.get("total"),
                        "keys": list(recs[0].keys()) if recs and isinstance(recs[0], dict) else []})
            return out
        except (SourceError, AuthError) as e:
            out["error"] = str(e)
            return out
        except Exception as e:
            out["error"] = f"{type(e).__name__}: {e}"
            return out
