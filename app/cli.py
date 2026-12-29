# -*- coding: utf-8 -*-
"""命令行入口：给计划任务、批处理、服务器无人值守用。

    python -m app.cli --test                 # 只测接口（鉴权/结构）
    python -m app.cli --preview 20           # 取一页前 20 条打印
    python -m app.cli --run                  # 正式同步
    python -m app.cli --check                # 只校验配置
    python -m app.cli --db-test              # 只测数据库
    python -m app.cli --config configs/x.json
    python -m app.cli --make-columns 50      # 取 50 条数据推断列清单，打印/写 json
"""
import argparse
import json
import os
import sys

from .config import (base_dir, ensure_user_files, from_dict, load_config, save_config,
                     validate)
from .constants import APP_NAME, APP_VERSION
from .dbs import DbError, make_adapter
from .mapping import Mapper
from .source import AuthError, HttpSource, SourceError
from .sync import SyncEngine


_TEE = {"fh": None, "path": ""}


def _tee_open():
    """把命令行输出同时落到 logs/cli_last.txt。

    打包版是窗口程序，从计划任务或 cmd 里调用时可能拿不到 stdout，
    只在控制台打印会表现为"什么都没发生"，所以必须留一份文件。
    """
    try:
        d = os.path.join(base_dir(), "logs")
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, "cli_last.txt")
        _TEE["fh"] = open(p, "w", encoding="utf-8")
        _TEE["path"] = p
    except OSError:
        pass


def _print(msg):
    text = str(msg)
    try:
        print(text, flush=True)
    except Exception:      # 窗口程序没有控制台时 print 会失败，不能让它中断流程
        pass
    fh = _TEE.get("fh")
    if fh:
        try:
            fh.write(text + "\n")
            fh.flush()
        except Exception:
            pass


def _cfg_path(args):
    if args.config:
        return os.path.abspath(args.config)
    return None


def cmd_check(cfg):
    problems = validate(cfg)
    if not problems:
        _print("配置校验通过")
        return 0
    for lv, msg in problems:
        _print(f"[{'错误' if lv == 'error' else '提醒'}] {msg}")
    return 1 if any(lv == "error" for lv, _ in problems) else 0


def cmd_test(cfg):
    src = HttpSource(cfg.get("source"), cfg.get("runtime"), log=_print)
    res = src.test()
    src.close()
    if res.get("ok"):
        _print(f"接口连通：HTTP {res.get('status')}，{res.get('elapsed')}s，"
               f"本页 {res.get('count')} 条，总数 {res.get('total')}")
        if res.get("keys"):
            _print("记录字段：" + "、".join(res["keys"]))
        return 0
    _print(f"接口测试失败：{res.get('error')}")
    return 2


def cmd_preview(cfg, limit):
    src = HttpSource(cfg.get("source"), cfg.get("runtime"), log=_print)
    out = src.preview(limit)
    src.close()
    if not out.get("ok"):
        _print(f"预览失败：{out.get('error')}")
        return 2
    recs = out.get("records") or []
    _print(f"请求：{out.get('url')}  返回 {len(recs)} 条，总数 {out.get('total')}")
    for i, r in enumerate(recs, 1):
        if isinstance(r, dict):
            preview = {k: r[k] for k in list(r)[:8]}
        else:
            preview = r
        _print(f"{i}. " + json.dumps(preview, ensure_ascii=False)[:400])
    mapper = Mapper(cfg, log=_print)
    mapper.prepare(recs)
    cols = mapper.all_columns()
    if cols:
        _print(f"\n将写入 {len(cols)} 列：")
        for c in cols[:60]:
            _print(f"  {c['name']}  {c['type']}")
        if len(cols) > 60:
            _print(f"  …共 {len(cols)} 列")
    return 0


def cmd_make_columns(cfg, limit):
    src = HttpSource(cfg.get("source"), cfg.get("runtime"), log=_print)
    out = src.preview(limit)
    src.close()
    if not out.get("ok"):
        _print(f"取数失败：{out.get('error')}")
        return 2
    mapper = Mapper(cfg, log=_print)
    mapper.prepare(out.get("records") or [])
    cols = mapper.all_columns()
    # 直接产出可以粘进 target.columns 的映射条目：来源是实际字段路径（嵌套为 a.b）
    rows = [{"name": c["name"], "source": c.get("key") or c["name"], "const": "",
             "type": c["type"], "length": c.get("length") or 0,
             "transform": [], "enabled": True} for c in cols]
    dest = os.path.join(base_dir(), "columns.json")
    with open(dest, "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False, indent=2)
    _print(f"已推断 {len(rows)} 列，写入 {dest}")
    return 0


def cmd_db(cfg):
    db = cfg.get("db") or {}
    ad = make_adapter(db.get("type"), db, logger=_print)
    try:
        ad.connect()
        _print(f"数据库连接成功：{ad.server_version()}")
        tables = ad.list_tables()
        _print(f"可见表 {len(tables)} 个，前 10 个：{tables[:10]}")
        return 0
    except DbError as e:
        _print(f"数据库连接失败：{e}")
        return 3
    finally:
        ad.close()


def cmd_run(cfg):
    def log(m):
        _print(m)

    def stats(s, phase):
        if phase in ("done", "error", "stopped"):
            _print("统计：" + json.dumps(s, ensure_ascii=False))

    eng = SyncEngine(cfg, log=log, on_stats=stats)
    try:
        st = eng.run_once()
        return 0 if st.get("errors", 0) == 0 else 4
    except (SourceError, AuthError, DbError) as e:
        _print(f"同步失败：{e}")
        return 5


def main(argv=None):
    ap = argparse.ArgumentParser(prog="ApiSyncTool", description=f"{APP_NAME} {APP_VERSION}")
    ap.add_argument("--config", help="配置文件路径，默认用程序目录下的 config.json")
    ap.add_argument("--test", action="store_true", help="测试接口连通与鉴权")
    ap.add_argument("--preview", nargs="?", const=10, type=int, help="预览前 N 条记录")
    ap.add_argument("--make-columns", nargs="?", const=50, type=int, dest="make_columns",
                    help="按实际数据推断列并写入 columns.json")
    ap.add_argument("--run", action="store_true", help="执行同步")
    ap.add_argument("--check", action="store_true", help="只校验配置")
    ap.add_argument("--db-test", action="store_true", dest="db_test", help="只测试数据库连接")
    ap.add_argument("--set-kv", nargs=2, action="append", metavar=("键路径", "值"),
                    help="临时改配置，如 --set-kv target.table TEST（不进文件）")
    args = ap.parse_args(argv)

    _tee_open()
    ensure_user_files()
    path = _cfg_path(args) or os.path.join(base_dir(), "config.json")
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        _print(f"配置文件不存在或为空：{path}")
        _print("请先用界面保存一次配置，或把 presets 里的模板复制成该文件再运行。")
        return 6
    cfg = load_config(path)
    for kv in (args.set_kv or []):
        key, value = kv
        node = cfg
        parts = key.split(".")
        for p in parts[:-1]:
            nxt = node.get(p)
            if not isinstance(nxt, dict):
                nxt = {}
                node[p] = nxt
            node = nxt
        # 允许 --set-kv target.key_columns '["ID"]'、--set-kv runtime.verify_ssl false；
        # 普通数字/文本仍按字符串处理，由各配置项自行转换
        stripped = value.strip()
        if stripped[:1] in ("[", "{") or stripped.lower() in ("true", "false", "null"):
            try:
                value = json.loads(stripped)
            except ValueError:
                pass
        node[parts[-1]] = value
    cfg = from_dict(cfg)

    try:
        if args.check:
            return cmd_check(cfg)
        if args.test:
            return cmd_test(cfg)
        if args.preview:
            return cmd_preview(cfg, args.preview)
        if args.make_columns:
            return cmd_make_columns(cfg, args.make_columns)
        if args.db_test:
            return cmd_db(cfg)
        if args.run:
            return cmd_run(cfg)
        ap.print_help()
        return 1
    except Exception as e:                     # noqa: BLE001 窗口版没有控制台，异常必须落到文件
        import traceback
        _print("运行异常：" + repr(e))
        _print(traceback.format_exc())
        return 7


if __name__ == "__main__":
    sys.exit(main())
