# -*- coding: utf-8 -*-
"""第 3 轮稳定性自测：数据逐行保真、长字符串不截断、断线恢复、长时多轮循环、
增量游标、数据库连接失败快速提示、多数据库方言类型映射、日志保留上限。

    python docs/selftest_fidelity.py
    python docs/selftest_fidelity.py --no-conn-errors   # 跳过连接失败用例（较慢）

默认使用本机 SQL Server（同 selftest_stress.py，可用环境变量覆盖）与 SQLite。
"""
import datetime
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "docs"))

from app.config import from_dict  # noqa: E402
from app.dbs import (BaseAdapter, DbError, MssqlAdapter, MysqlAdapter,  # noqa: E402
                     OracleAdapter, PostgresAdapter, SqliteAdapter, make_adapter)
from app.source import SourceError  # noqa: E402
from app.sync import SyncEngine  # noqa: E402
from selftest_stress import (MSSQL, Checker, drop_table, free_port,  # noqa: E402
                             sqlite_cfg)

LONG1500 = "长文本A" * 375          # 正好 1500 字
LONG8000 = "长段落B" * 2000         # 正好 8000 字
SPECIAL = [
    'O\'Brien "双引号" 单引号\'和双引号"',
    "第一行\n第二行\r\n第三行\t制表符",
    r"C:\temp\100%_test\file; DROP TABLE ST_FID_STATIC;--",
    "中文 😀🚀 𠮷 ★☆①②éüñ",
    "  ",
    "",
    None,
]
FID_ROWS = []
for _i in range(24):
    _day = f"2026-{_i % 12 + 1:02d}-{_i % 28 + 1:02d}"
    FID_ROWS.append({
        "id": _i + 1,
        "key": f"K{_i + 1:03d}",
        "text": SPECIAL[_i % len(SPECIAL)] if _i < len(SPECIAL) else f"行{_i}文本",
        "quote": 'O\'Brien "双引号"' if _i % 2 else "普通值",
        "multiline": "第一行\n第二行\r\n第三行\t制表符" if _i % 3 == 0 else f"单行{_i}",
        "path": r"C:\temp\100%_test\file; DROP TABLE ST_FID_STATIC;--",
        "emoji": "中文 😀🚀 𠮷 ★☆①②éüñ",
        "zero": f"{_i + 1:06d}",
        "code": "000123",
        "bigcode": "12345678901234567890",
        "big": 9007199254740993 if _i % 2 == 0 else -9007199254740993,
        "flt": round(_i * 0.125 - 100.5, 6),
        "day": _day,
        "dt": f"{_day} 13:45:{_i % 60:02d}",
        "flag": _i % 2 == 0,
        "long1500": LONG1500 if _i == 0 else f"短{_i}",
        "long8000": LONG8000 if _i == 1 else f"小{_i}",
        "nullable": None if _i % 2 == 0 else "",
        "meta": {"tag": f"t{_i}", "n": _i},
    })

FID_STATIC_COLS = ["KEY", "QUOTE", "MULTILINE", "PATH", "EMOJI", "ZERO", "BIG",
                   "FLT", "DAY", "DT", "FLAG", "LONG1500", "LONG8000", "NULLABLE"]
FID_AUTO_COLS = ["id", "key", "text", "quote", "multiline", "path", "emoji", "zero",
                 "code", "bigcode", "big", "flt", "day", "dt", "flag",
                 "long1500", "long8000", "nullable", "meta_tag", "meta_n"]

INC_BASE = datetime.date(2026, 1, 1)


def inc_rows():
    out = []
    for i in range(1, 101):
        out.append({"id": i,
                    "updated_at": (INC_BASE + datetime.timedelta(days=i)).strftime("%Y-%m-%d"),
                    "label": f"旧数据-{i:03d}"})
    return out


def inc_extra_rows():
    return [{"id": 100 + i,
             "updated_at": (INC_BASE + datetime.timedelta(days=100 + i)).strftime("%Y-%m-%d"),
             "label": f"新数据-{i}"} for i in range(1, 6)]


def loop_rows(rnd):
    return [{"id": i + 1, "round": rnd, "val": rnd * 1000 + i,
             "label": f"第{rnd}轮-{i:04d}"} for i in range(300)]


def loop_expect(rnd):
    return {"count": 300, "sum": 300 * rnd * 1000 + sum(range(300))}


def flaky_rows(ver):
    return [{"id": i + 1, "val": i + ver * 100, "ver": ver,
             "label": f"V{ver}-{i:04d}"} for i in range(900)]


def flaky_expect(ver):
    return {"count": 900, "sum": sum(i + ver * 100 for i in range(900))}


# ---------------------------------------------------------------- 假接口
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        path = u.path.rstrip("/")
        if path == "/api/fid":
            off = int(q.get("offset") or 0)
            lim = int(q.get("limit") or 7)
            return self._json({"ok": True,
                               "data": {"rows": FID_ROWS[off:off + lim],
                                        "total": len(FID_ROWS)}})
        if path == "/api/loop":
            rnd = int(q.get("round") or 1)
            off = int(q.get("offset") or 0)
            lim = int(q.get("limit") or 150)
            if q.get("flaky") == "1" and off == 150:
                st = self.server.state
                if st.get("flaky_round") != rnd:
                    st["flaky_round"] = rnd
                    return self._json({"ok": False, "msg": "模拟偶发503"}, 503)
            rows = loop_rows(rnd)
            return self._json({"ok": True,
                               "data": {"rows": rows[off:off + lim],
                                        "total": len(rows)}})
        if path == "/api/flaky":
            page = int(q.get("page") or 1)
            size = int(q.get("size") or 150)
            ver = int(q.get("ver") or 1)
            rows = flaky_rows(ver)
            start = (page - 1) * size
            return self._json({"ok": True,
                               "data": {"list": rows[start:start + size],
                                        "total": len(rows)}})
        if path == "/api/inc":
            since = q.get("since") or ""
            rows = inc_rows()
            if self.server.state.get("inc_extra"):
                rows += inc_extra_rows()
            recs = [r for r in rows if not since or r["updated_at"] > since]
            off = int(q.get("offset") or 0)
            lim = int(q.get("limit") or 50)
            self.server.state.setdefault("inc_queries", []).append(since)
            return self._json({"ok": True,
                               "data": {"list": recs[off:off + lim],
                                        "total": len(recs)}})
        if path == "/api/inc_desc":
            rows = inc_rows() + (inc_extra_rows() if self.server.state.get("inc_extra") else [])
            rows = list(reversed(rows))
            page = int(q.get("page") or 1)
            size = int(q.get("size") or 5)
            start = (page - 1) * size
            return self._json({"ok": True,
                               "data": {"list": rows[start:start + size],
                                        "total": len(rows)}})
        return self._json({"msg": "not found"}, 404)


# ---------------------------------------------------------------- 配置
def fid_static_cfg(base, db, table):
    return from_dict({
        "name": "保真：静态映射",
        "source": {
            "base_url": base, "method": "GET", "path": "/api/fid",
            "records_path": "data.rows",
            "response": {"code_path": "ok", "success_values": [True, 1, "true"],
                         "total_path": "data.total"},
            "pagination": {"style": "offset", "inject": "query", "offset_param": "offset",
                           "limit_param": "limit", "offset_start": 0, "page_size": 7,
                           "max_pages": 20, "stop_when_short": True},
            "auth": {"type": "none"},
        },
        "transform": {"flatten": True},
        "target": {
            "table": table, "write_mode": "upsert", "key_columns": ["KEY"],
            "auto_create": True, "auto_columns": False, "batch_size": 5,
            "columns": [
                {"name": "KEY", "source": "key", "type": "str", "length": 40},
                {"name": "QUOTE", "source": "quote", "type": "str", "length": 200},
                {"name": "MULTILINE", "source": "multiline", "type": "str", "length": 200},
                {"name": "PATH", "source": "path", "type": "str", "length": 300},
                {"name": "EMOJI", "source": "emoji", "type": "str", "length": 200},
                {"name": "ZERO", "source": "zero", "type": "str", "length": 20},
                {"name": "BIG", "source": "big", "type": "int"},
                {"name": "FLT", "source": "flt", "type": "float"},
                {"name": "DAY", "source": "day", "type": "date"},
                {"name": "DT", "source": "dt", "type": "datetime"},
                {"name": "FLAG", "source": "flag", "type": "str", "length": 10},
                {"name": "LONG1500", "source": "long1500", "type": "str", "length": 1500},
                {"name": "LONG8000", "source": "long8000", "type": "text"},
                {"name": "NULLABLE", "source": "nullable", "type": "str", "length": 100},
            ],
        },
        "db": db,
        "runtime": {"timeout": 20, "retries": 2, "retry_backoff": 0.1, "commit_every": 5},
    })


def fid_auto_cfg(base, db, table):
    return from_dict({
        "name": "保真：自动建列",
        "source": {
            "base_url": base, "method": "GET", "path": "/api/fid",
            "records_path": "data.rows",
            "response": {"code_path": "ok", "success_values": [True, 1, "true"],
                         "total_path": "data.total"},
            "pagination": {"style": "offset", "inject": "query", "offset_param": "offset",
                           "limit_param": "limit", "offset_start": 0, "page_size": 7,
                           "max_pages": 20, "stop_when_short": True},
            "auth": {"type": "none"},
        },
        "transform": {"flatten": True},
        "target": {"table": table, "write_mode": "upsert", "key_columns": ["key"],
                   "auto_create": True, "auto_columns": True, "batch_size": 5},
        "db": db,
        "runtime": {"timeout": 20, "retries": 2, "retry_backoff": 0.1, "commit_every": 5},
    })


def longkey_cfg(base, db, table):
    long_key = "K" * 500
    # 用模板常量把 500 字符的超长键放进 KEY 列，验证 >400 字符键的 upsert 比较不截断
    return from_dict({
        "name": "保真：超长主键",
        "source": {
            "base_url": base, "method": "GET", "path": "/api/flaky",
            "params": [{"name": "size", "value": "1", "enabled": True}],
            "records_path": "data.list",
            "response": {"code_path": "ok", "success_values": [True],
                         "total_path": "data.total"},
            "pagination": {"style": "none"},
            "auth": {"type": "none"},
        },
        "transform": {"flatten": True},
        "target": {
            "table": table, "write_mode": "upsert", "key_columns": ["KEY"],
            "auto_create": True, "auto_columns": False, "batch_size": 5,
            "columns": [
                {"name": "KEY", "source": "", "const": long_key, "type": "str", "length": 600},
                {"name": "VAL", "source": "val", "type": "int"},
            ],
        },
        "db": db,
        "runtime": {"timeout": 15, "retries": 1, "retry_backoff": 0.1},
    })


def flaky_cfg(base, db, table, mode):
    return from_dict({
        "name": f"断线恢复-{mode}",
        "source": {
            "base_url": base, "method": "GET", "path": "/api/flaky",
            "params": [{"name": "ver", "value": "1", "enabled": True}],
            "records_path": "data.list",
            "response": {"code_path": "ok", "success_values": [True],
                         "total_path": "data.total"},
            "pagination": {"style": "page", "inject": "query", "page_param": "page",
                           "size_param": "size", "start": 1, "page_size": 150,
                           "max_pages": 20, "stop_when_short": True},
            "auth": {"type": "none"},
        },
        "transform": {"flatten": True},
        "target": {
            "table": table, "write_mode": mode,
            "key_columns": ["ID"] if mode == "upsert" else [],
            "auto_create": True, "auto_columns": False, "batch_size": 200,
            "columns": [
                {"name": "ID", "source": "id", "type": "int"},
                {"name": "VAL", "source": "val", "type": "int"},
                {"name": "VER", "source": "ver", "type": "int"},
                {"name": "LABEL", "source": "label", "type": "str", "length": 50},
            ],
        },
        "db": db,
        "runtime": {"timeout": 15, "retries": 1, "retry_backoff": 0.1, "commit_every": 200},
    })


def loop_cfg(base, db, table, flaky):
    return from_dict({
        "name": "长时循环",
        "source": {
            "base_url": base, "method": "GET", "path": "/api/loop",
            "params": [{"name": "round", "value": "1", "enabled": True},
                       {"name": "flaky", "value": "1" if flaky else "", "enabled": True}],
            "records_path": "data.rows",
            "response": {"code_path": "ok", "success_values": [True],
                         "total_path": "data.total"},
            "pagination": {"style": "offset", "inject": "query", "offset_param": "offset",
                           "limit_param": "limit", "offset_start": 0, "page_size": 150,
                           "max_pages": 20, "stop_when_short": True},
            "auth": {"type": "none"},
        },
        "transform": {"flatten": True},
        "target": {"table": table, "write_mode": "upsert", "key_columns": ["ID"],
                   "auto_create": True, "auto_columns": True, "batch_size": 150},
        "db": db,
        "runtime": {"timeout": 15, "retries": 3, "retry_backoff": 0.05, "commit_every": 150},
    })


def inc_param_cfg(base, db, table, state_file):
    return from_dict({
        "name": "增量param",
        "source": {
            "base_url": base, "method": "GET", "path": "/api/inc",
            "params": [{"name": "since", "value": "", "enabled": True}],
            "records_path": "data.list",
            "response": {"code_path": "ok", "success_values": [True],
                         "total_path": "data.total"},
            "pagination": {"style": "offset", "inject": "query", "offset_param": "offset",
                           "limit_param": "limit", "offset_start": 0, "page_size": 40,
                           "max_pages": 20, "stop_when_short": True},
            "incremental": {"mode": "param", "param": "since",
                            "early_stop_field": "updated_at", "state_file": state_file},
            "auth": {"type": "none"},
        },
        "transform": {"flatten": True},
        "target": {
            "table": table, "write_mode": "upsert", "key_columns": ["ID"],
            "auto_create": True, "auto_columns": False, "batch_size": 50,
            "columns": [
                {"name": "ID", "source": "id", "type": "int"},
                {"name": "UPDATED_AT", "source": "updated_at", "type": "str", "length": 40},
                {"name": "LABEL", "source": "label", "type": "str", "length": 100},
            ],
        },
        "db": db,
        "runtime": {"timeout": 15, "retries": 2, "retry_backoff": 0.1, "commit_every": 50},
    })


def inc_early_cfg(base, db, table, state_file):
    return from_dict({
        "name": "增量early_stop",
        "source": {
            "base_url": base, "method": "GET", "path": "/api/inc_desc",
            "records_path": "data.list",
            "response": {"code_path": "ok", "success_values": [True],
                         "total_path": "data.total"},
            "pagination": {"style": "page", "inject": "query", "page_param": "page",
                           "size_param": "size", "start": 1, "page_size": 5,
                           "max_pages": 20, "stop_when_short": True},
            "incremental": {"mode": "early_stop", "early_stop_field": "updated_at",
                            "state_file": state_file},
            "auth": {"type": "none"},
        },
        "transform": {"flatten": True},
        "target": {
            "table": table, "write_mode": "upsert", "key_columns": ["ID"],
            "auto_create": True, "auto_columns": False, "batch_size": 20,
            "columns": [
                {"name": "ID", "source": "id", "type": "int"},
                {"name": "UPDATED_AT", "source": "updated_at", "type": "str", "length": 40},
                {"name": "LABEL", "source": "label", "type": "str", "length": 100},
            ],
        },
        "db": db,
        "runtime": {"timeout": 15, "retries": 2, "retry_backoff": 0.1, "commit_every": 20},
    })


# ---------------------------------------------------------------- 工具
def nz(v):
    if v is None:
        return None
    if isinstance(v, str):
        s = v.strip()
        return None if s == "" else s
    return v


def expected_static(r):
    return {
        "KEY": nz(r["key"]), "QUOTE": nz(r["quote"]), "MULTILINE": nz(r["multiline"]),
        "PATH": nz(r["path"]), "EMOJI": nz(r["emoji"]), "ZERO": nz(r["zero"]),
        "BIG": r["big"], "FLT": r["flt"],
        "DAY": r["day"], "DT": r["dt"],
        "FLAG": "1" if r["flag"] else "0",
        "LONG1500": nz(r["long1500"]), "LONG8000": nz(r["long8000"]),
        "NULLABLE": nz(r["nullable"]),
    }


def expected_auto(r):
    return {
        "id": r["id"], "key": nz(r["key"]), "text": nz(r["text"]),
        "quote": nz(r["quote"]), "multiline": nz(r["multiline"]),
        "path": nz(r["path"]), "emoji": nz(r["emoji"]), "zero": nz(r["zero"]),
        "code": nz(r["code"]), "bigcode": nz(r["bigcode"]),
        "big": r["big"], "flt": r["flt"], "day": r["day"], "dt": r["dt"],
        "flag": "1" if r["flag"] else "0",
        "long1500": nz(r["long1500"]), "long8000": nz(r["long8000"]),
        "nullable": nz(r["nullable"]),
        "meta_tag": nz(r["meta"]["tag"]), "meta_n": r["meta"]["n"],
    }


def _cmp_val(col, exp, got):
    if col in ("BIG", "big", "meta_n", "id"):
        return int(got) == int(exp) if got is not None else False
    if col in ("FLT", "flt"):
        return got is not None and abs(float(got) - float(exp)) < 1e-9
    if col == "DAY" or col == "day":
        return got is not None and str(got)[:10] == exp
    if col == "DT" or col == "dt":
        return got is not None and str(got)[:19] == exp
    return got == exp


def compare_table(ad, table, cols, expected_rows, transforms=None):
    q = ad.quote
    sql = (f"SELECT {', '.join(q(c) for c in cols)} FROM {ad.quote_table(table)} "
           f"ORDER BY {q(cols[0])}")
    rows = ad.execute(sql, fetch=True)
    bad = []
    if len(rows) != len(expected_rows):
        bad.append(f"行数不符：期望 {len(expected_rows)}，实际 {len(rows)}")
    for i, (got_row, exp) in enumerate(zip(rows, expected_rows)):
        for col, got in zip(cols, got_row):
            exp_v = exp.get(col)
            if transforms and col in transforms:
                exp_v = transforms[col](exp_v)
            if not _cmp_val(col, exp_v, got):
                bad.append(f"第{i + 1}行 {col}: 期望 {exp_v!r} 实际 {got!r}")
                if len(bad) > 12:
                    return bad
    return bad


def run_sync(cfg, label, logs=None):
    logs = logs if logs is not None else []
    st = SyncEngine(cfg, log=logs.append).run_once()
    print(f"  {label}: rows={st['rows']} ins={st['inserted']} upd={st['updated']} "
          f"skip={st['skipped']} err={st['errors']} {st['elapsed']}s")
    if st["errors"]:
        print("  日志尾部：\n   " + "\n   ".join(logs[-6:]))
    return st, logs


def set_param(cfg, name, value):
    for p in cfg["source"].get("params") or []:
        if p.get("name") == name:
            p["value"] = value
            return
    cfg["source"].setdefault("params", []).append({"name": name, "value": value, "enabled": True})


# ---------------------------------------------------------------- 测试块
def test_fidelity(base, ck, ad, logs_dir):
    print("== F1 数据逐行保真（SQL Server / SQLite，静态映射 + 自动建列，各跑 2 轮）")
    exp_static = [expected_static(r) for r in sorted(FID_ROWS, key=lambda x: x["key"])]
    exp_auto = [expected_auto(r) for r in sorted(FID_ROWS, key=lambda x: x["key"])]

    # --- SQL Server 静态映射
    drop_table(ad, "ST_FID_STATIC")
    cfg = fid_static_cfg(base, MSSQL, "ST_FID_STATIC")
    st1, _ = run_sync(cfg, "SQL Server 静态 第1轮")
    st2, _ = run_sync(cfg, "SQL Server 静态 第2轮")
    meta = {c["name"].upper(): c for c in ad.list_columns("ST_FID_STATIC")}
    ck("F1 SQL Server 建表按配置长度 1500（不再固定 400）",
       int(meta.get("LONG1500", {}).get("length") or 0) == 1500)
    bad = compare_table(ad, "ST_FID_STATIC", FID_STATIC_COLS, exp_static)
    ck("F1 SQL Server 静态映射逐行逐列完全一致（含引号/换行/emoji/前导零/大整数/日期/1500字/8000字）",
       not bad and st1["errors"] == 0 and st2["errors"] == 0)
    if bad:
        print("  差异：" + "；".join(bad[:6]))
    ck("F1 SQL Server 静态 二轮幂等（无新增、无重复）",
       st1["inserted"] == 24 and st2["inserted"] == 0 and st2["updated"] == 24)

    # --- SQL Server 自动建列
    drop_table(ad, "ST_FID_AUTO")
    cfg = fid_auto_cfg(base, MSSQL, "ST_FID_AUTO")
    st1, _ = run_sync(cfg, "SQL Server 自动 第1轮")
    st2, _ = run_sync(cfg, "SQL Server 自动 第2轮")
    meta = {c["name"].lower(): c for c in ad.list_columns("ST_FID_AUTO")}
    len1500 = int(meta.get("long1500", {}).get("length") or 0)
    ck("F1 SQL Server 自动建列长文本列长度充足（>=1500）", len1500 >= 1500)
    ck("F1 SQL Server 自动建列：前导零编号/20位数字串按文本保留",
       "varchar" in str(meta.get("zero", {}).get("type", "")).lower() or
       "nvarchar" in str(meta.get("zero", {}).get("type", "")).lower())
    bad = compare_table(ad, "ST_FID_AUTO", FID_AUTO_COLS, exp_auto)
    ck("F1 SQL Server 自动建列逐行逐列完全一致（含前导零/超长数字串/布尔/嵌套拍平）",
       not bad and st1["errors"] == 0 and st2["errors"] == 0)
    if bad:
        print("  差异：" + "；".join(bad[:6]))
    ck("F1 SQL Server 自动 二轮幂等",
       st1["inserted"] == 24 and st2["inserted"] == 0 and st2["updated"] == 24)

    # --- SQLite 静态映射
    db_path = os.path.join(logs_dir, "fid_sqlite_static.db")
    for p in (db_path, db_path + "-wal", db_path + "-shm"):
        if os.path.exists(p):
            os.remove(p)
    cfg = fid_static_cfg(base, sqlite_cfg(db_path), "FID_STATIC")
    st1, _ = run_sync(cfg, "SQLite 静态 第1轮")
    st2, _ = run_sync(cfg, "SQLite 静态 第2轮")
    sad = make_adapter("SQLite", sqlite_cfg(db_path))
    sad.connect()
    bad = compare_table(sad, "FID_STATIC", FID_STATIC_COLS, exp_static)
    sad.close()
    ck("F1 SQLite 静态映射逐行逐列完全一致",
       not bad and st1["errors"] == 0 and st2["errors"] == 0)
    if bad:
        print("  差异：" + "；".join(bad[:6]))
    ck("F1 SQLite 静态 二轮幂等",
       st1["inserted"] == 24 and st2["inserted"] == 0 and st2["updated"] == 24)

    # --- SQLite 自动建列
    db_path2 = os.path.join(logs_dir, "fid_sqlite_auto.db")
    for p in (db_path2, db_path2 + "-wal", db_path2 + "-shm"):
        if os.path.exists(p):
            os.remove(p)
    cfg = fid_auto_cfg(base, sqlite_cfg(db_path2), "FID_AUTO")
    st1, _ = run_sync(cfg, "SQLite 自动 第1轮")
    st2, _ = run_sync(cfg, "SQLite 自动 第2轮")
    sad = make_adapter("SQLite", sqlite_cfg(db_path2))
    sad.connect()
    bad = compare_table(sad, "FID_AUTO", FID_AUTO_COLS, exp_auto)
    sad.close()
    ck("F1 SQLite 自动建列逐行逐列完全一致",
       not bad and st1["errors"] == 0 and st2["errors"] == 0)
    if bad:
        print("  差异：" + "；".join(bad[:6]))
    ck("F1 SQLite 自动 二轮幂等",
       st1["inserted"] == 24 and st2["inserted"] == 0 and st2["updated"] == 24)
    for p in (db_path, db_path + "-wal", db_path + "-shm",
              db_path2, db_path2 + "-wal", db_path2 + "-shm"):
        try:
            os.remove(p)
        except OSError:
            pass

    # --- 超长主键（>400 字符）upsert 比较不截断
    print("== F2 超长字符串主键（500 字符）SQL Server upsert")
    drop_table(ad, "ST_FID_LONGKEY")
    cfg = longkey_cfg(base, MSSQL, "ST_FID_LONGKEY")
    st1, _ = run_sync(cfg, "第1轮 新增")
    # 第二轮把接口 ver 参数设为 2（接口返回 val=i+ver*100，i 从 0 开始即 200）
    cfg["source"]["params"].append({"name": "ver", "value": "2", "enabled": True})
    st2, _ = run_sync(cfg, "第2轮 更新")
    meta = {c["name"].upper(): c for c in ad.list_columns("ST_FID_LONGKEY")}
    rows = ad.execute(f"SELECT {ad.quote('KEY')}, VAL FROM ST_FID_LONGKEY", fetch=True)
    ck("F2 超长主键列按 600 建表", int(meta.get("KEY", {}).get("length") or 0) == 600)
    ck("F2 500 字符主键 upsert 二轮命中更新且值正确",
       st1["inserted"] == 1 and st2["inserted"] == 0 and st2["updated"] == 1
       and len(rows) == 1 and len(rows[0][0]) == 500 and int(rows[0][1]) == 200)


def test_conn_errors(base, ck):
    print("== F3 数据库连接失败快速明确报错（不允许卡死）")
    # 错误密码
    bad = dict(MSSQL, password="TotallyWrongPwd!2026")
    t = time.time()
    failed = False
    msg = ""
    try:
        a = make_adapter("SQL Server", bad)
        a.connect()
        a.close()
    except DbError as e:
        failed, msg = True, str(e)
    dt = time.time() - t
    print(f"  错误密码：{dt:.1f}s -> {msg[:120]}")
    ck("F3 SQL Server 错误密码快速失败并提示凭据问题",
       failed and dt < 12 and any(k in msg for k in ("密码", "账号", "登录", "用户", "password")))

    # 错误库名
    bad = dict(MSSQL, database="SX_API_NOT_EXIST_XYZ")
    t = time.time()
    failed = False
    msg = ""
    try:
        a = make_adapter("SQL Server", bad)
        a.connect()
        a.close()
    except DbError as e:
        failed, msg = True, str(e)
    dt = time.time() - t
    print(f"  错误库名：{dt:.1f}s -> {msg[:120]}")
    ck("F3 SQL Server 错误库名快速失败并提示数据库问题",
       failed and dt < 12 and any(k in msg for k in ("数据库", "库名", "database", "打开", "不存在", "访问")))

    # 不可达端口
    bad = dict(MSSQL, port=str(free_port()), connect_budget="3", probe_timeout="2")
    t = time.time()
    failed = False
    msg = ""
    try:
        a = make_adapter("SQL Server", bad)
        a.connect()
        a.close()
    except DbError as e:
        failed, msg = True, str(e)
    dt = time.time() - t
    print(f"  端口不可达：{dt:.1f}s -> {msg[:120]}")
    ck("F3 SQL Server 端口不可达快速失败并提示网络/端口",
       failed and dt < 6 and any(k in msg for k in ("网络", "端口", "不可达", "连接")))

    # MySQL / PostgreSQL 连接失败（本机没有服务，应快速报 DbError 而不是抛原始异常）
    for name, prof in (
        ("MySQL", {"type": "MySQL", "host": "127.0.0.1", "port": str(free_port()),
                   "database": "x", "user": "x", "password": "x",
                   "login_timeout": "1", "timeout": "2"}),
        ("PostgreSQL", {"type": "PostgreSQL", "host": "127.0.0.1", "port": str(free_port()),
                        "database": "x", "user": "x", "password": "x",
                        "login_timeout": "1", "timeout": "2"}),
    ):
        t = time.time()
        failed = False
        msg = ""
        try:
            a = make_adapter(name, prof)
            a.connect()
            a.close()
        except DbError as e:
            failed, msg = True, str(e)
        except Exception as e:  # 驱动未安装不属于连接测试
            print(f"  {name} 未测（{type(e).__name__}: {e}）")
            continue
        dt = time.time() - t
        print(f"  {name} 无服务：{dt:.1f}s -> {msg[:100]}")
        ck(f"F3 {name} 无服务时快速抛 DbError 并带中文说明",
           failed and dt < 8 and "连接失败" in msg)


def test_disconnect(base, ck, ad):
    print("== F4 写入中途连接断开：upsert 下一轮自愈 / refresh 回滚保原数据")
    orig_insert = MssqlAdapter.insert_many
    orig_commit = MssqlAdapter.commit

    # -------- upsert：第一批提交后断线
    drop_table(ad, "ST_FID_DIS_UPS")
    cfg = flaky_cfg(base, MSSQL, "ST_FID_DIS_UPS", "upsert")
    state = {"n": 0}

    def insert_then_drop(self, *a, **k):
        rc = orig_insert(self, *a, **k)
        state["n"] += 1
        if state["n"] == 1:
            try:
                orig_commit(self)  # 先提交这一批，模拟“已提交一批后连接断开”
            finally:
                try:
                    self.conn.close()
                except Exception:
                    pass
        return rc

    MssqlAdapter.insert_many = insert_then_drop
    failed = False
    logs = []
    try:
        SyncEngine(cfg, log=logs.append).run_once()
    except Exception as e:
        failed = True
        print(f"  预期中断失败：{type(e).__name__}: {str(e)[:100]}")
    finally:
        MssqlAdapter.insert_many = orig_insert
    partial = ad.execute("SELECT COUNT(*), MAX(VER) FROM ST_FID_DIS_UPS", fetch=True)[0]
    print(f"  断线后表内暂存 {partial[0]} 行")
    ck("F4 upsert 中途断线：本轮明确失败不静默", failed and logs and any("同步失败" in x for x in logs))
    ck("F4 upsert 中途断线：只落了已提交的部分批次（>=200 行 < 900）",
       200 <= int(partial[0]) < 900)

    set_param(cfg, "ver", "2")
    st, _ = run_sync(cfg, "新连接续跑 ver=2")
    q = ad.execute("SELECT COUNT(*), COUNT(DISTINCT ID), SUM(VAL), MAX(VER) FROM ST_FID_DIS_UPS",
                   fetch=True)[0]
    exp = flaky_expect(2)
    ck("F4 下一轮重新连接后续跑完整、无重复、值/版本正确",
       st["errors"] == 0 and int(q[0]) == 900 and int(q[1]) == 900
       and int(q[2]) == exp["sum"] and int(q[3]) == 2)

    # -------- refresh：写入一批后连接断开（未提交）→ 服务端回滚，原数据不动
    drop_table(ad, "ST_FID_DIS_REF")
    cfg = flaky_cfg(base, MSSQL, "ST_FID_DIS_REF", "refresh")
    run_sync(cfg, "refresh 初始 ver=1 900 行")
    seed = ad.execute("SELECT COUNT(*), SUM(VAL), MAX(VER) FROM ST_FID_DIS_REF",
                      fetch=True)[0]
    state["n"] = 0
    cfg["source"]["params"][0]["value"] = "2"

    def insert_then_drop_refresh(self, *a, **k):
        rc = orig_insert(self, *a, **k)
        state["n"] += 1
        if state["n"] == 1:
            try:
                self.conn.close()   # 不 commit：refresh 同一事务，连接断开会回滚
            except Exception:
                pass
        return rc

    MssqlAdapter.insert_many = insert_then_drop_refresh
    failed = False
    logs = []
    try:
        SyncEngine(cfg, log=logs.append).run_once()
    except Exception as e:
        failed = True
        print(f"  预期中断失败：{type(e).__name__}: {str(e)[:100]}")
    finally:
        MssqlAdapter.insert_many = orig_insert
    after = ad.execute("SELECT COUNT(*), SUM(VAL), MAX(VER) FROM ST_FID_DIS_REF",
                       fetch=True)[0]
    ck("F4 refresh 中途断线：失败且旧数据完整保留（事务回滚）",
       failed and tuple(int(x) for x in after) == tuple(int(x) for x in seed))
    st, _ = run_sync(cfg, "新连接重跑 refresh ver=2")
    q = ad.execute("SELECT COUNT(*), COUNT(DISTINCT ID), SUM(VAL), MAX(VER) FROM ST_FID_DIS_REF",
                   fetch=True)[0]
    exp = flaky_expect(2)
    ck("F4 refresh 重跑后完整替换为 ver=2",
       st["errors"] == 0 and int(q[0]) == 900 and int(q[1]) == 900
       and int(q[2]) == exp["sum"] and int(q[3]) == 2)


def test_long_loop(base, ck, ad, srv, logs_dir):
    print("== F5 长期定时多轮循环（SQLite 12 轮 + SQL Server 5 轮，含偶发 503 重试）")
    db_path = os.path.join(logs_dir, "fid_loop.db")
    for p in (db_path, db_path + "-wal", db_path + "-shm"):
        if os.path.exists(p):
            os.remove(p)
    threads_before = threading.active_count()
    # SQLite 12 轮
    cfg = loop_cfg(base, sqlite_cfg(db_path), "LOOP_SQLITE", flaky=True)
    all_ok = True
    for rnd in range(1, 13):
        set_param(cfg, "round", str(rnd))
        st, _ = run_sync(cfg, f"SQLite 第{rnd}轮")
        sad = make_adapter("SQLite", sqlite_cfg(db_path))
        sad.connect()
        q = sad.execute("SELECT COUNT(*), SUM(val), MAX(round) FROM LOOP_SQLITE",
                        fetch=True)[0]
        sad.close()
        exp = loop_expect(rnd)
        if st["errors"] != 0 or int(q[0]) != exp["count"] or int(q[1]) != exp["sum"] \
                or int(q[2]) != rnd:
            all_ok = False
            print(f"  第{rnd}轮不一致：stats={st} db={q} 期望={exp}")
    ck("F5 SQLite 连续 12 轮（含每轮一次 503 重试）每轮行数/汇总/版本完全正确",
       all_ok and srv.state.get("flaky_round") == 12)

    # SQL Server 5 轮
    drop_table(ad, "ST_FID_LOOP")
    cfg = loop_cfg(base, MSSQL, "ST_FID_LOOP", flaky=False)
    srv.state["flaky_round"] = 0
    all_ok = True
    for rnd in range(1, 6):
        set_param(cfg, "round", str(rnd))
        st, _ = run_sync(cfg, f"SQL Server 第{rnd}轮")
        q = ad.execute("SELECT COUNT(*), SUM(val), MAX(round) FROM ST_FID_LOOP",
                       fetch=True)[0]
        exp = loop_expect(rnd)
        if st["errors"] != 0 or int(q[0]) != exp["count"] or int(q[1]) != exp["sum"] \
                or int(q[2]) != rnd:
            all_ok = False
            print(f"  第{rnd}轮不一致：stats={st} db={q} 期望={exp}")
    ck("F5 SQL Server 连续 5 轮每轮行数/汇总/版本完全正确", all_ok)

    threads_after = threading.active_count()
    print(f"  线程数 before={threads_before} after={threads_after}")
    ck("F5 多轮运行无线程泄漏（线程数不增长）", threads_after <= threads_before)
    for p in (db_path, db_path + "-wal", db_path + "-shm"):
        try:
            os.remove(p)
        except OSError:
            pass


def test_incremental(base, ck, srv, logs_dir):
    print("== F6 增量游标：param 推进/无新数据/新增数据；early_stop 遇到旧数据停")
    db_path = os.path.join(logs_dir, "fid_inc.db")
    for p in (db_path, db_path + "-wal", db_path + "-shm"):
        if os.path.exists(p):
            os.remove(p)
    state_file = os.path.join(logs_dir, "fid_inc_state.json")
    if os.path.exists(state_file):
        os.remove(state_file)
    srv.state.pop("inc_queries", None)
    srv.state["inc_extra"] = False
    cfg = inc_param_cfg(base, sqlite_cfg(db_path), "INC_T", state_file)

    def read_state():
        try:
            with open(state_file, "r", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    st1, _ = run_sync(cfg, "param 第1轮 首次全量")
    s1 = read_state()
    ck("F6 param 第1轮拉全量 100 条，状态游标=最大 updated_at(2026-04-11)",
       st1["rows"] == 100 and st1["errors"] == 0
       and str(s1.get("last_value")) == "2026-04-11")

    qlen = len(srv.state["inc_queries"])
    st2, _ = run_sync(cfg, "param 第2轮 无新数据")
    q2 = srv.state["inc_queries"][qlen:]
    s2 = read_state()
    ck("F6 param 第2轮带上次游标请求、无新数据时 0 行且游标不回退",
       st2["rows"] == 0 and st2["errors"] == 0
       and q2 and all(x == "2026-04-11" for x in q2)
       and str(s2.get("last_value")) == "2026-04-11")

    srv.state["inc_extra"] = True
    qlen = len(srv.state["inc_queries"])
    st3, _ = run_sync(cfg, "param 第3轮 新增5条")
    q3 = srv.state["inc_queries"][qlen:]
    s3 = read_state()
    ck("F6 param 第3轮只拉新增 5 条，游标推进到 2026-04-16",
       st3["rows"] == 5 and st3["errors"] == 0
       and q3 and q3[0] == "2026-04-11" and q3[-1] == "2026-04-11"
       and str(s3.get("last_value")) == "2026-04-16")

    qlen = len(srv.state["inc_queries"])
    st4, _ = run_sync(cfg, "param 第4轮 再跑无新数据")
    q4 = srv.state["inc_queries"][qlen:]
    s4 = read_state()
    ck("F6 param 第4轮用新游标请求、0 行、游标保持",
       st4["rows"] == 0 and st4["errors"] == 0
       and q4 and all(x == "2026-04-16" for x in q4)
       and str(s4.get("last_value")) == "2026-04-16")
    sad = make_adapter("SQLite", sqlite_cfg(db_path))
    sad.connect()
    cnt = sad.execute("SELECT COUNT(*) FROM INC_T", fetch=True)[0][0]
    sad.close()
    ck("F6 增量表内最终 105 行", int(cnt) == 105)

    # 关闭增量（定时任务 use_incremental=False 时的行为）：按全量拉取、不推进游标
    set_param(cfg, "since", "")
    qlen = len(srv.state["inc_queries"])
    cfg_ign = json.loads(json.dumps(cfg, ensure_ascii=False))
    cfg_ign.setdefault("runtime", {})["ignore_incremental"] = True
    st_ign, _ = run_sync(cfg_ign, "ignore_incremental 全量")
    q_ign = srv.state["inc_queries"][qlen:]
    s_ign = read_state()
    ck("F6 关闭增量后本次按全量拉取 105 条且不推进游标",
       st_ign["rows"] == 105 and st_ign["errors"] == 0
       and q_ign and q_ign[0] == "" and str(s_ign.get("last_value")) == "2026-04-16")

    # early_stop
    state2 = os.path.join(logs_dir, "fid_inc2_state.json")
    with open(state2, "w", encoding="utf-8") as f:
        json.dump({"last_value": "2026-04-11"}, f)
    db2 = os.path.join(logs_dir, "fid_inc2.db")
    for p in (db2, db2 + "-wal", db2 + "-shm"):
        if os.path.exists(p):
            os.remove(p)
    cfg2 = inc_early_cfg(base, sqlite_cfg(db2), "INC_T2", state2)
    st5, _ = run_sync(cfg2, "early_stop 第1轮")
    with open(state2, "r", encoding="utf-8") as f:
        e1 = json.load(f)
    ck("F6 early_stop 第1页有新数据则处理，第2页全旧立即停：只写 5 行",
       st5["rows"] == 5 and st5["errors"] == 0 and st5["pages"] == 2
       and str(e1.get("last_value")) == "2026-04-16")
    st6, _ = run_sync(cfg2, "early_stop 第2轮")
    ck("F6 early_stop 第2轮首页已全旧，直接停止 0 行",
       st6["rows"] == 0 and st6["errors"] == 0 and st6["pages"] == 1)
    for p in (db_path, db_path + "-wal", db_path + "-shm",
              db2, db2 + "-wal", db2 + "-shm", state_file, state2):
        try:
            os.remove(p)
        except OSError:
            pass


def test_dialects(ck):
    print("== F7 数据库方言类型映射与建表/补列 SQL（SQL Server/MySQL/Oracle/PostgreSQL/SQLite）")
    m = make_adapter("SQL Server", {})
    ck("F7 SQL Server 类型映射含长度，超 4000 用 MAX",
       m.map_type("str") == "NVARCHAR(400)"
       and m.map_type("str", 1500) == "NVARCHAR(1500)"
       and m.map_type("str", 5000) == "NVARCHAR(MAX)"
       and m.map_type("text") == "NVARCHAR(MAX)"
       and "NVARCHAR(1500)" in m.add_column_sql("T", "C", "str", 1500))

    m = make_adapter("MySQL", {})
    ck("F7 MySQL 类型映射含长度，超 1000 用 LONGTEXT（不截断、不撑爆行上限）",
       m.map_type("str") == "VARCHAR(400)"
       and m.map_type("str", 300) == "VARCHAR(300)"
       and m.map_type("str", 1500) == "LONGTEXT"
       and m.map_type("text") == "LONGTEXT"
       and "VARCHAR(300)" in m.add_column_sql("T", "C", "str", 300))

    m = make_adapter("Oracle", {})
    sql = m.add_column_sql("T", "C", "str", 500)
    ck("F7 Oracle 类型映射含长度，超 1000 用 CLOB，补列带括号",
       m.map_type("str") == "VARCHAR2(400 CHAR)"
       and m.map_type("str", 500) == "VARCHAR2(500 CHAR)"
       and m.map_type("str", 1500) == "CLOB"
       and sql.startswith("ALTER TABLE") and "ADD (" in sql and "VARCHAR2(500 CHAR)" in sql)

    m = make_adapter("PostgreSQL", {})
    ck("F7 PostgreSQL 类型映射含长度，超 4000 用 TEXT",
       m.map_type("str") == "VARCHAR(400)"
       and m.map_type("str", 1500) == "VARCHAR(1500)"
       and m.map_type("str", 5000) == "TEXT"
       and "VARCHAR(1500)" in m.add_column_sql("T", "C", "str", 1500))

    m = make_adapter("SQLite", {})
    ck("F7 SQLite 文本统一 TEXT",
       m.map_type("str", 100) == "TEXT" and m.map_type("text") == "TEXT")

    # 基类 create_standard_table：传长度、大小写去重、补列 SQL 带长度
    class FakeAd(BaseAdapter):
        dialect = "fake"
        display = "Fake"

        def __init__(self):
            super().__init__({})
            self.sqls = []
            self.exists = False
            self.cols = []

        def table_exists(self, table):
            return self.exists

        def execute(self, sql, params=None, fetch=False):
            self.sqls.append(sql)
            return 1

        def commit(self):
            pass

        def list_columns(self, table):
            return self.cols

        def quote(self, n):
            return f"[{n}]"

        def quote_table(self, t):
            return f"[{t}]"

        def placeholder(self, i):
            return "%s"

        def map_type(self, kind, length=0):
            if kind == "str":
                return f"NVARCHAR({length or 400})"
            return "NVARCHAR(MAX)" if kind == "text" else kind.upper()

    fa = FakeAd()
    created = fa.create_standard_table("T", [("A", "甲", "str", 1500), ("a", "重复", "int"),
                                            ("B", "乙", "text")])
    ddl = fa.sqls[-1] if fa.sqls else ""
    ck("F7 BaseAdapter 建表传入列长度且大小写去重",
       created and "NVARCHAR(1500)" in ddl and "NVARCHAR(MAX)" in ddl
       and ddl.upper().count("[A]") == 1 and "[a]" not in ddl)
    fa.exists = True
    fa.cols = [{"name": "A"}]
    fa.sqls.clear()
    fa.create_standard_table("T", [("A", "甲", "str", 1500), ("C", "丙", "str", 900)])
    alt = "\n".join(fa.sqls)
    ck("F7 BaseAdapter 补列传长度（ALTER ADD [C] NVARCHAR(900)）",
       "ALTER TABLE" in alt and "NVARCHAR(900)" in alt and "[C]" in alt)


def test_log_retention(ck, logs_dir):
    print("== F8 同步日志保留上限（长期定时不占满磁盘）")
    os.makedirs(logs_dir, exist_ok=True)
    before = {f for f in os.listdir(logs_dir)
              if f.startswith("sync_") and f.endswith(".log")}
    # 生成 305 个假的历史日志，文件名按时间排序
    created = []
    for i in range(305):
        name = f"sync_2000{i:04d}_000000.log"
        p = os.path.join(logs_dir, name)
        with open(p, "w", encoding="utf-8") as f:
            f.write("x")
        created.append(name)
    # 触发一次最小同步（接口不可达会失败，但日志文件已创建，走的是同一段保留逻辑）
    base = "http://127.0.0.1:1"
    db_path = os.path.join(logs_dir, "fid_log.db")
    for p in (db_path, db_path + "-wal", db_path + "-shm"):
        if os.path.exists(p):
            os.remove(p)
    cfg = loop_cfg(base, sqlite_cfg(db_path), "LOG_T", flaky=False)
    logs = []
    eng = SyncEngine(cfg, log=logs.append)
    try:
        eng.run_once()
    except Exception:
        pass
    files = [f for f in os.listdir(logs_dir)
             if f.startswith("sync_") and f.endswith(".log")]
    files.sort()
    ck("F8 已有 305 个旧日志时自动清理，总数 <=300 且保留最新",
       len(files) <= 300 and not any(f in files for f in created[:5])
       and all(f in files for f in created[-5:]))
    # 清理本次测试创建的假日志与同步日志（不碰运行前已存在的日志）
    for f in os.listdir(logs_dir):
        if f.startswith("sync_") and (f not in before or f in created):
            try:
                os.remove(os.path.join(logs_dir, f))
            except OSError:
                pass
    for p in (db_path, db_path + "-wal", db_path + "-shm"):
        try:
            os.remove(p)
        except OSError:
            pass


def main():
    port = free_port()
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    srv.state = {}
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    time.sleep(0.2)

    ck = Checker()
    logs_dir = os.path.join(ROOT, "logs")
    os.makedirs(logs_dir, exist_ok=True)
    pre_logs = set(os.listdir(logs_dir))
    ad = make_adapter("SQL Server", MSSQL)
    ad.connect()
    t_all = time.time()
    try:
        test_fidelity(base, ck, ad, logs_dir)
        if "--no-conn-errors" not in sys.argv:
            test_conn_errors(base, ck)
        test_disconnect(base, ck, ad)
        test_long_loop(base, ck, ad, srv, logs_dir)
        test_incremental(base, ck, srv, logs_dir)
        test_dialects(ck)
        test_log_retention(ck, logs_dir)
    finally:
        for t in ("ST_FID_STATIC", "ST_FID_AUTO", "ST_FID_LONGKEY",
                  "ST_FID_DIS_UPS", "ST_FID_DIS_REF", "ST_FID_LOOP"):
            try:
                drop_table(ad, t)
            except Exception:
                pass
        try:
            ad.close()
        except Exception:
            pass
        srv.shutdown()
        # 清掉本次自测产生的同步日志与临时文件（不碰运行前已有文件）
        for f in os.listdir(logs_dir):
            if f in pre_logs:
                continue
            if f.startswith("sync_") or f.startswith("fid_"):
                try:
                    os.remove(os.path.join(logs_dir, f))
                except OSError:
                    pass
    ok = ck.ok
    print(f"\n结果：{'全部通过' if ok else '存在失败'}（总用时 {time.time() - t_all:.1f}s，"
          f"通过 {sum(ck.res)}/{len(ck.res)} 项）")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())