# -*- coding: utf-8 -*-
"""本地端到端自测：起两个假接口，覆盖「请求方式/鉴权/分页/映射」的不同组合 → 写 SQLite → 校验。

    python docs/selftest_mock.py

场景 A：POST + form + MD5 签名（正文签名 + 时间戳 + 额外字段）+ page/size 分页
        + 展开子数组 items（parent. 取上层字段）+ 静态列映射（嵌套 / 多候选取非空 / 清洗 / @md5 / @row_md5）
        + upsert 幂等 + 批内重复主键合并
场景 B：GET + Bearer + offset/limit + data.list 嵌套记录 + 自动建列 + append 追加
场景 C：POST 原始文本请求体（模板变量）+ API Key 放 query + next_link 翻页 + 嵌套字段自动建列
"""
import hashlib
import json
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app.config import from_dict  # noqa: E402
from app.dbs import make_adapter  # noqa: E402
from app.sync import SyncEngine  # noqa: E402

SECRET = "s3cr3t-key-for-test"
API_KEY = "test-api-key"

ORDER_TOTAL = 40
ITEMS_PER_ORDER = 3


def make_orders_page(page, size):
    """40 个订单，每单 3 个子项；第 1 单故意多一条同 SKU 的重复行（测批内合并）。"""
    orders = []
    start = (page - 1) * size
    for i in range(start, min(start + size, ORDER_TOTAL)):
        items = [
            {"sku": f"sku-{i:03d}-{j}", "qty": j + 1, "amount": (j + 1) * 12.5,
             "remark": "  备注 %d  " % j if j == 0 else ""}
            for j in range(ITEMS_PER_ORDER)
        ]
        if i == 0:
            items.append({"sku": "sku-000-0", "qty": 9, "amount": 112.5, "remark": "覆盖行"})
        rec = {
            "order_no": f"NO{i:04d}",
            "customer_name": f"客户{i}",
            "items": items,
        }
        if i == 2:      # contact 缺失，应回落到 contact_name
            rec["contact_name"] = "备用联系人"
        else:
            rec["contact"] = {"name": f"联系人{i}", "phone": "13800000000"}
        orders.append(rec)
    return {"code": 0, "msg": "ok", "data": {"total": ORDER_TOTAL, "orders": orders}}


ORDERS = [
    {"orderNo": f"NO{i:04d}", "amount": i * 10.5, "status": "PAID",
     "customer": {"name": f"客户{i}", "level": "A"}}
    for i in range(37)
]

RAW_ITEMS = [
    {"code": "A-1", "name": " 第一项 ", "meta": {"score": 10}},
    {"code": "A-2", "name": "第二项", "meta": {"score": 20}},
    {"code": "A-3", "name": "第三项", "meta": {"score": 30}},
]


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

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n).decode("utf-8")
        u = urlparse(self.path)
        if u.path.rstrip("/") == "/api/v1/raw":
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            if q.get("apikey") != "k-123":
                return self._json({"error": "bad key"}, 401)
            try:
                payload = json.loads(raw)
            except ValueError:
                return self._json({"error": "raw body is not json: " + raw[:80]}, 400)
            if payload.get("filter") != "active":
                return self._json({"error": "bad filter"}, 400)
            if q.get("cursor") == "p2":
                return self._json({"items": RAW_ITEMS[2:], "next": None})
            return self._json({"items": RAW_ITEMS[:2], "next": "/api/v1/raw?cursor=p2"})
        form = {k: v[0] for k, v in parse_qs(raw).items()}
        if self.path.rstrip("/") != "/api/orders/query":
            return self._json({"code": 404, "msg": "not found"}, 404)
        want = hashlib.md5((form.get("apiKey", "") + SECRET
                            + form.get("timeStamp", "")).encode("utf-8")).hexdigest()
        if form.get("apiKey") != API_KEY or form.get("sign") != want:
            return self._json({"code": 401, "msg": "签名错误"})
        page = int(form.get("page") or 1)
        size = int(form.get("size") or 20)
        return self._json(make_orders_page(page, size))

    def do_GET(self):
        u = urlparse(self.path)
        if u.path != "/api/v1/orders":
            return self._json({"message": "not found"}, 404)
        if self.headers.get("Authorization") != "Bearer token-abc":
            return self._json({"message": "unauthorized"}, 401)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        off = int(q.get("offset") or 0)
        lim = int(q.get("limit") or 10)
        chunk = ORDERS[off:off + lim]
        return self._json({"success": True, "data": {"list": chunk, "total": len(ORDERS)}})


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def sqlite_cfg(path):
    return {"type": "SQLite", "sqlite_path": path, "host": "", "port": "", "database": "",
            "user": "", "password": "", "schema": "", "charset": "", "tds_version": "",
            "service": "", "oracle_client": ""}


def case_a(base, db_path):
    return from_dict({
        "name": "场景A：POST表单+签名+分页+展开子数组",
        "source": {
            "base_url": base,
            "method": "POST",
            "path": "/api/orders/query",
            "body_type": "form",
            "body": {"status": "ALL"},
            "records_path": "data.orders",
            "response": {"code_path": "code", "success_values": [0, "0"],
                         "message_path": "msg", "total_path": "data.total"},
            "pagination": {"style": "page", "inject": "body", "page_param": "page",
                           "size_param": "size", "start": 1, "page_size": 25,
                           "max_pages": 10, "stop_when_short": True},
            "auth": {"type": "sign", "api_key": API_KEY, "api_secret": SECRET,
                     "sign_algo": "md5",
                     "sign_template": "{api_key}{api_secret}{timestamp}",
                     "sign_name": "sign", "sign_in": "body",
                     "timestamp_name": "timeStamp", "timestamp_in": "body",
                     "timestamp_unit": "ms",
                     "extra_fields": {"apiKey": "{api_key}"}, "extra_in": "body"},
        },
        "transform": {"flatten": True, "keep_raw": False,
                      "expand": {"enabled": True, "path": "items",
                                 "parent_prefix": "parent.", "keep_empty": False}},
        "target": {
            "table": "T_ORDER_ITEM", "write_mode": "upsert",
            "key_columns": ["ORDER_NO", "SKU"], "auto_create": True, "auto_columns": False,
            "batch_size": 20,
            "columns": [
                {"name": "ORDER_NO", "source": "parent.order_no", "type": "str", "length": 40},
                {"name": "CONTACT", "source": "parent.contact.name|parent.contact_name",
                 "type": "str", "length": 80, "transform": ["trim"]},
                {"name": "SKU", "source": "sku|code", "type": "str", "length": 40,
                 "transform": ["upper"]},
                {"name": "QTY", "source": "qty|quantity", "type": "int"},
                {"name": "AMOUNT", "source": "amount", "type": "float"},
                {"name": "REMARK", "source": "remark", "type": "str", "length": 200,
                 "transform": ["trim", "empty_null"]},
                {"name": "ROW_HASH", "source": "@md5:ORDER_NO,SKU", "type": "str", "length": 32},
                {"name": "ALL_HASH", "source": "@row_md5", "type": "str", "length": 32},
                {"name": "SYNCED_AT", "source": "", "const": "{now:%Y-%m-%d %H:%M:%S}",
                 "type": "datetime"},
            ],
        },
        "db": sqlite_cfg(db_path),
        "runtime": {"timeout": 20, "retries": 2, "commit_every": 50},
    })


def case_b(base, db_path):
    return from_dict({
        "name": "场景B：GET+Bearer+offset/limit+自动建列",
        "source": {
            "base_url": base, "method": "GET", "path": "/api/v1/orders",
            "headers": {"Accept": "application/json"},
            "records_path": "data.list",
            "response": {"code_path": "success", "success_values": [True, 1, "true"],
                         "message_path": "message", "total_path": "data.total"},
            "pagination": {"style": "offset", "inject": "query", "offset_param": "offset",
                           "limit_param": "limit", "page_size": 10, "max_pages": 10},
            "auth": {"type": "bearer", "token": "token-abc"},
        },
        "transform": {"flatten": True, "keep_raw": False},
        "target": {"table": "T_ORDER", "write_mode": "append", "auto_create": True,
                   "auto_columns": True, "batch_size": 20},
        "db": sqlite_cfg(db_path),
        "runtime": {"timeout": 20, "retries": 2, "commit_every": 20},
    })


def case_c(base, db_path):
    return from_dict({
        "name": "场景C：POST原始文本+Bearer/APIKey在query+next_link+自动建列",
        "source": {
            "base_url": base, "method": "POST", "path": "/api/v1/raw",
            "body_type": "raw",
            "body_raw": '{"filter": "active", "at": "{now:%Y}"}',
            "records_path": "items",
            "pagination": {"style": "next_link", "next_link_path": "next",
                           "page_size": 2, "max_pages": 5, "stop_when_short": False},
            "auth": {"type": "api_key", "api_key": "k-123",
                     "key_name": "apikey", "key_in": "query"},
        },
        "transform": {"flatten": True, "keep_raw": False},
        "target": {"table": "T_RAW", "write_mode": "append", "auto_create": True,
                   "auto_columns": True},
        "db": sqlite_cfg(db_path),
        "runtime": {"timeout": 20, "retries": 2},
    })


def run(cfg, label):
    logs = []
    eng = SyncEngine(cfg, log=logs.append)
    st = eng.run_once()
    print(f"  {label}: rows={st['rows']} ins={st['inserted']} upd={st['updated']} "
          f"pages={st['pages']} err={st['errors']} cols={st['columns']} {st['elapsed']}s")
    if st["errors"]:
        print("  日志尾部：\n   " + "\n   ".join(logs[-6:]))
    return st


def check(checks, ok, name, cond):
    print(("  [通过] " if cond else "  [失败] ") + name)
    checks.append(cond)
    return ok and cond


def main():
    port = free_port()
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    time.sleep(0.2)

    results = []

    print("== 场景 A：POST 表单 + MD5 签名 + page/size + 展开子数组 + 静态映射 + upsert")
    dba = os.path.join(ROOT, "selftest_a.db")
    if os.path.exists(dba):
        os.remove(dba)
    cfg_a = case_a(base, dba)
    st1 = run(cfg_a, "第一遍")
    st2 = run(cfg_a, "第二遍（幂等）")
    ad = make_adapter("SQLite", sqlite_cfg(dba))
    ad.connect()
    cnt = ad.count("T_ORDER_ITEM")
    ad.close() if hasattr(ad, "close") else None

    import sqlite3
    con = sqlite3.connect(dba)
    # 第 1 单重复 SKU 的覆盖行（后一条 qty=9）应覆盖前一条
    qty_dup = con.execute("SELECT QTY FROM T_ORDER_ITEM WHERE ORDER_NO='NO0000' "
                          "AND SKU='SKU-000-0'").fetchone()
    contact_fb = con.execute("SELECT CONTACT FROM T_ORDER_ITEM WHERE ORDER_NO='NO0002' "
                             "LIMIT 1").fetchone()
    contact_n = con.execute("SELECT CONTACT FROM T_ORDER_ITEM WHERE ORDER_NO='NO0001' "
                            "LIMIT 1").fetchone()
    remark_trim = con.execute("SELECT REMARK FROM T_ORDER_ITEM WHERE ORDER_NO='NO0001' "
                              "AND SKU='SKU-001-0'").fetchone()
    remark_null = con.execute("SELECT REMARK FROM T_ORDER_ITEM WHERE ORDER_NO='NO0001' "
                              "AND SKU='SKU-001-1'").fetchone()
    hashes = con.execute("SELECT ROW_HASH, ALL_HASH, SYNCED_AT FROM T_ORDER_ITEM LIMIT 1").fetchone()
    con.close()

    print(f"  表内行数={cnt}，第1单重复SKU的QTY={qty_dup}，NO0002联系人={contact_fb}")
    check(results, True, "A 抓到全部订单子项（40单×3项 + 1条重复 = 121 行原始数据）",
          st1["rows"] == 121)
    check(results, True, "A 批内重复主键已合并（第一遍新增=120）", st1["inserted"] == 120)
    check(results, True, "A 重复行以后出现的值为准（QTY=9）", qty_dup == (9,))
    check(results, True, "A 多候选取非空：contact.name 优先", contact_n == ("联系人1",))
    check(results, True, "A 多候选取非空：contact 缺失时回落 contact_name",
          contact_fb == ("备用联系人",))
    check(results, True, "A 清洗：trim 生效", remark_trim == ("备注 0",))
    check(results, True, "A 清洗：空串转 NULL", remark_null == (None,))
    check(results, True, "A 哈希列：@md5: 与 @row_md5 均已回填",
          bool(hashes and len(hashes[0] or "") == 32 and len(hashes[1] or "") == 32))
    check(results, True, "A 常量模板列已渲染", bool(hashes and hashes[2] and "-" in hashes[2]))
    check(results, True, "A 二轮无新增（主键幂等）", st2["inserted"] == 0 and st2["updated"] > 0)
    check(results, True, "A 表内仍为 120 行", cnt == 120)

    print("== 场景 B：GET + Bearer + offset/limit + data.list + 自动建列 + append")
    dbb = os.path.join(ROOT, "selftest_b.db")
    if os.path.exists(dbb):
        os.remove(dbb)
    cfg_b = case_b(base, dbb)
    st3 = run(cfg_b, "第一遍")
    st4 = run(cfg_b, "第二遍（append）")
    adb = make_adapter("SQLite", sqlite_cfg(dbb))
    adb.connect()
    cntb = adb.count("T_ORDER")
    adb.close() if hasattr(adb, "close") else None
    con = sqlite3.connect(dbb)
    cols = [r[1] for r in con.execute("PRAGMA table_info(T_ORDER)")]
    val = con.execute("SELECT customer_name, customer_level FROM T_ORDER LIMIT 1").fetchone()
    con.close()
    print(f"  表内行数={cntb}，列={cols}")
    check(results, True, "B 抓到全部 37 条", st3["rows"] == 37)
    check(results, True, "B 自动建列含拍平后的嵌套字段", {"customer_name", "customer_level"} <= set(cols))
    check(results, True, "B 嵌套字段值正确", val == ("客户0", "A"))
    check(results, True, "B append 二轮再入 37 条", st4["rows"] == 37 and cntb == 74)

    print("== 场景 C：POST 原始文本 + API Key 放 query + next_link 下一页链接 + 自动建列")
    dbc = os.path.join(ROOT, "selftest_c.db")
    if os.path.exists(dbc):
        os.remove(dbc)
    cfg_c = case_c(base, dbc)
    st5 = run(cfg_c, "运行")
    adc = make_adapter("SQLite", sqlite_cfg(dbc))
    adc.connect()
    cntc = adc.count("T_RAW")
    adc.close() if hasattr(adc, "close") else None
    con = sqlite3.connect(dbc)
    codes = [r[0] for r in con.execute("SELECT code FROM T_RAW ORDER BY code")]
    score = con.execute("SELECT meta_score FROM T_RAW WHERE code='A-1'").fetchone()
    con.close()
    print(f"  表内行数={cntc}，编码={codes}，meta_score={score}")
    check(results, True, "C 原始文本请求体被服务端正确解析（JSON 可读且字段正确）",
          st5["errors"] == 0 and st5["rows"] == 3)
    check(results, True, "C 按 next_link 翻完两页（2+1=3 行）", cntc == 3 and codes == ["A-1", "A-2", "A-3"])
    check(results, True, "C 自动建列：嵌套字段 meta_score 值正确", score == (10,))

    srv.shutdown()
    for f in (dba, dbb, dbc):
        if os.path.exists(f):
            os.remove(f)
    ok = all(results)
    print("\n结果：" + ("全部通过" if ok else "存在失败"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())