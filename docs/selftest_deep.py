# -*- coding: utf-8 -*-
"""v2.2 深度自测：HTTP 协议/鉴权/分页边界 + 本地 SQL Server / MySQL / Oracle / SQLite 真库。

    python docs/selftest_deep.py

覆盖此前未测到的风险点：
  P1 params 对象写法、raw 原始请求体分页、strict_total、全部分页风格与鉴权方式
  P2 HTTP 2xx、重试、业务失败码、非 JSON、数组通配路径
  M1 类型推断（date/float）、方言列名长度冲突、自动列转换告警
  D1 四库真实写入：大整数/浮点/日期/特殊字符 逐值保真 + 二轮幂等
  D2 流式自动建列：第 200 条之后才出现的新字段；upsert 自动补列；append/refresh 中止回滚；buffer_all 重跑
  D3 超大批次 upsert（SQL Server 2400 / Oracle 1300 / MySQL 1300）：主键查询分块，不重复不丢
  D4 SQL Server：窄表单条 INSERT 超过 1000 行上限、多主键超 2100 参数 upsert
  S1 调度器修改间隔后重算下次运行时间
  C1 命令行 --check/--test/--preview/--db-test/--run/--set-kv/失败退出码
"""
import base64
import datetime
import hashlib
import hmac
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app import template as tpl  # noqa: E402
from app.config import from_dict, validate  # noqa: E402
from app.mapping import Mapper, infer_kind  # noqa: E402
from app.scheduler import Scheduler  # noqa: E402
from app.source import AuthError, HttpSource, SourceError  # noqa: E402
from app.sync import SyncEngine  # noqa: E402
from app.dbs import DbError, make_adapter  # noqa: E402
from selftest_stress import Checker, free_port  # noqa: E402


class DeepChecker(Checker):
    def __call__(self, name, cond, detail=None):
        print(("  [通过] " if cond else "  [失败] ") + name)
        if not cond and detail is not None:
            text = str(detail)
            print("    详情：" + text[:1800])
        self.res.append(bool(cond))

MSSQL = {
    "type": "SQL Server", "host": "localhost", "port": "1433",
    "database": "SX_API_TEST", "user": "sxapi", "password": os.environ.get("SYNC_TEST_PASSWORD", "YourPassword"),
    "charset": "", "tds_version": "",
}
MYSQL = {
    "type": "MySQL", "host": "127.0.0.1", "port": "3306",
    "database": "sxapi_test", "user": "sxapi", "password": os.environ.get("SYNC_TEST_PASSWORD", "YourPassword"),
    "charset": "utf8mb4", "timeout": 60,
}
ORACLE = {
    "type": "Oracle", "host": "127.0.0.1", "port": "1521", "service": "FREEPDB1.localdomain",
    "database": "", "user": "SXAPI", "password": os.environ.get("SYNC_TEST_PASSWORD", "YourPassword"), "oracle_client": "",
}
TABLES = ["ST_DEEP_FID", "ST_DEEP_LATE", "ST_DEEP_LATEA", "ST_DEEP_BULK",
          "ST_DEEP_MULTI", "ST_DEEP_ONE", "ST_DEEP_REF", "ST_CLI", "ST_CLI_ALT"]

R_LATE = 230
LATE_START = 215
LATE_NESTED_START = 220
FLOAT_ROWS = [
    {"id": 1, "flt": 123.456789012345, "big": 9223372036854775807,
     "day": "2026-01-02", "dt": "2026-01-02 03:04:05",
     "txt": "中文 😀 𠮷 ' \" \\ \n第二行"},
    {"id": 2, "flt": -0.000123456789, "big": -9223372036854775807,
     "day": "2026-12-31", "dt": "2026-12-31 23:59:59", "txt": "正常值"},
]


class DeepHandler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj, code=200, headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _raw(self, data, code=200, headers=None):
        if isinstance(data, str):
            data = data.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _record(self, raw):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query, keep_blank_values=True).items()}
        info = {"method": self.command, "path": u.path, "query": q,
                "headers": {k: v for k, v in self.headers.items()}, "raw": raw}
        self.server.state.setdefault("requests", []).append(info)
        return u, q, info

    def _parse(self, raw):
        ctype = (self.headers.get("Content-Type") or "").lower()
        if "json" in ctype:
            try:
                return json.loads(raw) if raw else {}
            except ValueError:
                return {}
        if "x-www-form-urlencoded" in ctype:
            return {k: v[0] for k, v in parse_qs(raw).items()}
        return {}

    def do_GET(self):
        u, q, _info = self._record("")
        p = u.path.rstrip("/")
        st = self.server.state
        if p == "/api/params":
            return self._json({"data": {"list": [{"q": json.dumps(q, ensure_ascii=False)}],
                                        "total": 1}})
        if p == "/api/strict":
            mode = st.get("strict_mode", "empty_early")
            if mode == "var_pages":
                pages = {1: [1, 2], 2: [3], 3: [4, 5]}
            elif mode == "max_pages":
                pages = {1: [1, 2], 2: [3, 4], 3: [5]}
            else:
                pages = {1: [1, 2]}
            if mode == "cursor_end":
                cur = q.get("cursor") or ""
                if not cur:
                    return self._json({"data": {"list": [{"id": 1}, {"id": 2}],
                                                "next_cursor": "c2", "total": 5}})
                return self._json({"data": {"list": [{"id": 3}, {"id": 4}],
                                            "next_cursor": None, "total": 5}})
            page = int(q.get("page") or 1)
            ids = pages.get(page, [])
            return self._json({"data": {"list": [{"id": i} for i in ids], "total": 5}})
        if p == "/api/cursor":
            cur = q.get("cursor") or ""
            table = {"": ([1, 2], "c2"), "c2": ([3, 4], "c3"), "c3": ([5], None)}
            ids, nxt = table.get(cur, ([], None))
            return self._json({"data": {"list": [{"id": i} for i in ids],
                                        "next_cursor": nxt, "total": 5}})
        if p == "/api/recordcursor":
            after = q.get("after") or ""
            ids = [i for i in range(1, 6) if not after or i > int(after)][:2]
            return self._json({"data": {"list": [{"id": i, "seq": i} for i in ids], "total": 5}})
        if p == "/api/linkheader":
            page = int(q.get("p") or 1)
            pages = {1: [1, 2], 2: [3, 4], 3: [5]}
            hdr = {"Link": f'</api/linkheader?p={page + 1}>; rel="next"'} if page < 3 else {}
            return self._json({"data": {"list": [{"id": i} for i in pages.get(page, [])],
                                        "total": 5}}, headers=hdr)
        if p == "/api/next":
            cur = q.get("cursor") or ""
            table = {"": ([1, 2], "/api/next?cursor=p2"), "p2": ([3, 4], "/api/next?cursor=p3"),
                     "p3": ([5], None)}
            ids, nxt = table.get(cur, ([], None))
            return self._json({"data": {"list": [{"id": i} for i in ids], "next": nxt, "total": 5}})
        if p == "/api/headers":
            if self.headers.get("X-API-Key") != "key-abc":
                return self._json({"error": "bad key"}, 401)
            return self._json({"data": {"list": [{"id": 1}], "total": 1}})
        if p == "/api/basic":
            want = "Basic " + base64.b64encode(b"u:p").decode()
            if self.headers.get("Authorization") != want:
                return self._json({"error": "bad basic"}, 401)
            return self._json({"data": {"list": [{"id": 1}], "total": 1}})
        if p == "/api/login_only_token":
            if self.headers.get("Authorization") != "tok-login":
                return self._json({"error": "need raw token, got %r" % self.headers.get("Authorization")}, 401)
            page = int(q.get("page") or 1)
            ids = [1] if page == 1 else [2] if page == 2 else []
            return self._json({"data": {"list": [{"id": i} for i in ids], "total": 2}})
        if p == "/api/oauth/data_raw":
            tok = st.get("last_oauth")
            if self.headers.get("Authorization") != tok:
                return self._json({"error": "need raw oauth token"}, 401)
            return self._json({"data": {"list": [{"id": 1}], "total": 1}})
        if p == "/api/retry":
            st["retry_attempts"] = st.get("retry_attempts", 0) + 1
            if st["retry_attempts"] < 3:
                return self._json({"error": "busy"}, 503, headers={"Retry-After": "0"})
            return self._json({"data": {"list": [{"id": 1}], "total": 1}})
        if p == "/api/retry429":
            st["retry429_attempts"] = st.get("retry429_attempts", 0) + 1
            return self._json({"error": "too many"}, 429, headers={"Retry-After": "0"})
        if p == "/api/codefail":
            return self._json({"code": 500, "msg": "业务失败", "data": []})
        if p == "/api/wild":
            return self._json({"data": [{"id": 1}, {"id": 2}]})
        if p == "/api/201":
            return self._json({"data": {"list": [{"id": 201}], "total": 1}}, code=201)
        if p == "/api/nonjson":
            return self._raw("<html>not json</html>", headers={"Content-Type": "text/html"})
        if p == "/api/method":
            return self._json({"data": {"list": [{"method": self.command,
                                                  "bq": q.get("bq", ""), "val": ""}]}})
        if p == "/api/late":
            off = int(q.get("offset") or 0)
            lim = int(q.get("limit") or 100)
            rows = []
            for i in range(1, R_LATE + 1):
                r = {"id": i, "base": f"b{i:03d}"}
                if i >= LATE_START:
                    r["late_field"] = f"L{i}"
                if i >= LATE_NESTED_START:
                    r["late_nested"] = {"v": i}
                rows.append(r)
            return self._json({"data": {"list": rows[off:off + lim], "total": R_LATE}})
        if p == "/api/float":
            return self._json({"data": {"list": FLOAT_ROWS, "total": len(FLOAT_ROWS)}})
        if p == "/api/bulk":
            n = int(q.get("n") or 300)
            ver = int(q.get("ver") or 1)
            rows = [{"id": i, "sub": i % 2, "val": i + ver * 100, "label": f"V{ver}-{i:04d}"}
                    for i in range(1, n + 1)]
            return self._json({"data": {"list": rows, "total": n}})
        if p == "/api/onecol":
            n = int(q.get("n") or 1500)
            return self._json({"data": {"list": [{"id": i} for i in range(1, n + 1)],
                                        "total": n}})
        return self._json({"error": "not found: " + p}, 404)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n).decode("utf-8", "replace")
        u, q, _info = self._record(raw)
        p = u.path.rstrip("/")
        st = self.server.state
        if p == "/api/rawpage":
            payload = self._parse(raw)
            if payload.get("q") != "x":
                return self._json({"error": "missing q=x", "got": payload}, 400)
            page = int(payload.get("page") or 1)
            size = int(payload.get("size") or 2)
            ids = [i for i in range(1, 6)][(page - 1) * size: page * size]
            return self._json({"items": [{"id": i} for i in ids], "total": 5})
        if p == "/api/login":
            data = self._parse(raw)
            if data.get("username") != "u" or data.get("password") != "p":
                return self._json({"error": "bad login"}, 401)
            st["login_count"] = st.get("login_count", 0) + 1
            return self._json({"data": {"token": "tok-login", "expires_in": 3600}})
        if p == "/api/oauth/token":
            data = {k: v[0] for k, v in parse_qs(raw).items()}
            ok = (data.get("grant_type") == "client_credentials" and data.get("client_id") == "cid"
                  and data.get("client_secret") == "sec" and data.get("scope") == "read"
                  and data.get("x") == "1")
            if not ok:
                return self._json({"error": "bad oauth request", "got": data}, 400)
            st["oauth_count"] = st.get("oauth_count", 0) + 1
            n_tok = st.get("oauth_n", 0) + 1
            st["oauth_n"] = n_tok
            tok = f"tok-oauth-{n_tok}"
            st["last_oauth"] = tok
            return self._json({"access_token": tok, "expires_in": st.get("oauth_expires", 3600)})
        if p == "/api/sign":
            data = self._parse(raw)
            ts = self.headers.get("ts") or ""
            ps = tpl.params_sorted(q)
            bs = tpl.params_sorted(data)
            text = f"ak-1|{ts}|{ps}|{bs}|sk"
            want = base64.b64encode(hmac.new(b"sk", text.encode("utf-8"), hashlib.sha256).digest()).decode()
            if (self.headers.get("X-Key") != "ak-1" or self.headers.get("X-Sign") != want
                    or not ts.isdigit()):
                return self._json({"error": "bad sign", "want": want,
                                   "got": self.headers.get("X-Sign"), "text": text}, 401)
            st["sign_ok"] = st.get("sign_ok", 0) + 1
            page = int(data.get("page") or q.get("p") or 1)
            size = int(data.get("size") or q.get("size") or 2)
            ids = [i for i in range(1, 6)][(page - 1) * size: page * size]
            return self._json({"data": {"list": [{"id": i} for i in ids], "total": 5}})
        if p == "/api/multipart":
            ok = ('name="a"' in raw and 'name="obj"' in raw and '{"k": 2}' in raw
                  and 'name="flag"' in raw and 'multipart/form-data' in self.headers.get("Content-Type", ""))
            st["multipart_ok"] = ok
            if not ok:
                return self._json({"error": "bad multipart"}, 400)
            return self._json({"data": [{"m": 1}]})
        if p in ("/api/method", "/api/put", "/api/patch"):
            return self._json({"data": {"list": [{"method": self.command, "bq": q.get("bq", ""),
                                                  "val": self._parse(raw).get("val", "")}]}})
        return self._json({"error": "not found: " + p}, 404)

    def do_PUT(self):
        self.do_POST()

    def do_PATCH(self):
        self.do_POST()


# ---------------------------------------------------------------- 工具
def mk_src(base, path, **kw):
    src = {"base_url": base, "method": "GET", "path": path, "records_path": "data.list",
           "response": {"total_path": "data.total"}, "auth": {"type": "none"}}
    src.update(kw)
    return from_dict({"source": src})["source"]


def mk_cfg(src, target, db, runtime=None, transform=None):
    return from_dict({
        "name": "deep-test",
        "source": src,
        "transform": transform or {"flatten": True},
        "target": target,
        "db": db,
        "runtime": runtime or {"timeout": 15, "retries": 2, "retry_backoff": 0.1},
    })


def run_engine(cfg, logs=None):
    logs = logs if logs is not None else []
    eng = SyncEngine(cfg, log=logs.append)
    st = eng.run_once()
    return st, logs


def fresh(ad):
    """测试用适配器在别的连接执行 DDL 后重连，避免 MySQL REPEATABLE READ 元数据缓存误报 1412。"""
    try:
        ad.close()
    except Exception:
        pass
    ad.connect()


def run_sync(ad, cfg, logs=None):
    """先把测试校验连接关掉释放 MySQL 元数据锁，避免阻塞同步引擎的 ALTER TABLE。"""
    fresh(ad)
    return run_engine(cfg, logs)


def drop_table(ad, name):
    try:
        ad.execute(f"DROP TABLE {ad.quote_table(name)}")
        ad.commit()
    except Exception:
        try:
            ad.rollback()
        except Exception:
            pass


def preview_src(base, path, **kw):
    src = HttpSource(mk_src(base, path, **kw), {"timeout": 10, "retries": 2, "retry_backoff": 0.1})
    try:
        return src.preview(5)
    finally:
        src.close()


def test_src(base, path, **kw):
    src = HttpSource(mk_src(base, path, **kw), {"timeout": 10, "retries": 2, "retry_backoff": 0.1})
    try:
        return src.test()
    finally:
        src.close()


def iter_ids(base, path, pagination, **kw):
    src = HttpSource(mk_src(base, path, pagination=pagination, **kw),
                     {"timeout": 10, "retries": 2, "retry_backoff": 0.1})
    ids = []
    try:
        for recs, _meta in src.iter_pages():
            ids.extend(r.get("id") for r in recs if isinstance(r, dict))
        return ids, None
    except Exception as e:  # noqa: BLE001
        return ids, e
    finally:
        src.close()


def db_configs(tmp):
    return [
        ("SQLite", {"type": "SQLite", "sqlite_path": os.path.join(tmp, "deep.db")}),
        ("SQL Server", MSSQL),
        ("MySQL", MYSQL),
        ("Oracle", ORACLE),
    ]


# ---------------------------------------------------------------- P：协议/鉴权/分页
def test_protocol(ck, base, srv):
    print("\n== P1 params 对象写法 / raw 原始请求体分页 / strict_total")
    cfg = from_dict({"source": {
        "base_url": base, "path": "/api/params", "params": {"fixed": "x", "tpl": "{page}"},
        "records_path": "data.list", "pagination": {"style": "none"}}})
    norm = cfg["source"]["params"]
    ck("P1 params 对象写法经规范化后未丢失", isinstance(norm, list) and len(norm) == 2
       and {p["name"] for p in norm} == {"fixed", "tpl"})
    out = preview_src(base, "/api/params", params={"fixed": "x", "tpl": "{page}"},
                      pagination={"style": "none"})
    got_q = json.loads(out["records"][0]["q"]) if out.get("ok") and out.get("records") else {}
    ck("P1 params 对象写法的值实际发送到 query（含模板）",
       out.get("ok") and got_q.get("fixed") == "x" and got_q.get("tpl") == "1")

    raw_body = '{"q":"x","page":{page},"size":{size}}'
    raw_pag = {"style": "page", "inject": "body", "page_param": "page", "size_param": "size",
               "start": 1, "page_size": 2, "max_pages": 10, "stop_when_short": True}
    ids, err = iter_ids(base, "/api/rawpage", raw_pag, method="POST", body_type="raw",
                        headers={"Content-Type": "application/json"}, body_raw=raw_body,
                        records_path="items", response={"total_path": "total"})
    ck("P1 raw 原始请求体用 {page}/{size} 模板分页取全 5 条",
       err is None and ids == [1, 2, 3, 4, 5], detail=(ids, err))

    bad = test_src(base, "/api/rawpage", method="POST", body_type="raw", body_raw='{"q":"x"}',
                   records_path="items", pagination={"style": "page", "inject": "body",
                                                      "page_param": "page"})
    ck("P1 raw 请求体无翻页模板时给出明确错误而不是悄悄覆盖 body",
       (not bad.get("ok")) and "body_raw" in bad.get("error", "")
       and "TypeError" not in bad.get("error", ""), detail=bad.get("error"))

    bad_auth = test_src(base, "/api/rawpage", method="POST", body_type="raw",
                        body_raw='{"q":"x","page":1,"size":2}', records_path="items",
                        auth={"type": "api_key", "api_key": "k", "key_in": "body"})
    ck("P1 raw 请求体配 key_in=body 给出清晰鉴权错误（非 TypeError）",
       (not bad_auth.get("ok")) and "请求体不是键值对象" in bad_auth.get("error", ""),
       detail=bad_auth.get("error"))

    strict_pag = {"style": "page", "inject": "query", "page_param": "page",
                  "size_param": "size", "page_size": 2, "max_pages": 10,
                  "stop_when_short": True, "strict_total": True}
    srv.state["strict_mode"] = "empty_early"
    ids, err = iter_ids(base, "/api/strict", strict_pag)
    ck("P1 strict_total：第 2 页提前为空（已取 2/总数 5）报错",
       isinstance(err, SourceError) and "分页提前结束" in str(err), detail=(ids, err))

    ids, err = iter_ids(base, "/api/strict", dict(strict_pag, strict_total=False))
    ck("P1 strict_total=false：同样场景正常结束于空页", err is None and ids == [1, 2],
       detail=(ids, err))

    srv.state["strict_mode"] = "var_pages"
    ids, err = iter_ids(base, "/api/strict", dict(strict_pag, stop_when_short=False))
    ck("P1 strict_total + stop_when_short=false：页大小不齐但总数取全不误报",
       err is None and ids == [1, 2, 3, 4, 5], detail=(ids, err))

    srv.state["strict_mode"] = "max_pages"
    ids, err = iter_ids(base, "/api/strict", dict(strict_pag, max_pages=2))
    ck("P1 strict_total：达到 max_pages 但少于总数（4/5）报错",
       isinstance(err, SourceError) and "分页提前结束" in str(err), detail=(ids, err))

    srv.state["strict_mode"] = "cursor_end"
    ids, err = iter_ids(base, "/api/strict", {
        "style": "cursor", "inject": "query", "cursor_param": "cursor",
        "cursor_path": "data.next_cursor", "page_size": 2, "max_pages": 10,
        "strict_total": True})
    ck("P1 strict_total：游标耗尽但少于总数（4/5）报错",
       isinstance(err, SourceError) and "分页提前结束" in str(err), detail=(ids, err))

    print("\n== P1 分页风格：cursor / record_cursor / link_header / next_link")
    ids, err = iter_ids(base, "/api/cursor", {
        "style": "cursor", "inject": "query", "cursor_param": "cursor",
        "cursor_path": "data.next_cursor", "page_size": 2, "max_pages": 10})
    reqs = [r for r in srv.state["requests"] if r["path"] == "/api/cursor"]
    curs = [r["query"].get("cursor") for r in reqs]
    ck("P1 cursor 游标翻页取全 5 条且首请求不传游标",
       err is None and ids == [1, 2, 3, 4, 5] and curs == [None, "c2", "c3"],
       detail=(ids, err, curs))

    srv.state["requests"] = []
    ids, err = iter_ids(base, "/api/recordcursor", {
        "style": "record_cursor", "inject": "query", "cursor_param": "after",
        "cursor_field": "seq", "cursor_agg": "max", "page_size": 2, "max_pages": 10})
    reqs = [r for r in srv.state["requests"] if r["path"] == "/api/recordcursor"]
    afters = [r["query"].get("after") for r in reqs]
    ck("P1 record_cursor 按记录字段 max 推进取全 5 条",
       err is None and ids == [1, 2, 3, 4, 5] and afters == [None, "2", "4"],
       detail=(ids, err, afters))

    ids, err = iter_ids(base, "/api/linkheader", {
        "style": "link_header", "page_size": 2, "max_pages": 10})
    ck("P1 link_header 解析相对 URL 的 Link 头取全 5 条",
       err is None and ids == [1, 2, 3, 4, 5], detail=(ids, err))

    ids, err = iter_ids(base, "/api/next", {
        "style": "next_link", "next_link_path": "data.next", "page_size": 2, "max_pages": 10})
    ck("P1 next_link 相对路径下一页取全 5 条", err is None and ids == [1, 2, 3, 4, 5],
       detail=(ids, err))

    print("\n== P1 鉴权：Basic / API Key / login_token / OAuth2 / HMAC 签名")
    out = preview_src(base, "/api/basic", auth={"type": "basic", "username": "u", "password": "p"})
    ck("P1 basic 鉴权成功", out.get("ok") and out["records"][0]["id"] == 1, detail=out.get("error"))
    out = preview_src(base, "/api/headers", auth={"type": "api_key", "api_key": "key-abc",
                                                  "key_name": "X-API-Key", "key_in": "header"})
    ck("P1 api_key 放 header 成功", out.get("ok") and out["records"][0]["id"] == 1, detail=out.get("error"))

    srv.state["login_count"] = 0
    cfg_auth = mk_src(base, "/api/login_only_token", method="GET",
                      pagination={"style": "page", "inject": "query", "page_param": "page",
                                  "size_param": "size", "page_size": 1, "max_pages": 5},
                      auth={"type": "login_token", "username": "u", "password": "p",
                            "login_path": "/api/login", "token_path": "data.token",
                            "token_expire_seconds": 3600, "token_prefix": ""})
    src = HttpSource(cfg_auth, {"timeout": 10})
    ids = []
    err = None
    try:
        for recs, _m in src.iter_pages():
            ids.extend(r["id"] for r in recs)
    except Exception as e:  # noqa: BLE001
        err = e
    finally:
        src.close()
    ck("P1 login_token：token_prefix 为空时发原始 Token，且两页只登录一次",
       err is None and ids == [1, 2] and srv.state["login_count"] == 1,
       detail=(ids, err, srv.state["login_count"]))

    cfg_full = from_dict({
        "source": {"base_url": base, "path": "/api/login_only_token", "records_path": "data.list",
                   "auth": {"type": "login_token", "username": "u", "password": "p",
                            "login_base_url": f"{base}/api/login", "login_path": "",
                            "token_path": "data.token", "token_prefix": ""}},
        "target": {"table": "T", "auto_create": True, "auto_columns": True},
        "db": {"type": "SQLite", "sqlite_path": os.path.join(tempfile.gettempdir(), "deep_v.db")},
    })
    errs = [m for lv, m in validate(cfg_full) if lv == "error"]
    out = preview_src(base, "/api/login_only_token", auth={
        "type": "login_token", "username": "u", "password": "p",
        "login_base_url": f"{base}/api/login", "login_path": "",
        "token_path": "data.token", "token_prefix": ""})
    ck("P1 login_token：login_base_url 填完整登录 URL、login_path 留空可校验可通过并登录",
       not errs and out.get("ok") and out["records"][0]["id"] == 1, detail=(errs, out.get("error")))

    srv.state["oauth_count"] = 0
    srv.state["oauth_expires"] = 3600
    srv.state["oauth_n"] = 0
    out = preview_src(base, "/api/oauth/data_raw", auth={
        "type": "oauth2", "token_url": f"{base}/api/oauth/token", "client_id": "cid",
        "client_secret": "sec", "scope": "read", "oauth_extras": {"x": "1"}, "token_prefix": ""})
    ck("P1 OAuth2：传 grant_type/scope/extras，token_prefix 为空时发原始 Token",
       out.get("ok") and out["records"][0]["id"] == 1 and srv.state["oauth_count"] == 1,
       detail=(out.get("error"), srv.state["oauth_count"]))

    srv.state["oauth_expires"] = 1
    srv.state["oauth_count"] = 0
    srv.state["oauth_n"] = 0
    hsrc = HttpSource(mk_src(base, "/api/oauth/data_raw", auth={
        "type": "oauth2", "token_url": f"{base}/api/oauth/token", "client_id": "cid",
        "client_secret": "sec", "scope": "read", "oauth_extras": {"x": "1"},
        "token_prefix": ""}), {"timeout": 10})
    try:
        t1 = hsrc.auth._oauth_token({})
        time.sleep(1.05)
        t2 = hsrc.auth._oauth_token({})
    finally:
        hsrc.close()
    ck("P1 OAuth2：expires_in=1 秒的短 Token 过期后会重新获取（不再缓存 60 秒）",
       t1 != t2 and srv.state["oauth_count"] == 2, detail=(t1, t2, srv.state["oauth_count"]))

    srv.state["sign_ok"] = 0
    sign_pag = {"style": "page", "inject": "query", "page_param": "p", "size_param": "size",
                "start": 1, "page_size": 2, "max_pages": 10, "stop_when_short": True}
    src_sign = mk_src(
        base, "/api/sign", method="POST", body_type="json",
        headers={"Content-Type": "application/json"},
        params=[{"name": "q", "value": "b", "enabled": True}],
        body={"filter": "a"}, records_path="data.list",
        response={"total_path": "data.total"}, pagination=sign_pag,
        auth={"type": "sign", "api_key": "ak-1", "api_secret": "sk",
              "sign_algo": "hmac_sha256", "sign_encode": "base64",
              "sign_template": "{api_key}|{timestamp}|{params_sorted}|{body_sorted}|{api_secret}",
              "sign_name": "X-Sign", "sign_in": "header",
              "timestamp_name": "ts", "timestamp_in": "header", "timestamp_unit": "s",
              "extra_fields": {"X-Key": "{api_key}"}, "extra_in": "header"})
    s2 = HttpSource(src_sign, {"timeout": 10})
    ids = []
    err = None
    try:
        for recs, _m in s2.iter_pages():
            ids.extend(r["id"] for r in recs)
    except Exception as e:  # noqa: BLE001
        err = e
    finally:
        s2.close()
    ck("P1 签名：HMAC-SHA256 + Base64 + params_sorted/body_sorted + header 注入，3 页均通过校验",
       err is None and ids == [1, 2, 3, 4, 5] and srv.state["sign_ok"] == 3,
       detail=(ids, err, srv.state["sign_ok"]))

    print("\n== P2 请求体/方法/响应/重试")
    out = preview_src(base, "/api/multipart", method="POST", body_type="multipart",
                      body={"a": 1, "obj": {"k": 2}, "flag": True}, records_path="data")
    ck("P2 multipart：布尔转 1、嵌套对象转 JSON 文本", out.get("ok") and srv.state.get("multipart_ok"),
       detail=(out.get("error"), srv.state.get("multipart_ok")))
    out = preview_src(base, "/api/put", method="PUT", body_type="form",
                      body={"val": "putv"}, records_path="data.list")
    ck("P2 PUT + form 请求体", out.get("ok") and out["records"][0]["method"] == "PUT"
       and out["records"][0]["val"] == "putv", detail=out.get("error"))
    out = preview_src(base, "/api/patch", method="PATCH", body_type="json",
                      body={"val": "patchv"}, records_path="data.list")
    ck("P2 PATCH + JSON 请求体", out.get("ok") and out["records"][0]["method"] == "PATCH"
       and out["records"][0]["val"] == "patchv", detail=out.get("error"))
    out = preview_src(base, "/api/method", method="GET", body={"bq": "hello"},
                      records_path="data.list")
    ck("P2 GET 配置了 body 字段时自动并入 query（不丢参数）",
       out.get("ok") and out["records"][0]["bq"] == "hello", detail=out.get("error"))

    srv.state["retry_attempts"] = 0
    src = HttpSource(mk_src(base, "/api/retry"), {"timeout": 10, "retries": 3, "retry_backoff": 0.05})
    out = src.preview(5)
    src.close()
    ck("P2 503 重试两次后第三次成功", out.get("ok") and srv.state["retry_attempts"] == 3,
       detail=(out.get("error"), srv.state["retry_attempts"]))

    srv.state["retry429_attempts"] = 0
    src = HttpSource(mk_src(base, "/api/retry429"), {"timeout": 10, "retries": 2, "retry_backoff": 0.05})
    out = src.test()
    src.close()
    ck("P2 429 重试到上限后明确失败（尝试 2 次）",
       (not out.get("ok")) and srv.state["retry429_attempts"] == 2 and "429" in out.get("error", ""),
       detail=(out.get("error"), srv.state["retry429_attempts"]))

    out = preview_src(base, "/api/codefail", response={"code_path": "code", "success_values": [0],
                                                        "message_path": "msg"})
    ck("P2 业务失败码带出 message_path 的错误信息",
       (not out.get("ok")) and "业务失败" in out.get("error", ""), detail=out.get("error"))
    out = preview_src(base, "/api/201", records_path="data.list")
    ck("P2 HTTP 201 等 2xx 正常解析", out.get("ok") and out["records"][0]["id"] == 201,
       detail=out.get("error"))
    out = preview_src(base, "/api/nonjson")
    ck("P2 非 JSON 响应给出明确报错", (not out.get("ok")) and "不是 JSON" in out.get("error", ""),
       detail=out.get("error"))
    out = preview_src(base, "/api/wild", records_path="data[*]")
    ck("P2 records_path 数组通配 data[*] 取到 2 条", out.get("ok") and len(out["records"]) == 2,
       detail=out.get("error"))


# ---------------------------------------------------------------- M：映射
def test_mapping(ck):
    print("\n== M1 类型推断 / 方言列名冲突 / 自动列转换告警")
    ck("M1 infer_kind 纯日期推断为 date 而不是 datetime",
       infer_kind(["2026-01-02", "2026-12-31"]) == ("date", 0))
    ck("M1 infer_kind 日期时间推断为 datetime",
       infer_kind(["2026-01-02 03:04:05", "2026-12-31 23:59:59"]) == ("datetime", 0))
    ck("M1 infer_kind 整数/浮点/前导零/20位数字/布尔",
       infer_kind([1, 2]) == ("int", 0) and infer_kind([1.5, 2]) == ("float", 0)
       and infer_kind(["00123", "00124"])[0] == "str"
       and infer_kind(["12345678901234567890"])[0] == "str"
       and infer_kind([True, False])[0] == "str")

    cfg = from_dict({"db": {"type": "Oracle"},
                     "target": {"table": "T", "auto_columns": True, "columns": []}})
    m = Mapper(cfg)
    k1 = "a" * 35
    k2 = "a" * 34 + "b"
    m.prepare([{k1: 1, k2: 2}])
    names = [c["name"] for c in m.all_columns()]
    row = m.build_row({k1: 1, k2: 2}, None, index=1)
    ck("M1 Oracle 30 字符上限：前缀相同的超长字段名去重后仍 <=30 且互不覆盖",
       len(names) == 2 and len(set(n.upper() for n in names)) == 2
       and all(len(n) <= 30 for n in names) and sorted(row.values()) == [1, 2],
       detail=names)

    logs = []
    cfg = from_dict({"target": {"table": "T", "auto_columns": True, "columns": []},
                     "db": {"type": "SQLite", "sqlite_path": ":memory:"}})
    m = Mapper(cfg, log=logs.append)
    m.prepare([{"a": 1}, {"a": 2}])
    row = m.build_row({"a": "abc"}, None, index=2)
    ck("M1 自动列后续出现无法转换的值时写日志告警（不静默吞掉）",
       row.get("a") is None and any("无法转换值" in x for x in logs), detail=logs)


# ---------------------------------------------------------------- 调度
def test_scheduler(ck):
    print("\n== S1 调度器")
    cfg = {"schedule": {"enabled": True, "mode": "interval", "interval_min": 30}}
    sch = Scheduler(lambda: cfg, lambda: None)
    t0 = datetime.datetime(2026, 12, 29, 10, 0, 0)
    sch.tick(t0)
    first = sch.next_run
    cfg["schedule"]["interval_min"] = 5
    sch.tick(t0 + datetime.timedelta(minutes=1))
    second = sch.next_run
    fired = sch.tick(datetime.datetime(2026, 12, 29, 10, 6, 0))
    ck("S1 修改间隔后重算下次运行时间（10:30 → 10:06）",
       first == datetime.datetime(2026, 12, 29, 10, 30) and second == datetime.datetime(2026, 12, 29, 10, 6),
       detail=(first, second))
    ck("S1 到点触发并推进到下一次", fired and sch.next_run == datetime.datetime(2026, 12, 29, 10, 11),
       detail=(fired, sch.next_run))
    cfg["schedule"].update({"mode": "daily", "daily_time": "08:30"})
    sch.tick(datetime.datetime(2026, 12, 29, 9, 0, 0))
    ck("S1 每日 08:30 在 09:00 时算到次日", sch.next_run == datetime.datetime(2026, 12, 30, 8, 30),
       detail=sch.next_run)
    cfg["schedule"]["enabled"] = False
    fired = sch.tick(datetime.datetime(2026, 12, 30, 9, 0, 0))
    ck("S1 关闭计划后不触发且清空下次时间", (not fired) and sch.next_run is None)
    cfg["schedule"].update({"enabled": True, "daily_time": "99:99"})
    sch.tick(datetime.datetime(2026, 12, 29, 8, 0, 0))
    ck("S1 非法时间回落 08:30", sch.next_run == datetime.datetime(2026, 12, 29, 8, 30),
       detail=sch.next_run)


# ---------------------------------------------------------------- 真库测试
def test_db(ck, tag, db, base, tmp, srv):
    print(f"\n========== {tag} 真库测试 ==========")
    ad = make_adapter(db.get("type"), db)
    ad.connect()
    try:
        for t in TABLES:
            drop_table(ad, t)

        # D1 逐值保真 + 二轮幂等
        print(f"== {tag} D1 浮点/大整数/日期/特殊字符保真 + 二轮幂等")
        src = mk_src(base, "/api/float", records_path="data.list",
                     response={"total_path": "data.total"})
        cfg = mk_cfg(src, {"table": "ST_DEEP_FID", "write_mode": "upsert", "key_columns": ["id"],
                           "auto_create": True, "auto_columns": True, "batch_size": 10},
                     db)
        st1, logs1 = run_sync(ad, cfg)
        st2, logs2 = run_sync(ad, cfg)
        fresh(ad)
        cols = {c["name"].lower(): c for c in ad.list_columns("ST_DEEP_FID")}
        names = {k: ad.quote(c["name"]) for k, c in cols.items()}
        sel = ", ".join(ad.quote(cols[k]["name"]) for k in ("id", "flt", "big", "day", "dt", "txt"))
        rows = ad.execute(f"SELECT {sel} FROM {ad.quote_table('ST_DEEP_FID')} "
                          f"ORDER BY {ad.quote(cols['id']['name'])}", fetch=True)
        ok_rows = len(rows) == 2
        if ok_rows:
            for got, exp in zip(rows, FLOAT_ROWS):
                ok_rows = ok_rows and int(got[0]) == exp["id"]
                ok_rows = ok_rows and abs(float(got[1]) - exp["flt"]) < 1e-9
                ok_rows = ok_rows and int(str(got[2])) == exp["big"]
                ok_rows = ok_rows and str(got[3])[:10] == exp["day"]
                ok_rows = ok_rows and str(got[4])[:19] == exp["dt"]
                ok_rows = ok_rows and str(got[5]) == exp["txt"]
        ck(f"{tag} D1 两轮同步 0 错误、2 行值逐项一致（含 15 位小数/19 位整数/emoji/换行）",
           st1["errors"] == 0 and st2["errors"] == 0 and st1["inserted"] == 2
           and st2["inserted"] == 0 and st2["updated"] == 2 and ok_rows,
           detail=(st1, st2, rows, "\n".join(logs1[-5:] + logs2[-5:])))
        if tag == "SQL Server":
            ck("SQL Server D1 day 列类型为 date、flt 列为 float",
               str(cols.get("day", {}).get("type", "")).lower() == "date"
               and "float" in str(cols.get("flt", {}).get("type", "")).lower(),
               detail={k: cols[k]["type"] for k in cols})
        elif tag == "MySQL":
            ck("MySQL D1 day 列类型为 date、flt 列为 double",
               str(cols.get("day", {}).get("type", "")).lower() == "date"
               and str(cols.get("flt", {}).get("type", "")).lower() == "double",
               detail={k: cols[k]["type"] for k in cols})
        elif tag == "Oracle":
            ck("Oracle D1 flt 列为 BINARY_DOUBLE（保留精度）",
               str(cols.get("flt", {}).get("type", "")).lower() == "binary_double",
               detail={k: cols[k]["type"] for k in cols})

        # D2 流式自动建列：后出现的新字段
        print(f"== {tag} D2 第 200 条之后出现的新字段（upsert 自动补列 / append 中止回滚 / buffer_all 重跑）")
        late_pag = {"style": "offset", "inject": "query", "offset_param": "offset",
                    "limit_param": "limit", "offset_start": 0, "page_size": 100,
                    "max_pages": 10, "stop_when_short": True}
        src_late = mk_src(base, "/api/late", pagination=late_pag, records_path="data.list",
                          response={"total_path": "data.total"})
        cfg_late = mk_cfg(src_late, {
            "table": "ST_DEEP_LATE", "write_mode": "upsert", "key_columns": ["id"],
            "auto_create": True, "auto_columns": True, "batch_size": 100}, db)
        st, logs = run_sync(ad, cfg_late)
        fresh(ad)
        cols = {c["name"].lower(): c for c in ad.list_columns("ST_DEEP_LATE")}
        rows = ad.execute(
            f"SELECT COUNT(*), COUNT({ad.quote(cols['late_field']['name'])}), "
            f"COUNT({ad.quote(cols['late_nested_v']['name'])}), "
            f"MAX({ad.quote(cols['late_field']['name'])}), "
            f"MAX({ad.quote(cols['late_nested_v']['name'])}) "
            f"FROM {ad.quote_table('ST_DEEP_LATE')}", fetch=True)[0] if "late_field" in cols and "late_nested_v" in cols else None
        ck(f"{tag} D2 upsert 流式：首次运行自动补列 late_field / late_nested_v，230 行值不丢",
           st["errors"] == 0 and st["rows"] == R_LATE and rows is not None
           and int(rows[0]) == R_LATE and int(rows[1]) == R_LATE - LATE_START + 1
           and int(rows[2]) == R_LATE - LATE_NESTED_START + 1
           and str(rows[3]) == "L230" and int(rows[4]) == 230,
           detail=(st, rows, "\n".join(logs[-8:])))
        st2, logs2 = run_sync(ad, cfg_late)
        fresh(ad)
        rows2 = ad.execute(
            f"SELECT COUNT(*), COUNT({ad.quote(cols['late_field']['name'])}), "
            f"MAX({ad.quote(cols['late_field']['name'])}) "
            f"FROM {ad.quote_table('ST_DEEP_LATE')}", fetch=True)[0] if rows is not None else None
        ck(f"{tag} D2 upsert 流式第二轮幂等：仍 230 行，0 新增 230 更新",
           st2["errors"] == 0 and st2["inserted"] == 0 and st2["updated"] == R_LATE
           and rows2 is not None and int(rows2[0]) == R_LATE
           and int(rows2[1]) == R_LATE - LATE_START + 1 and str(rows2[2]) == "L230",
           detail=(st2, rows2, "\n".join(logs2[-8:])))

        cfg_app = mk_cfg(src_late, {
            "table": "ST_DEEP_LATEA", "write_mode": "append", "key_columns": [],
            "auto_create": True, "auto_columns": True, "batch_size": 100}, db)
        err = None
        try:
            run_sync(ad, cfg_app)
        except DbError as e:
            err = e
        fresh(ad)
        app_count = None
        try:
            app_count = ad.count("ST_DEEP_LATEA")
        except Exception as e:  # noqa: BLE001
            app_count = f"err:{e}"
        ck(f"{tag} D2 append 流式遇新字段：明确中止，整轮回滚 0 行（不静默丢字段）",
           isinstance(err, DbError) and "buffer_all" in str(err) and app_count == 0,
           detail=(err, app_count))

        cfg_buf = mk_cfg(src_late, {
            "table": "ST_DEEP_LATEA", "write_mode": "append", "key_columns": [],
            "auto_create": True, "auto_columns": True, "batch_size": 100, "buffer_all": True}, db)
        stb, logsb = run_sync(ad, cfg_buf)
        fresh(ad)
        cols_b = {c["name"].lower(): c for c in ad.list_columns("ST_DEEP_LATEA")}
        cntb = ad.count("ST_DEEP_LATEA")
        late_b = None
        if "late_field" in cols_b and "late_nested_v" in cols_b:
            late_b = ad.execute(
                f"SELECT COUNT({ad.quote(cols_b['late_field']['name'])}), "
                f"COUNT({ad.quote(cols_b['late_nested_v']['name'])}) "
                f"FROM {ad.quote_table('ST_DEEP_LATEA')}", fetch=True)[0]
        ck(f"{tag} D2 append + buffer_all=true 先取全量再定列：230 行与新字段全部写入",
           stb["errors"] == 0 and cntb == R_LATE and late_b is not None
           and int(late_b[0]) == R_LATE - LATE_START + 1
           and int(late_b[1]) == R_LATE - LATE_NESTED_START + 1,
           detail=(stb, cntb, late_b, "\n".join(logsb[-8:])))

        if tag == "SQLite":
            # refresh 流式中止必须把删除一起回滚，旧数据保持原样
            ad.execute(f"CREATE TABLE {ad.quote_table('ST_DEEP_REF')} "
                       f"({ad.quote('id')} INTEGER, {ad.quote('oldv')} TEXT)")
            ad.execute(f"INSERT INTO {ad.quote_table('ST_DEEP_REF')} VALUES (1,'a'),(2,'b'),(3,'c')")
            ad.commit()
            cfg_ref = mk_cfg(src_late, {
                "table": "ST_DEEP_REF", "write_mode": "refresh", "key_columns": [],
                "auto_create": True, "auto_columns": True, "batch_size": 100}, db)
            err = None
            try:
                run_sync(ad, cfg_ref)
            except DbError as e:
                err = e
            old = ad.execute(f"SELECT COUNT(*) FROM {ad.quote_table('ST_DEEP_REF')}", fetch=True)[0][0]
            ck("SQLite D2 refresh 流式遇新字段中止后整个删除回滚，旧 3 行原样保留",
               isinstance(err, DbError) and int(old) == 3, detail=(err, old))

        # D3 超大批次 upsert
        print(f"== {tag} D3 超大批次 upsert 主键查询分块")
        n_bulk = {"SQL Server": 2400, "Oracle": 1300, "MySQL": 1300, "SQLite": 300}[tag]
        src_bulk = mk_src(base, "/api/bulk", params=[
            {"name": "n", "value": str(n_bulk), "enabled": True},
            {"name": "ver", "value": "1", "enabled": True}],
            pagination={"style": "none"}, records_path="data.list",
            response={"total_path": "data.total"})
        cfg_bulk = mk_cfg(src_bulk, {
            "table": "ST_DEEP_BULK", "write_mode": "upsert", "key_columns": ["ID"],
            "auto_create": True, "auto_columns": False, "batch_size": n_bulk,
            "columns": [{"name": "ID", "source": "id", "type": "int"},
                        {"name": "VAL", "source": "val", "type": "int"},
                        {"name": "LABEL", "source": "label", "type": "str", "length": 50}]}, db)
        sb1, lb1 = run_sync(ad, cfg_bulk)
        src_bulk["params"][1]["value"] = "2"
        sb2, lb2 = run_sync(ad, cfg_bulk)
        r = ad.execute(
            f"SELECT COUNT(*), COUNT(DISTINCT {ad.quote('ID')}), SUM({ad.quote('VAL')}), "
            f"MIN({ad.quote('VAL')}), MAX({ad.quote('VAL')}), MIN({ad.quote('LABEL')}), "
            f"MAX({ad.quote('LABEL')}) FROM {ad.quote_table('ST_DEEP_BULK')}", fetch=True)[0]
        exp_sum = sum(i + 200 for i in range(1, n_bulk + 1))
        ck(f"{tag} D3 {n_bulk} 行 upsert 两轮：先全新增再全更新，无重复无遗漏",
           sb1["errors"] == 0 and sb2["errors"] == 0 and sb1["inserted"] == n_bulk
           and sb2["inserted"] == 0 and sb2["updated"] == n_bulk
           and int(r[0]) == n_bulk and int(r[1]) == n_bulk and int(r[2]) == exp_sum
           and int(r[3]) == 201 and int(r[4]) == n_bulk + 200
           and str(r[5]) == "V2-0001" and str(r[6]) == f"V2-{n_bulk:04d}",
           detail=(sb1, sb2, r, "\n".join((lb1 + lb2)[-8:])))

        if tag == "SQL Server":
            print("== SQL Server D4 多主键超大批次 upsert + 窄表 >1000 行单条 INSERT")
            src_multi = mk_src(base, "/api/bulk", params=[
                {"name": "n", "value": "2400", "enabled": True},
                {"name": "ver", "value": "1", "enabled": True}],
                pagination={"style": "none"}, records_path="data.list",
                response={"total_path": "data.total"})
            cfg_multi = mk_cfg(src_multi, {
                "table": "ST_DEEP_MULTI", "write_mode": "upsert", "key_columns": ["ID", "SUB"],
                "auto_create": True, "auto_columns": False, "batch_size": 2400,
                "columns": [{"name": "ID", "source": "id", "type": "int"},
                            {"name": "SUB", "source": "sub", "type": "int"},
                            {"name": "VAL", "source": "val", "type": "int"}]}, db)
            sm1, lm1 = run_sync(ad, cfg_multi)
            src_multi["params"][1]["value"] = "2"
            sm2, lm2 = run_sync(ad, cfg_multi)
            rm = ad.execute(
                f"SELECT COUNT(*), COUNT(DISTINCT {ad.quote('ID')}), SUM({ad.quote('VAL')}) "
                f"FROM {ad.quote_table('ST_DEEP_MULTI')}", fetch=True)[0]
            ck("SQL Server D4 多主键 2400 行两轮 upsert：0 错误、无重复、值全更新",
               sm1["errors"] == 0 and sm2["errors"] == 0 and sm1["inserted"] == 2400
               and sm2["inserted"] == 0 and sm2["updated"] == 2400
               and int(rm[0]) == 2400 and int(rm[1]) == 2400
               and int(rm[2]) == sum(i + 200 for i in range(1, 2401)),
               detail=(sm1, sm2, rm, "\n".join((lm1 + lm2)[-8:])))

            src_one = mk_src(base, "/api/onecol", params=[{"name": "n", "value": "1500", "enabled": True}],
                             pagination={"style": "none"}, records_path="data.list",
                             response={"total_path": "data.total"})
            cfg_one = mk_cfg(src_one, {
                "table": "ST_DEEP_ONE", "write_mode": "append", "key_columns": [],
                "auto_create": True, "auto_columns": True, "batch_size": 1500}, db)
            so, lo = run_sync(ad, cfg_one)
            ck("SQL Server D4 单列 1500 行 append 自动拆成 <=1000 行/条 INSERT 成功",
               so["errors"] == 0 and so["rows"] == 1500 and ad.count("ST_DEEP_ONE") == 1500,
               detail=(so, ad.count("ST_DEEP_ONE"), "\n".join(lo[-8:])))
    finally:
        try:
            for t in TABLES:
                drop_table(ad, t)
        except Exception:
            pass
        ad.close()





# ---------------------------------------------------------------- CLI
def test_cli(ck, base, tmp):
    print("\n== C1 命令行")
    main_py = os.path.join(ROOT, "main.py")
    db = {"type": "SQLite", "sqlite_path": os.path.join(tmp, "cli.db")}
    cfg = mk_cfg(mk_src(base, "/api/float", records_path="data.list",
                        response={"total_path": "data.total"}),
                 {"table": "ST_CLI", "write_mode": "upsert", "key_columns": ["id"],
                  "auto_create": True, "auto_columns": True, "batch_size": 10}, db)
    cfg_path = os.path.join(tmp, "cli_cfg.json")
    with open(cfg_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)

    def run_cli(*args, cfg_file=None):
        cmd = [sys.executable, main_py, "--cli"]
        if cfg_file:
            cmd += ["--config", cfg_file]
        cmd += list(args)
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=90, cwd=ROOT)
        return p.returncode, (p.stdout or "") + (p.stderr or "")

    rc, out = run_cli("--check", cfg_file=cfg_path)
    ck("C1 --check 合法配置返回 0", rc == 0 and "配置校验通过" in out, detail=(rc, out[-300:]))

    bad = json.loads(json.dumps(cfg))
    bad["target"]["table"] = ""
    bad_path = os.path.join(tmp, "cli_bad.json")
    with open(bad_path, "w", encoding="utf-8") as f:
        json.dump(bad, f, ensure_ascii=False)
    rc, out = run_cli("--check", cfg_file=bad_path)
    ck("C1 --check 缺表名返回 1", rc == 1 and "错误" in out, detail=(rc, out[-300:]))

    rc, out = run_cli("--test", cfg_file=cfg_path)
    ck("C1 --test 返回 0 并打印记录字段", rc == 0 and "接口连通" in out, detail=(rc, out[-300:]))

    rc, out = run_cli("--preview", "1", cfg_file=cfg_path)
    ck("C1 --preview 1 只取 1 条并列出将写入列",
       rc == 0 and "返回 1 条" in out and "将写入" in out, detail=(rc, out[-400:]))

    rc, out = run_cli("--db-test", cfg_file=cfg_path)
    ck("C1 --db-test SQLite 返回 0", rc == 0 and "数据库连接成功" in out, detail=(rc, out[-300:]))

    rc, out = run_cli("--run", cfg_file=cfg_path)
    con = sqlite3.connect(db["sqlite_path"])
    cnt1 = con.execute('SELECT COUNT(*) FROM "ST_CLI"').fetchone()[0]
    con.close()
    ck("C1 --run 写入 2 行且退出码 0", rc == 0 and cnt1 == 2, detail=(rc, cnt1, out[-300:]))

    rc, out = run_cli("--set-kv", "target.table", "ST_CLI_ALT",
                      "--set-kv", "target.key_columns", '["id"]', "--run", cfg_file=cfg_path)
    con = sqlite3.connect(db["sqlite_path"])
    tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    cnt_alt = con.execute('SELECT COUNT(*) FROM "ST_CLI_ALT"').fetchone()[0] if "ST_CLI_ALT" in tables else -1
    con.close()
    with open(cfg_path, encoding="utf-8") as f:
        saved_table = json.load(f)["target"]["table"]
    ck("C1 --set-kv 临时覆盖表名与 JSON 数组主键生效，且不改磁盘配置文件",
       rc == 0 and cnt_alt == 2 and saved_table == "ST_CLI", detail=(rc, cnt_alt, saved_table, out[-300:]))

    fail_cfg = mk_cfg(mk_src("http://127.0.0.1:1", "/x", pagination={"style": "none"}),
                      {"table": "ST_CLI_X", "write_mode": "append", "auto_create": True,
                       "auto_columns": True}, db,
                      runtime={"timeout": 5, "retries": 1, "retry_backoff": 0.1})
    fail_path = os.path.join(tmp, "cli_fail.json")
    with open(fail_path, "w", encoding="utf-8") as f:
        json.dump(fail_cfg, f, ensure_ascii=False)
    rc, out = run_cli("--run", cfg_file=fail_path)
    ck("C1 --run 遇网络失败返回 5 并打印同步失败", rc == 5 and "同步失败" in out,
       detail=(rc, out[-300:]))

    rc, out = run_cli("--check", cfg_file=os.path.join(tmp, "not_exist.json"))
    ck("C1 配置文件不存在返回 6", rc == 6 and "不存在" in out, detail=(rc, out[-200:]))


# ---------------------------------------------------------------- main
def main():
    port = free_port()
    srv = ThreadingHTTPServer(("127.0.0.1", port), DeepHandler)
    srv.state = {}
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    time.sleep(0.2)
    tmp = tempfile.mkdtemp(prefix="deep_sync_")
    logs_dir = os.path.join(ROOT, "logs")
    before_logs = set(os.listdir(logs_dir)) if os.path.isdir(logs_dir) else set()
    ck = DeepChecker()
    t0 = time.time()
    try:
        test_protocol(ck, base, srv)
        test_mapping(ck)
        test_scheduler(ck)
        for tag, db in db_configs(tmp):
            test_db(ck, tag, db, base, tmp, srv)
        test_cli(ck, base, tmp)
    except Exception:
        print("测试脚本异常：\n" + traceback.format_exc())
        ck.res.append(False)
    finally:
        try:
            srv.shutdown()
            srv.server_close()
        except Exception:
            pass
        shutil.rmtree(tmp, ignore_errors=True)
        try:
            if os.path.isdir(logs_dir):
                for fn in set(os.listdir(logs_dir)) - before_logs:
                    if fn.startswith("sync_") and fn.endswith(".log"):
                        os.remove(os.path.join(logs_dir, fn))
        except OSError:
            pass
    passed = sum(1 for x in ck.res if x)
    print(f"\n深度自测结果：{passed}/{len(ck.res)} 通过，用时 {time.time() - t0:.1f}s")
    return 0 if ck.ok else 1


if __name__ == "__main__":
    sys.exit(main())
