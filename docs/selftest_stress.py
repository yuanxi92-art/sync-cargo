# -*- coding: utf-8 -*-
"""大数据量 / 多轮稳定性自测（可选使用真实 SQL Server，另含 SQLite 与打包版 exe）。

    python docs/selftest_stress.py            # 全部场景（包含 dist 里的 exe，如存在）
    python docs/selftest_stress.py --no-exe   # 不测打包版 exe

场景：
  S1 SQL Server 多主键 upsert：1200 单 × 4 子项（含同批重复 + 跨批重复 + 第 3 轮增量变更新增），连跑 3 轮
  S2 SQL Server 自动建列 + append：12000 条嵌套 JSON（含 6000 字中文长文本），连跑 2 轮
  S3 SQL Server refresh：先写入 2000 条 → 第 3 页持续 500 失败（应回滚保持原数据）
     → 第 2 页一次 500 后恢复（重试应成功）→ 数据变 1500 条（应整体替换）
  S4 SQLite 自动建列 + upsert：12000 条，连跑 2 轮（幂等）
  S6 SQL Server 单主键 upsert：12000 条，连跑 2 轮（批量 UPDATE 路径幂等）
  S5 打包版 exe 命令行：12000 条 append 写 SQL Server（校验打包后的驱动与大批量写入）

默认连接的 SQL Server 可在文件顶部常量里改，或直接用环境变量覆盖：
    STRESS_MSSQL_HOST / STRESS_MSSQL_DB / STRESS_MSSQL_USER / STRESS_MSSQL_PASSWORD
"""
import hashlib
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app.config import from_dict  # noqa: E402
from app.dbs import make_adapter  # noqa: E402
from app.source import SourceError  # noqa: E402
from app.sync import SyncEngine  # noqa: E402

MSSQL = {
    "type": "SQL Server",
    "host": os.environ.get("STRESS_MSSQL_HOST", "localhost"),
    "port": os.environ.get("STRESS_MSSQL_PORT", "1433"),
    "database": os.environ.get("STRESS_MSSQL_DB", "SX_API_TEST"),
    "user": os.environ.get("STRESS_MSSQL_USER", "sxapi"),
    "password": os.environ.get("STRESS_MSSQL_PASSWORD", "YourPassword"),
}

API_KEY = "stress-key"
API_SECRET = "s3cr3t-stress"
BEARER = "token-stress"

N_EVENTS = 12000
LONG_TEXT = "说明" * 3000          # 6000 个汉字，测 NVARCHAR(MAX)/TEXT 大文本列
EVENTS = [
    {
        "id": i,
        "type": ["click", "view", "buy", "scroll"][i % 4],
        "payload": {"source": f"sensor-{i % 13}", "value": i * 0.5,
                    "tags": {"bucket": i % 7}},
        "created_at": "2026-01-01 00:00:00",
        "active": i % 2 == 0,
        "description": LONG_TEXT if i % 100 == 0 else f"第{i}条短说明",
    }
    for i in range(N_EVENTS)
]
EVENT_VALUE_SUM = sum(e["payload"]["value"] for e in EVENTS)


# ---------------------------------------------------------------- 测试数据
def build_orders(ver):
    """订单 + 子项；每 50 单在末尾多一条同 SKU（批内/跨批重复），最后再追加一条跨页重复行。"""
    orders = []
    bump = 10 if ver >= 2 else 0
    base_n = 1200 + (1 if ver >= 2 else 0)
    for i in range(base_n):
        items = [
            {"sku": f"SKU-{i:04d}-{j}", "qty": j + 1 + bump,
             "amount": (j + 1 + bump) * ver * 10, "remark": f"  第{i}单第{j}项  "}
            for j in range(4)
        ]
        if i % 50 == 0 and i < 1200:
            items.append({"sku": f"SKU-{i:04d}-0", "qty": 999 + ver,
                          "amount": (999 + ver) * ver * 10, "remark": "dup"})
        orders.append({"order_no": f"NO{i:04d}",
                       "customer": {"name": f"客户{i}", "level": "A" if i % 2 else "B"},
                       "ver": ver, "items": items})
    orders.append({"order_no": "NO0000",
                   "customer": {"name": "客户0", "level": "B"}, "ver": ver,
                   "items": [{"sku": "SKU-0000-0", "qty": 777 + ver,
                              "amount": (777 + ver) * ver * 10, "remark": "late dup"}]})
    return orders


def expect_orders(ver):
    """按写入顺序用后写覆盖先写，算出最终应落库的唯一键行数与汇总值。"""
    final = {}
    raw = 0
    for o in build_orders(ver):
        for it in o["items"]:
            raw += 1
            final[(o["order_no"], it["sku"].upper())] = (it["qty"], it["amount"], ver)
    return {
        "raw": raw,
        "count": len(final),
        "sum_qty": sum(v[0] for v in final.values()),
        "sum_amount": sum(v[1] for v in final.values()),
        "max_ver": ver,
    }


def build_refresh(ver, n):
    return [{"id": i, "val": i + ver * 100000, "ver": ver, "label": f"行-{i:04d}"} for i in range(n)]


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

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n).decode("utf-8")
        if urlparse(self.path).path.rstrip("/") != "/api/orders":
            return self._json({"code": 404, "msg": "not found"}, 404)
        form = {k: v[0] for k, v in parse_qs(raw).items()}
        want = hashlib.md5((form.get("apiKey", "") + API_SECRET
                            + form.get("timeStamp", "")).encode("utf-8")).hexdigest()
        if form.get("apiKey") != API_KEY or form.get("sign") != want:
            return self._json({"code": 401, "msg": "签名错误"})
        ver = int(form.get("ver") or 1)
        page = int(form.get("page") or 1)
        size = int(form.get("size") or 100)
        orders = build_orders(ver)
        start = (page - 1) * size
        return self._json({"code": 0, "msg": "ok",
                           "data": {"total": len(orders), "orders": orders[start:start + size]}})

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path.rstrip("/") == "/api/events":
            if self.headers.get("Authorization") != "Bearer " + BEARER:
                return self._json({"message": "unauthorized"}, 401)
            off = int(q.get("offset") or 0)
            lim = min(int(q.get("limit") or 100), 5000)
            chunk = EVENTS[off:off + lim]
            return self._json({"success": True, "data": {"list": chunk, "total": len(EVENTS)}})
        if u.path.rstrip("/") == "/api/refresh":
            page = int(q.get("page") or 1)
            size = int(q.get("size") or 500)
            ver = int(q.get("ver") or 1)
            if q.get("fail") == "1" and page == 3:
                return self._json({"code": 500, "msg": "模拟持续故障"}, 500)
            if q.get("transient") == "1" and page == 2:
                st = self.server.state
                if not st.get("transient_hit"):
                    st["transient_hit"] = True
                    return self._json({"code": 503, "msg": "模拟偶发故障"}, 503)
            n = 1500 if ver == 3 else 2000
            rows = build_refresh(ver, n)
            start = (page - 1) * size
            return self._json({"code": 0, "data": {"total": len(rows),
                                                    "list": rows[start:start + size]}})
        return self._json({"message": "not found"}, 404)


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


# ---------------------------------------------------------------- 配置
def sqlite_cfg(path):
    return {"type": "SQLite", "sqlite_path": path, "host": "", "port": "", "database": "",
            "user": "", "password": "", "schema": "", "charset": "", "tds_version": "",
            "service": "", "oracle_client": ""}


def orders_cfg(base, db, table):
    return from_dict({
        "name": "压力S1：多主键upsert+展开子数组+签名分页",
        "source": {
            "base_url": base, "method": "POST", "path": "/api/orders",
            "body_type": "form", "body": {"ver": "1"},
            "records_path": "data.orders",
            "response": {"code_path": "code", "success_values": [0, "0"],
                         "message_path": "msg", "total_path": "data.total"},
            "pagination": {"style": "page", "inject": "body", "page_param": "page",
                           "size_param": "size", "start": 1, "page_size": 350,
                           "max_pages": 20, "stop_when_short": True},
            "auth": {"type": "sign", "api_key": API_KEY, "api_secret": API_SECRET,
                     "sign_algo": "md5", "sign_template": "{api_key}{api_secret}{timestamp}",
                     "sign_name": "sign", "sign_in": "body",
                     "timestamp_name": "timeStamp", "timestamp_in": "body",
                     "timestamp_unit": "ms",
                     "extra_fields": {"apiKey": "{api_key}"}, "extra_in": "body"},
        },
        "transform": {"flatten": True, "expand": {"enabled": True, "path": "items",
                                                   "parent_prefix": "parent."}},
        "target": {
            "table": table, "write_mode": "upsert",
            "key_columns": ["ORDER_NO", "SKU"], "auto_create": True, "auto_columns": False,
            "batch_size": 300,
            "columns": [
                {"name": "ORDER_NO", "source": "parent.order_no", "type": "str", "length": 40},
                {"name": "SKU", "source": "sku", "type": "str", "length": 40,
                 "transform": ["upper"]},
                {"name": "CUSTOMER", "source": "parent.customer.name", "type": "str", "length": 100},
                {"name": "LEVEL", "source": "parent.customer.level", "type": "str", "length": 10},
                {"name": "QTY", "source": "qty", "type": "int"},
                {"name": "AMOUNT", "source": "amount", "type": "float"},
                {"name": "REMARK", "source": "remark", "type": "str", "length": 200,
                 "transform": ["trim"]},
                {"name": "VER", "source": "ver", "type": "int"},
                {"name": "ROW_HASH", "source": "@md5:ORDER_NO,SKU", "type": "str", "length": 32},
                {"name": "SYNCED_AT", "source": "", "const": "{now:%Y-%m-%d %H:%M:%S}",
                 "type": "datetime"},
            ],
        },
        "db": db,
        "runtime": {"timeout": 30, "retries": 2, "retry_backoff": 0.2, "commit_every": 300},
    })


def events_cfg(base, db, table, write_mode="append", key_columns=None, db_type="SQL Server"):
    return from_dict({
        "name": "压力S2：自动建列+分页+大批量",
        "source": {
            "base_url": base, "method": "GET", "path": "/api/events",
            "headers": {"Accept": "application/json"},
            "records_path": "data.list",
            "response": {"code_path": "success", "success_values": [True, 1, "true"],
                         "message_path": "message", "total_path": "data.total"},
            "pagination": {"style": "offset", "inject": "query", "offset_param": "offset",
                           "limit_param": "limit", "offset_start": 0, "page_size": 2000,
                           "max_pages": 20, "stop_when_short": True},
            "auth": {"type": "bearer", "token": BEARER},
        },
        "transform": {"flatten": True, "keep_raw": False},
        "target": {"table": table, "write_mode": write_mode, "key_columns": key_columns or [],
                   "auto_create": True, "auto_columns": True, "batch_size": 1000},
        "db": db,
        "runtime": {"timeout": 30, "retries": 3, "retry_backoff": 0.2, "commit_every": 1000},
    })


def refresh_cfg(base, db, table):
    return from_dict({
        "name": "压力S3：refresh 覆盖写与回滚",
        "source": {
            "base_url": base, "method": "GET", "path": "/api/refresh",
            "params": [{"name": "ver", "value": "1", "enabled": True},
                       {"name": "fail", "value": "", "enabled": True},
                       {"name": "transient", "value": "", "enabled": True}],
            "records_path": "data.list",
            "response": {"code_path": "code", "success_values": [0, "0"]},
            "pagination": {"style": "page", "inject": "query", "page_param": "page",
                           "size_param": "size", "start": 1, "page_size": 500,
                           "max_pages": 10, "stop_when_short": True},
        },
        "transform": {"flatten": True},
        "target": {
            "table": table, "write_mode": "refresh", "key_columns": [],
            "auto_create": True, "auto_columns": False, "batch_size": 200,
            "columns": [
                {"name": "ID", "source": "id", "type": "int"},
                {"name": "VAL", "source": "val", "type": "int"},
                {"name": "VER", "source": "ver", "type": "int"},
                {"name": "LABEL", "source": "label", "type": "str", "length": 100},
            ],
        },
        "db": db,
        "runtime": {"timeout": 15, "retries": 2, "retry_backoff": 0.2, "commit_every": 200},
    })


# ---------------------------------------------------------------- 工具
def set_params(cfg, **kv):
    for item in cfg["source"]["params"]:
        if item["name"] in kv:
            item["value"] = kv[item["name"]]


def run(cfg, label, logs=None):
    logs = logs if logs is not None else []
    st = SyncEngine(cfg, log=logs.append).run_once()
    print(f"  {label}: rows={st['rows']} ins={st['inserted']} upd={st['updated']} "
          f"skip={st['skipped']} err={st['errors']} pages={st['pages']} "
          f"cols={st['columns']} {st['elapsed']}s")
    if st["errors"]:
        print("  日志尾部：\n   " + "\n   ".join(logs[-8:]))
    return st, logs


def drop_table(ad, name):
    try:
        ad.execute(f"IF OBJECT_ID('{name}','U') IS NOT NULL DROP TABLE [{name}]")
        ad.commit()
    except Exception:
        ad.rollback()


class Checker:
    def __init__(self):
        self.res = []

    def __call__(self, name, cond):
        print(("  [通过] " if cond else "  [失败] ") + name)
        self.res.append(bool(cond))

    @property
    def ok(self):
        return all(self.res)


def main():
    use_exe = "--no-exe" not in sys.argv
    port = free_port()
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    srv.state = {}
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    time.sleep(0.2)

    ck = Checker()
    ad = make_adapter("SQL Server", MSSQL)
    ad.connect()
    t_all = time.time()
    try:
        # ------------------------------------------------------------ S1
        print("== S1 SQL Server：多主键 upsert（1200 单×4 子项，含批内/跨批重复）")
        drop_table(ad, "ST_ORDER_ITEM")
        cfg = orders_cfg(base, MSSQL, "ST_ORDER_ITEM")
        exp1 = expect_orders(1)
        cfg["source"]["body"]["ver"] = "1"
        st1, _ = run(cfg, "第1轮 首次写入")
        q = ad.execute("SELECT COUNT(*), SUM(QTY), SUM(AMOUNT), MAX(VER) FROM ST_ORDER_ITEM",
                       fetch=True)[0]
        got1 = (int(q[0]), int(q[1]), float(q[2]), int(q[3]))
        exp1_t = (exp1["count"], exp1["sum_qty"], float(exp1["sum_amount"]), 1)
        print(f"  期望 {exp1_t} 实际 {got1}（原始 {exp1['raw']} 行）")
        ck("S1 首轮新增=唯一键数 4800", st1["inserted"] == 4800 and st1["errors"] == 0)
        ck("S1 首轮落库行数/汇总值/版本正确", got1 == exp1_t)

        st2, _ = run(cfg, "第2轮 同数据幂等")
        q = ad.execute("SELECT COUNT(*), SUM(QTY), SUM(AMOUNT), MAX(VER) FROM ST_ORDER_ITEM",
                       fetch=True)[0]
        got2 = (int(q[0]), int(q[1]), float(q[2]), int(q[3]))
        ck("S1 二轮无新增（inserted=0）且全部命中更新",
           st2["inserted"] == 0 and st2["updated"] >= 4800 and st2["errors"] == 0)
        ck("S1 二轮后落库内容不变", got2 == exp1_t)

        cfg["source"]["body"]["ver"] = "2"
        exp3 = expect_orders(2)
        st3, _ = run(cfg, "第3轮 数据变更+新增1单")
        q = ad.execute("SELECT COUNT(*), SUM(QTY), SUM(AMOUNT), MAX(VER) FROM ST_ORDER_ITEM",
                       fetch=True)[0]
        got3 = (int(q[0]), int(q[1]), float(q[2]), int(q[3]))
        exp3_t = (exp3["count"], exp3["sum_qty"], float(exp3["sum_amount"]), 2)
        print(f"  期望 {exp3_t} 实际 {got3}")
        ck("S1 三轮新增=4（仅新单子项）", st3["inserted"] == 4 and st3["errors"] == 0)
        ck("S1 三轮后 4804 行且汇总值已更新为新版本", got3 == exp3_t)

        # ------------------------------------------------------------ S2
        print("== S2 SQL Server：自动建列 + append（12000 条嵌套 JSON × 2 轮）")
        drop_table(ad, "ST_EVENTS")
        cfg = events_cfg(base, MSSQL, "ST_EVENTS", "append")
        st4, logs4 = run(cfg, "第1轮")
        q = ad.execute("SELECT COUNT(*), COUNT(DISTINCT ID), SUM(PAYLOAD_VALUE) FROM ST_EVENTS",
                       fetch=True)[0]
        cnt, dis, sval = int(q[0]), int(q[1]), float(q[2])
        cols = {c["name"].lower() for c in ad.list_columns("ST_EVENTS")}
        print(f"  行数={cnt} 去重ID={dis} 值合计={sval:.1f} 列={sorted(cols)}")
        ck("S2 首轮 12000 行、ID 全不重复", cnt == 12000 and dis == 12000 and st4["errors"] == 0)
        ck("S2 嵌套字段已拍平建列", {"payload_source", "payload_value", "payload_tags_bucket"} <= cols)
        ck("S2 数值汇总正确", abs(sval - EVENT_VALUE_SUM) < 1e-3)
        long_len = ad.execute("SELECT MAX(LEN(DESCRIPTION)) FROM ST_EVENTS", fetch=True)[0][0]
        desc100 = ad.execute("SELECT DESCRIPTION FROM ST_EVENTS WHERE ID = 100",
                             fetch=True)[0][0]
        ck("S2 超长中文文本列完整写入（6000 字不截断）",
           int(long_len) == len(LONG_TEXT) and desc100 == EVENTS[100]["description"])

        st5, _ = run(cfg, "第2轮（append 追加）")
        q = ad.execute("SELECT COUNT(*), COUNT(DISTINCT ID) FROM ST_EVENTS", fetch=True)[0]
        print(f"  两轮后行数={q[0]} 去重ID={q[1]}")
        ck("S2 二轮追加后 24000 行", int(q[0]) == 24000 and st5["inserted"] == 12000
           and st5["errors"] == 0)

        # ------------------------------------------------------------ S3
        print("== S3 SQL Server：refresh 覆盖写 / 失败回滚 / 偶发失败重试 / 数据变少")
        drop_table(ad, "ST_REFRESH")
        cfg = refresh_cfg(base, MSSQL, "ST_REFRESH")
        st, _ = run(cfg, "第1轮 写入2000条")
        q = ad.execute("SELECT COUNT(*), MAX(VER), SUM(VAL), MIN(VAL) FROM ST_REFRESH", fetch=True)[0]
        seed = (int(q[0]), int(q[1]), int(q[2]), int(q[3]))
        ck("S3 首轮 2000 条 ver=1", seed == (2000, 1, sum(i + 100000 for i in range(2000)), 100000))

        set_params(cfg, ver="2", fail="1")
        logs = []
        failed = False
        try:
            SyncEngine(cfg, log=logs.append).run_once()
        except SourceError as e:
            failed = True
            print(f"  预期失败：{e}")
        q = ad.execute("SELECT COUNT(*), MAX(VER), SUM(VAL), MIN(VAL) FROM ST_REFRESH", fetch=True)[0]
        after_fail = (int(q[0]), int(q[1]), int(q[2]), int(q[3]))
        ck("S3 第3页持续500 → 抛错失败", failed)
        ck("S3 失败后目标表回滚保持原 2000 条 ver=1 原值", after_fail == seed)
        ck("S3 失败日志有记录", any("同步失败" in x for x in logs))

        srv.state.clear()
        set_params(cfg, ver="4", fail="", transient="1")
        st, _ = run(cfg, "第3轮 第2页偶发503一次（应重试成功）")
        q = ad.execute("SELECT COUNT(*), MAX(VER), SUM(VAL), MIN(VAL) FROM ST_REFRESH", fetch=True)[0]
        got = (int(q[0]), int(q[1]), int(q[2]), int(q[3]))
        exp4 = (2000, 4, sum(i + 400000 for i in range(2000)), 400000)
        ck("S3 偶发失败重试后成功、数据完整替换为 ver=4", got == exp4 and st["errors"] == 0)

        set_params(cfg, ver="3", fail="", transient="")
        st, _ = run(cfg, "第4轮 数据变成1500条")
        q = ad.execute("SELECT COUNT(*), MAX(VER), SUM(VAL), MIN(VAL) FROM ST_REFRESH", fetch=True)[0]
        got = (int(q[0]), int(q[1]), int(q[2]), int(q[3]))
        exp3 = (1500, 3, sum(i + 300000 for i in range(1500)), 300000)
        ck("S3 覆盖写后只剩新 1500 条 ver=3（旧数据没残留）", got == exp3 and st["inserted"] == 1500)

        # ------------------------------------------------------------ S4
        print("== S4 SQLite：自动建列 + upsert（12000 条 × 2 轮）")
        db_path = os.path.join(ROOT, "logs", "stress_sqlite.db")
        if os.path.exists(db_path):
            os.remove(db_path)
        cfg = events_cfg(base, sqlite_cfg(db_path), "EVENTS_SQLITE", "upsert", ["ID"], "SQLite")
        st6, _ = run(cfg, "第1轮")
        st7, _ = run(cfg, "第2轮 幂等")
        sad = make_adapter("SQLite", sqlite_cfg(db_path))
        sad.connect()
        q = sad.execute("SELECT COUNT(*), SUM(PAYLOAD_VALUE), MAX(ID), MAX(LENGTH(DESCRIPTION)) "
                        "FROM EVENTS_SQLITE", fetch=True)[0]
        dsc = sad.execute("SELECT DESCRIPTION FROM EVENTS_SQLITE WHERE ID = 100",
                          fetch=True)[0][0]
        sad.close()
        print(f"  行数={q[0]} 值合计={q[1]:.1f} 最大ID={q[2]} 最长文本={q[3]}")
        ck("S4 首轮 12000 行", st6["inserted"] == 12000 and st6["errors"] == 0)
        ck("S4 二轮全部走更新（无重复）", st7["inserted"] == 0 and st7["updated"] == 12000
           and st7["errors"] == 0)
        ck("S4 表内 12000 行且数值汇总正确",
           int(q[0]) == 12000 and abs(float(q[1]) - EVENT_VALUE_SUM) < 1e-3 and int(q[2]) == 11999)
        ck("S4 超长中文文本完整写入", int(q[3]) == len(LONG_TEXT)
           and dsc == EVENTS[100]["description"])
        try:
            os.remove(db_path)
        except OSError:
            pass

        # ------------------------------------------------------------ S6
        print("== S6 SQL Server：单主键 upsert（12000 条 × 2 轮，批量 UPDATE 路径）")
        drop_table(ad, "ST_EVENTS_UPSERT")
        cfg = events_cfg(base, MSSQL, "ST_EVENTS_UPSERT", "upsert", ["ID"])
        st8, _ = run(cfg, "第1轮")
        st9, _ = run(cfg, "第2轮 幂等")
        q = ad.execute("SELECT COUNT(*), SUM(PAYLOAD_VALUE), MAX(ID) FROM ST_EVENTS_UPSERT",
                       fetch=True)[0]
        print(f"  行数={q[0]} 值合计={float(q[1]):.1f} 最大ID={q[2]}")
        ck("S6 首轮 12000 新增", st8["inserted"] == 12000 and st8["errors"] == 0)
        ck("S6 二轮 12000 全部走更新、无重复", st9["inserted"] == 0 and st9["updated"] == 12000
           and st9["errors"] == 0)
        ck("S6 表内 12000 行汇总正确",
           int(q[0]) == 12000 and abs(float(q[1]) - EVENT_VALUE_SUM) < 1e-3 and int(q[2]) == 11999)

        # ------------------------------------------------------------ S5
        exe = os.path.join(ROOT, "dist", "通用接口同步工具", "通用接口同步工具.exe")
        if use_exe and os.path.exists(exe):
            print("== S5 打包版 exe：12000 条 append 写 SQL Server")
            drop_table(ad, "ST_EXE_EVENTS")
            cfg_path = os.path.join(ROOT, "logs", "stress_exe_cfg.json")
            cfg = events_cfg(base, MSSQL, "ST_EXE_EVENTS", "append")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
            dist_log = os.path.join(os.path.dirname(exe), "logs", "cli_last.txt")
            if os.path.exists(dist_log):
                os.remove(dist_log)
            t0 = time.time()
            rc = subprocess.run([exe, "--cli", "--config", cfg_path, "--run"],
                                timeout=300).returncode
            took = time.time() - t0
            tail = ""
            if os.path.exists(dist_log):
                with open(dist_log, "r", encoding="utf-8", errors="replace") as f:
                    tail = f.read()[-400:]
            q = ad.execute("SELECT COUNT(*), COUNT(DISTINCT ID) FROM ST_EXE_EVENTS", fetch=True)[0]
            print(f"  exe 退出码={rc} 用时={took:.1f}s 库内行数={q[0]}/{q[1]}")
            print("  cli_last 尾部：" + tail.strip().splitlines()[-1] if tail.strip() else "（无日志）")
            ck("S5 exe 正常退出、写入 12000 行", rc == 0 and int(q[0]) == 12000 and int(q[1]) == 12000)
            try:
                os.remove(cfg_path)
            except OSError:
                pass
        elif use_exe:
            print("== S5 跳过：未找到打包版 exe")
    finally:
        for t in ("ST_ORDER_ITEM", "ST_EVENTS", "ST_REFRESH", "ST_EXE_EVENTS", "ST_EVENTS_UPSERT"):
            try:
                drop_table(ad, t)
            except Exception:
                pass
        try:
            ad.close()
        except Exception:
            pass
        srv.shutdown()

    ok = ck.ok
    print(f"\n结果：{'全部通过' if ok else '存在失败'}（总用时 {time.time() - t_all:.1f}s，"
          f"通过 {sum(ck.res)}/{len(ck.res)} 项）")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())