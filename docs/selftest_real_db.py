# -*- coding: utf-8 -*-
"""真实 MySQL / Oracle 稳定性测试（第 4 轮）：
连接与重连、逐行数据保真、自动建列、超长主键、大数据量 append/upsert、
偶发 503 重试的多轮循环、增量游标、事务回滚、连接失败快速报错、表清理。

    python docs/selftest_real_db.py
可用环境变量覆盖连接：
    STRESS_MYSQL_HOST/PORT/DB/USER/PASSWORD
    STRESS_ORACLE_HOST/PORT/SERVICE/USER/PASSWORD
"""
import json
import os
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "docs"))

from app.config import from_dict  # noqa: E402
from app.dbs import DbError, make_adapter  # noqa: E402
from selftest_fidelity import (FID_AUTO_COLS, FID_ROWS, FID_STATIC_COLS, Handler,  # noqa: E402
                               compare_table, expected_auto, expected_static,
                               fid_auto_cfg, fid_static_cfg, inc_param_cfg,
                               longkey_cfg, loop_cfg, run_sync, set_param)
from selftest_stress import Checker, free_port  # noqa: E402

MYSQL = {
    "type": "MySQL",
    "host": os.environ.get("STRESS_MYSQL_HOST", "127.0.0.1"),
    "port": os.environ.get("STRESS_MYSQL_PORT", "3306"),
    "database": os.environ.get("STRESS_MYSQL_DB", "sxapi_test"),
    "user": os.environ.get("STRESS_MYSQL_USER", "sxapi"),
    "password": os.environ.get("STRESS_MYSQL_PASSWORD", "YourPassword"),
    "charset": "utf8mb4",
    "login_timeout": 5,
    "timeout": 30,
}
ORACLE = {
    "type": "Oracle",
    "host": os.environ.get("STRESS_ORACLE_HOST", "127.0.0.1"),
    "port": os.environ.get("STRESS_ORACLE_PORT", "1521"),
    "service": os.environ.get("STRESS_ORACLE_SERVICE", "FREEPDB1.localdomain"),
    "database": "",
    "user": os.environ.get("STRESS_ORACLE_USER", "SXAPI"),
    "password": os.environ.get("STRESS_ORACLE_PASSWORD", "YourPassword"),
    "oracle_client": "",
}

TABLES = {
    "MySQL": ["ST_MY_FID_STATIC", "ST_MY_FID_AUTO", "ST_MY_LONGKEY", "ST_MY_BULK",
              "ST_MY_BULK_APP", "ST_MY_ROLLBACK", "ST_MY_REFRESH", "ST_MY_LOOP",
              "ST_MY_INC"],
    "Oracle": ["ST_ORA_FID_STATIC", "ST_ORA_FID_AUTO", "ST_ORA_LONGKEY", "ST_ORA_BULK",
               "ST_ORA_BULK_APP", "ST_ORA_ROLLBACK", "ST_ORA_REFRESH", "ST_ORA_LOOP",
               "ST_ORA_INC"],
}


class BadHandler(Handler):
    def do_GET(self):
        u = urlparse(self.path)
        path = u.path.rstrip("/")
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if path == "/api/goodrows":
            rows = [{"id": i + 1, "val": i + 1, "label": f"L{i:04d}"} for i in range(5)]
            return self._json({"ok": True, "data": {"list": rows, "total": len(rows)}})
        if path == "/api/badrows":
            rows = [{"id": i + 1, "val": i + 1, "label": f"L{i:04d}"} for i in range(300)]
            idx = int(q.get("bad_at") or 120)
            if idx >= 0:
                rows[idx]["label"] = "超长标签" * 15   # 60 字符，列宽只有 10
            return self._json({"ok": True, "data": {"list": rows, "total": len(rows)}})
        return super().do_GET()


def drop_table(ad, name):
    try:
        ad.execute(f"DROP TABLE {ad.quote_table(name)}")
        ad.commit()
    except Exception:
        try:
            ad.rollback()
        except Exception:
            pass


def rows_cfg(base, db, table, mode, path, param_name=None, param_val=None,
             batch_size=50, commit_every=1000, auto_columns=False):
    src = {
        "base_url": base, "method": "GET", "path": path,
        "records_path": "data.list",
        "response": {"code_path": "ok", "success_values": [True],
                     "total_path": "data.total"},
        "pagination": {"style": "none"},
        "auth": {"type": "none"},
    }
    if param_name:
        src["params"] = [{"name": param_name, "value": str(param_val), "enabled": True}]
    return from_dict({
        "name": f"回滚-{table}-{mode}",
        "source": src,
        "transform": {"flatten": True},
        "target": {
            "table": table, "write_mode": mode,
            "key_columns": [] if mode != "upsert" else ["ID"],
            "auto_create": True, "auto_columns": auto_columns, "batch_size": batch_size,
            "columns": [
                {"name": "ID", "source": "id", "type": "int"},
                {"name": "VAL", "source": "val", "type": "int"},
                {"name": "LABEL", "source": "label", "type": "str", "length": 10},
            ],
        },
        "db": db,
        "runtime": {"timeout": 15, "retries": 1, "retry_backoff": 0.1,
                    "commit_every": commit_every},
    })


def bulk_cfg(base, db, table, mode, page_size=300, batch_size=300, commit_every=600):
    return from_dict({
        "name": f"批量-{table}-{mode}",
        "source": {
            "base_url": base, "method": "GET", "path": "/api/flaky",
            "params": [{"name": "ver", "value": "1", "enabled": True}],
            "records_path": "data.list",
            "response": {"code_path": "ok", "success_values": [True],
                         "total_path": "data.total"},
            "pagination": {"style": "page", "inject": "query", "page_param": "page",
                           "size_param": "size", "start": 1, "page_size": page_size,
                           "max_pages": 20, "stop_when_short": True},
            "auth": {"type": "none"},
        },
        "transform": {"flatten": True},
        "target": {
            "table": table, "write_mode": mode,
            "key_columns": ["ID"] if mode == "upsert" else [],
            "auto_create": True, "auto_columns": False, "batch_size": batch_size,
            "columns": [
                {"name": "ID", "source": "id", "type": "int"},
                {"name": "VAL", "source": "val", "type": "int"},
                {"name": "VER", "source": "ver", "type": "int"},
                {"name": "LABEL", "source": "label", "type": "str", "length": 50},
            ],
        },
        "db": db,
        "runtime": {"timeout": 20, "retries": 2, "retry_backoff": 0.2,
                    "commit_every": commit_every},
    })


def one_val(ad, sql, params=None):
    r = ad.execute(sql, params, fetch=True)
    return r[0] if r else (None,)


def check_tables(ck, base, db, tag, logs_dir, srv, ad):
    print(f"\n========== {tag} 真实数据库测试 ==========")
    # G0 连接与元信息
    ver = ad.server_version()
    ck(f"G0 {tag} 连接成功并返回版本（{ver[:40]}）", bool(ver) and len(ver) > 3)
    if tag == "MySQL":
        r = one_val(ad, "SELECT VERSION(), @@character_set_database, @@port")
        ck("G0 MySQL 版本 8.4.9 / 库字符集 utf8mb4 / 端口 3306",
           str(r[0]).startswith("8.4") and str(r[1]).lower() == "utf8mb4" and int(r[2]) == 3306)
    else:
        r = one_val(ad, "SELECT value FROM nls_database_parameters WHERE parameter = 'NLS_CHARACTERSET'")
        ck(f"G0 Oracle 字符集 AL32UTF8（{r[0]}）", str(r[0]).upper() == "AL32UTF8")

    # G1 静态映射保真（24 行 × 2 轮）
    print(f"== {tag} G1 静态映射逐行保真 + 二轮幂等")
    t_static, t_auto, t_long = (TABLES[tag][0], TABLES[tag][1], TABLES[tag][2])
    drop_table(ad, t_static)
    cfg = fid_static_cfg(base, db, t_static)
    st1, logs1 = run_sync(cfg, f"{tag} 静态 第1轮")
    st2, logs2 = run_sync(cfg, f"{tag} 静态 第2轮")
    exp_static = [expected_static(r) for r in sorted(FID_ROWS, key=lambda x: x["key"])]
    bad = compare_table(ad, t_static, FID_STATIC_COLS, exp_static)
    ck(f"{tag} G1 静态映射 48 列值逐行完全一致（引号/换行/emoji/𠮷/前导零/大整数/长文本）",
       not bad and st1["errors"] == 0 and st2["errors"] == 0)
    if bad:
        print("  差异：" + "；".join(bad[:8]))
        print("  第1轮日志尾：\n   " + "\n   ".join(logs1[-8:]))
        print("  第2轮日志尾：\n   " + "\n   ".join(logs2[-8:]))
    ck(f"{tag} G1 静态映射 二轮幂等（首轮 24 新增，次轮 24 更新 0 新增）",
       st1["inserted"] == 24 and st2["inserted"] == 0 and st2["updated"] == 24)
    meta = {c["name"].upper(): c for c in ad.list_columns(t_static)}
    l15, l8 = meta.get("LONG1500", {}), meta.get("LONG8000", {})
    if tag == "MySQL":
        len_ok = (str(l15.get("type", "")).lower() == "longtext" or
                  (str(l15.get("type", "")).lower() == "varchar" and
                   int(l15.get("length") or 0) == 1500))
        len_desc = f"LONG1500={l15.get('type')}({l15.get('length')})"
    else:
        len_ok = (str(l15.get("type", "")).lower() == "clob" or
                  (str(l15.get("type", "")).lower() == "varchar2" and
                   int(l15.get("length") or 0) == 1500))
        len_desc = f"LONG1500={l15.get('type')}({l15.get('length')})"
    ck(f"{tag} G1 建表按配置长度：{len_desc}，KEY={meta.get('KEY', {}).get('length')}",
       len_ok and int(meta.get("KEY", {}).get("length") or 0) == 40)
    expect_l8 = ("longtext",) if tag == "MySQL" else ("clob",)
    ck(f"{tag} G1 长文本列按数据库方言选大类型（{l8.get('type')}）",
       str(l8.get("type", "")).lower() in expect_l8)

    # G2 自动建列
    print(f"== {tag} G2 自动建列逐行保真 + 二轮幂等")
    drop_table(ad, t_auto)
    cfg = fid_auto_cfg(base, db, t_auto)
    st1, logs1 = run_sync(cfg, f"{tag} 自动 第1轮")
    st2, logs2 = run_sync(cfg, f"{tag} 自动 第2轮")
    exp_auto = [expected_auto(r) for r in sorted(FID_ROWS, key=lambda x: x["key"])]
    bad = compare_table(ad, t_auto, FID_AUTO_COLS, exp_auto)
    ck(f"{tag} G2 自动建列 20 列逐行完全一致（前导零/20位数字/布尔/嵌套拍平/1500与8000字）",
       not bad and st1["errors"] == 0 and st2["errors"] == 0)
    if bad:
        print("  差异：" + "；".join(bad[:8]))
        print("  第1轮日志尾：\n   " + "\n   ".join(logs1[-8:]))
        print("  第2轮日志尾：\n   " + "\n   ".join(logs2[-8:]))
    ck(f"{tag} G2 自动建列 二轮幂等（首轮 24 新增，次轮 24 更新）",
       st1["inserted"] == 24 and st2["inserted"] == 0 and st2["updated"] == 24)
    meta2 = {c["name"].lower(): c for c in ad.list_columns(t_auto)}
    zt = str(meta2.get("zero", {}).get("type", "")).lower()
    ck(f"{tag} G2 自动建列 zero/code/bigcode 为字符类型（{zt}）而非数字，前导零不丢",
       ("char" in zt or zt in ("text", "clob", "longtext")) and
       not any(k in zt for k in ("int", "number", "decimal")))

    # G3 500 字符超长主键 upsert
    print(f"== {tag} G3 500 字符主键 upsert")
    drop_table(ad, t_long)
    cfg = longkey_cfg(base, db, t_long)
    st1, _ = run_sync(cfg, f"{tag} 超长键 第1轮")
    cfg["source"]["params"].append({"name": "ver", "value": "2", "enabled": True})
    st2, _ = run_sync(cfg, f"{tag} 超长键 第2轮")
    meta = {c["name"].upper(): c for c in ad.list_columns(t_long)}
    rows = ad.execute(f"SELECT {ad.quote('KEY')}, VAL FROM {ad.quote_table(t_long)}", fetch=True)
    ck(f"{tag} G3 KEY 列按 600 长度建表、500 字符键二轮命中更新且值正确",
       int(meta.get("KEY", {}).get("length") or 0) == 600
       and st1["inserted"] == 1 and st2["inserted"] == 0 and st2["updated"] == 1
       and len(rows) == 1 and len(rows[0][0]) == 500 and int(rows[0][1]) == 200)

    # G4 大数据量 append（900 行 × 2 轮 = 1800 行）
    print(f"== {tag} G4 900 行 × 2 轮 append（1800 行）")
    t_app = TABLES[tag][4]
    drop_table(ad, t_app)
    cfg = bulk_cfg(base, db, t_app, "append")
    t0 = time.time()
    st1, logs1 = run_sync(cfg, f"{tag} 大批 append 第1轮")
    set_param(cfg, "ver", "2")
    st2, logs2 = run_sync(cfg, f"{tag} 大批 append 第2轮")
    r = one_val(ad, f"SELECT COUNT(*), COUNT(DISTINCT {ad.quote('ID')}), "
                    f"SUM({ad.quote('VAL')}), MIN({ad.quote('VER')}), MAX({ad.quote('VER')}) "
                    f"FROM {ad.quote_table(t_app)}")
    grp = ad.execute(f"SELECT {ad.quote('VER')}, COUNT(*), SUM({ad.quote('VAL')}) "
                     f"FROM {ad.quote_table(t_app)} GROUP BY {ad.quote('VER')} "
                     f"ORDER BY {ad.quote('VER')}", fetch=True)
    sum1 = sum(i + 100 for i in range(900))
    sum2 = sum(i + 200 for i in range(900))
    ck(f"{tag} G4 1800 行 append 无丢失（count={r[0]}, 每轮各900行, sum={r[2]}, "
       f"{time.time() - t0:.1f}s）",
       st1["errors"] == 0 and st2["errors"] == 0 and st1["rows"] == 900 and st2["rows"] == 900
       and int(r[0]) == 1800 and int(r[1]) == 900 and int(r[2]) == sum1 + sum2
       and int(r[3]) == 1 and int(r[4]) == 2
       and [(int(x[0]), int(x[1]), int(x[2])) for x in grp] ==
       [(1, 900, sum1), (2, 900, sum2)])
    if st1["errors"] or st2["errors"]:
        print("  日志尾：\n   " + "\n   ".join((logs1 + logs2)[-10:]))

    # G5 大数据量 upsert（900 行 × 3 轮，每轮更新全部值）
    print(f"== {tag} G5 900 行 × 3 轮 upsert")
    t_up = TABLES[tag][3]
    drop_table(ad, t_up)
    cfg = bulk_cfg(base, db, t_up, "upsert")
    t0 = time.time()
    sts = []
    for ver in (1, 2, 3):
        set_param(cfg, "ver", str(ver))
        st, logs = run_sync(cfg, f"{tag} 大批 upsert ver={ver}")
        sts.append(st)
        if st["errors"]:
            print("  日志尾：\n   " + "\n   ".join(logs[-10:]))
    r = one_val(ad, f"SELECT COUNT(*), COUNT(DISTINCT {ad.quote('ID')}), "
                    f"SUM({ad.quote('VAL')}), MIN({ad.quote('VAL')}), MAX({ad.quote('VAL')}), "
                    f"MIN({ad.quote('LABEL')}), MAX({ad.quote('LABEL')}) "
                    f"FROM {ad.quote_table(t_up)}")
    exp_sum = sum(i + 300 for i in range(900))
    ck(f"{tag} G5 三轮 upsert 后仍 900 行、无重复、无旧值残留（sum={r[2]}, {time.time() - t0:.1f}s）",
       all(s["errors"] == 0 for s in sts) and [s["rows"] for s in sts] == [900, 900, 900]
       and sts[0]["inserted"] == 900 and sts[1]["updated"] == 900 and sts[2]["updated"] == 900
       and int(r[0]) == 900 and int(r[1]) == 900 and int(r[2]) == exp_sum
       and int(r[3]) == 300 and int(r[4]) == 1199
       and str(r[5]) == "V3-0000" and str(r[6]) == "V3-0899")

    # G6 偶发 503 重试的多轮循环（6 轮 × 300 行）
    print(f"== {tag} G6 定时多轮循环（6 轮 × 300 行，每轮第2页注入 503 重试）")
    t_loop = TABLES[tag][7]
    drop_table(ad, t_loop)
    cfg = loop_cfg(base, db, t_loop, flaky=True)
    th0 = len([t for t in threading.enumerate() if t.is_alive()])
    t0 = time.time()
    sts, ok_all = [], True
    for rnd in range(1, 7):
        set_param(cfg, "round", str(rnd))
        st, logs = run_sync(cfg, f"{tag} 循环 round={rnd}")
        sts.append(st)
        if st["errors"] or st["rows"] != 300:
            ok_all = False
            print("  日志尾：\n   " + "\n   ".join(logs[-8:]))
            break
    r = one_val(ad, f"SELECT COUNT(*), SUM({ad.quote('VAL')}), MAX({ad.quote('ROUND')}) "
                    f"FROM {ad.quote_table(t_loop)}")
    th1 = len([t for t in threading.enumerate() if t.is_alive()])
    exp_sum = 300 * 6000 + sum(range(300))
    ck(f"{tag} G6 6 轮含 503 重试全部成功，最终 300 行且为最后一轮值（{time.time() - t0:.1f}s）",
       ok_all and len(sts) == 6 and int(r[0]) == 300 and int(r[1]) == exp_sum and int(r[2]) == 6)
    ck(f"{tag} G6 多轮运行无线程泄漏（前 {th0} / 后 {th1}）", th1 <= th0 + 1)

    # G7 增量游标 param
    print(f"== {tag} G7 增量 param 游标推进")
    t_inc = TABLES[tag][8]
    drop_table(ad, t_inc)
    state = os.path.join(logs_dir, f"real_inc_{tag}.json")
    if os.path.exists(state):
        os.remove(state)
    cfg = inc_param_cfg(base, db, t_inc, state)
    srv.state["inc_extra"] = False

    def st_val():
        try:
            with open(state, "r", encoding="utf-8") as f:
                return str((json.load(f) or {}).get("last_value"))
        except (OSError, ValueError):
            return ""

    s1, _ = run_sync(cfg, f"{tag} 增量第1轮")
    v1 = st_val()
    qlen = len(srv.state.get("inc_queries", []))
    s2, _ = run_sync(cfg, f"{tag} 增量第2轮")
    q2 = srv.state["inc_queries"][qlen:]
    v2 = st_val()
    srv.state["inc_extra"] = True
    s3, _ = run_sync(cfg, f"{tag} 增量第3轮")
    v3 = st_val()
    s4, _ = run_sync(cfg, f"{tag} 增量第4轮")
    v4 = st_val()
    cnt = int(one_val(ad, f"SELECT COUNT(*) FROM {ad.quote_table(t_inc)}")[0])
    ck(f"{tag} G7 增量 100→0→5→0，游标 04-11→04-16 不回退，表内 105 行",
       s1["rows"] == 100 and s2["rows"] == 0 and s3["rows"] == 5 and s4["rows"] == 0
       and all(x["errors"] == 0 for x in (s1, s2, s3, s4))
       and v1 == "2026-04-11" and v2 == "2026-04-11" and v3 == "2026-04-16" and v4 == "2026-04-16"
       and q2 and all(x == "2026-04-11" for x in q2) and cnt == 105)
    srv.state["inc_extra"] = False
    try:
        os.remove(state)
    except OSError:
        pass

    # G8 事务回滚：append 中途失败整轮回滚；refresh 中途失败保持旧数据
    print(f"== {tag} G8 写入失败事务回滚（append 全回滚 / refresh 保留旧数据）")
    t_rb, t_rf = TABLES[tag][5], TABLES[tag][6]
    drop_table(ad, t_rb)
    cfg = rows_cfg(base, db, t_rb, "append", "/api/badrows", "bad_at", "120")
    failed = False
    msg = ""
    try:
        run_sync(cfg, f"{tag} append 中途失败")
    except Exception as e:
        failed, msg = True, str(e)
    cnt_rb = int(one_val(ad, f"SELECT COUNT(*) FROM {ad.quote_table(t_rb)}")[0])
    ck(f"{tag} G8 append 第 3 批超长报错后整轮回滚（前 100 行也不残留，count={cnt_rb}）",
       failed and cnt_rb == 0 and ("超长" in msg or "Data too long" in msg or "ORA-12899" in msg
                                  or "1406" in msg or "执行失败" in msg))
    if not failed:
        print("  未按预期失败！")

    drop_table(ad, t_rf)
    cfg = rows_cfg(base, db, t_rf, "append", "/api/goodrows")
    st_ok, _ = run_sync(cfg, f"{tag} refresh 预置 5 行")
    cfg = rows_cfg(base, db, t_rf, "refresh", "/api/badrows", "bad_at", "120")
    failed = False
    msg = ""
    try:
        run_sync(cfg, f"{tag} refresh 中途失败")
    except Exception as e:
        failed, msg = True, str(e)
    rows = ad.execute(f"SELECT {ad.quote('ID')}, {ad.quote('LABEL')} FROM {ad.quote_table(t_rf)} "
                      f"ORDER BY {ad.quote('ID')}", fetch=True)
    ck(f"{tag} G8 refresh 清空后中途失败自动回滚，原 5 行原样保留",
       st_ok["rows"] == 5 and st_ok["errors"] == 0 and failed and len(rows) == 5
       and [int(x[0]) for x in rows] == [1, 2, 3, 4, 5]
       and [str(x[1]) for x in rows] == [f"L{i:04d}" for i in range(5)])
    if not failed:
        print("  refresh 未按预期失败！")


def test_conn_and_reconnect(ck, tag, db):
    print(f"\n== {tag} 连接失败快速报错与断线重连")
    # 错误密码
    bad = dict(db, password="TotallyWrongPwd!2026")
    t = time.time()
    failed, msg = False, ""
    try:
        a = make_adapter(tag, bad)
        a.connect()
        a.close()
    except DbError as e:
        failed, msg = True, str(e)
    dt = time.time() - t
    print(f"  错误密码：{dt:.1f}s -> {msg[:110]}")
    ck(f"{tag} 错误密码快速失败且为 DbError（{dt:.1f}s）", failed and dt < 12 and len(msg) > 5)

    # 错误库名/服务名
    if tag == "MySQL":
        bad = dict(db)
        bad["database"] = "sxapi_no_such_db_xyz"
    else:
        bad = dict(db)
        bad["service"] = "NO_SUCH_PDB_XYZ"
        bad["database"] = ""
    t = time.time()
    failed, msg = False, ""
    try:
        a = make_adapter(tag, bad)
        a.connect()
        a.close()
    except DbError as e:
        failed, msg = True, str(e)
    dt = time.time() - t
    print(f"  错误库/服务名：{dt:.1f}s -> {msg[:110]}")
    ck(f"{tag} 错误库/服务名快速失败且为 DbError（{dt:.1f}s）", failed and dt < 12 and len(msg) > 5)

    # 不可达端口
    bad = dict(db)
    bad["port"] = str(free_port())
    if tag == "MySQL":
        bad["login_timeout"] = 2
    t = time.time()
    failed, msg = False, ""
    try:
        a = make_adapter(tag, bad)
        a.connect()
        a.close()
    except DbError as e:
        failed, msg = True, str(e)
    dt = time.time() - t
    print(f"  端口不可达：{dt:.1f}s -> {msg[:110]}")
    ck(f"{tag} 端口不可达快速失败且为 DbError（{dt:.1f}s）", failed and dt < 12 and len(msg) > 5)

    # 断线重连
    a = make_adapter(tag, db)
    a.connect()
    v1 = a.server_version()
    try:
        a.conn.close()
    except Exception:
        pass
    ok_re = False
    v2 = ""
    try:
        a.ping_check()
        v2 = a.server_version()
        ok_re = bool(v2)
    except Exception as e:
        v2 = f"ERR {e}"
    finally:
        a.close()
    ck(f"{tag} 底层连接被关闭后 ping_check 自动重连成功（{str(v2)[:30]}）",
       bool(v1) and ok_re and ("Oracle" in str(v2) or str(v2).startswith("8.")))


def main():
    port = free_port()
    srv = ThreadingHTTPServer(("127.0.0.1", port), BadHandler)
    srv.state = {}
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    time.sleep(0.2)

    ck = Checker()
    logs_dir = os.path.join(ROOT, "logs")
    os.makedirs(logs_dir, exist_ok=True)
    pre_logs = set(os.listdir(logs_dir))
    t_all = time.time()
    adapters = {}
    want = [a.lower() for a in sys.argv[1:] if not a.startswith("-")]
    try:
        for tag, db in (("MySQL", MYSQL), ("Oracle", ORACLE)):
            if want and tag.lower() not in want:
                continue
            ad = make_adapter(tag, db)
            ad.connect()
            adapters[tag] = ad
            try:
                check_tables(ck, base, db, tag, logs_dir, srv, ad)
                test_conn_and_reconnect(ck, tag, db)
            finally:
                for t in TABLES[tag]:
                    drop_table(ad, t)
                try:
                    ad.close()
                except Exception:
                    pass
    finally:
        srv.shutdown()
        for f in os.listdir(logs_dir):
            if f in pre_logs:
                continue
            if f.startswith("sync_") or f.startswith("real_inc_"):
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