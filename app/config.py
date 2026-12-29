# -*- coding: utf-8 -*-
"""配置模型：默认值、读写、规范化、配置档案、模板与启动前校验。"""
import copy
import json
import os
import shutil
import sys
import tempfile

from .constants import APP_NAME, CONFIG_VERSION, DB_TYPES

DEFAULT_CONFIG = {
    "version": CONFIG_VERSION,
    "name": "新建同步任务",
    "source": {
        "base_url": "",
        "method": "GET",
        "path": "",
        "body_type": "none",
        "headers": {"Accept": "application/json"},
        "params": [],            # [{"name","value","enabled"}]
        "body": {},              # JSON / 表单字段
        "body_raw": "",          # 原始文本请求体
        "records_path": "data",
        "response": {
            "code_path": "",
            "success_values": [],
            "message_path": "",
            "total_path": "",
        },
        "pagination": {
            "style": "none",
            "inject": "query",
            "page_param": "page",
            "size_param": "size",
            "start": 1,
            "offset_param": "offset",
            "limit_param": "limit",
            "offset_start": 0,
            "cursor_param": "cursor",
            "cursor_path": "",
            "cursor_field": "",
            "cursor_agg": "max",
            "initial_cursor": "",
            "inject_first": False,
            "next_link_path": "",
            "page_size": 200,
            "max_pages": 50,
            "stop_when_short": True,
            "strict_total": False,
        },
        "incremental": {
            "mode": "none",
            "param": "",
            "last_value": "",
            "date_format": "%Y-%m-%d",
            "overlap_days": 0,
            "early_stop_field": "",
            "state_file": "state.json",
        },
        "auth": {
            "type": "none",
            "api_key": "",
            "api_secret": "",
            "username": "",
            "password": "",
            "token": "",
            "token_header": "Authorization",
            "token_prefix": "Bearer ",
            "token_in": "header",
            "key_name": "X-API-Key",
            "key_in": "header",
            "sign_algo": "md5",
            "sign_template": "{api_key}{api_secret}{timestamp}",
            "sign_name": "sign",
            "sign_in": "body",
            "sign_upper": False,
            "sign_encode": "hex",
            "timestamp_name": "",
            "timestamp_in": "body",
            "timestamp_unit": "s",
            "extra_fields": {},
            "extra_in": "body",
            "login_path": "",
            "login_method": "POST",
            "login_body_type": "json",
            "login_payload": {},
            "login_headers": {},
            "token_path": "",
            "token_expire_seconds": 0,
            "token_expire_path": "",
            "token_url": "",
            "client_id": "",
            "client_secret": "",
            "scope": "",
            "grant_type": "client_credentials",
            "oauth_extras": {},
        },
    },
    "transform": {
        "flatten": True,
        "flatten_sep": ".",
        "keep_raw": False,
        "raw_column": "_raw",
        "expand": {
            "enabled": False,
            "path": "",              # 子数组路径，如 items / data.list
            "parent_prefix": "parent.",
            "keep_empty": False,
        },
    },
    "target": {
        "table": "",
        "schema": "",
        "write_mode": "upsert",
        "key_columns": [],
        "auto_create": True,
        "auto_columns": True,        # 未配置列时，按实际数据自动建列
        "batch_size": 500,
        "columns": [],               # [{"name","source","const","type","length","transform","enabled"}]
    },
    "db": {
        "type": "SQL Server",
        "host": "",
        "port": "1433",
        "database": "",
        "user": "",
        "password": "",
        "schema": "",
        "charset": "",
        "tds_version": "",
        "service": "",
        "oracle_client": "",
        "sqlite_path": "",
    },
    "runtime": {
        "timeout": 30,
        "retries": 3,
        "retry_backoff": 1.5,
        "interval_ms": 0,
        "commit_every": 500,
        "verify_ssl": True,
    },
    "schedule": {
        "enabled": False,
        "mode": "interval",
        "interval_min": 30,
        "daily_time": "08:30",
        "last_run": "",
        "use_incremental": False,
    },
}

PROFILE_DIRNAME = "configs"


# ---------------------------------------------------------------- 路径
def base_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def resource_path(*parts):
    """找只读资源（presets / docs / configs / config.json）的真实位置。

    打包后 PyInstaller 会把 datas 放进 exe 同级的 `_internal`（老版本是 `_MEIPASS`），
    而用户也可能把 presets 直接放在 exe 旁边手工改，所以按顺序找。
    """
    rel = os.path.join(*parts)
    cands = [os.path.join(base_dir(), rel)]
    meipass = getattr(sys, "_MEIPASS", "")
    if meipass:
        cands.append(os.path.join(meipass, rel))
    cands.append(os.path.join(base_dir(), "_internal", rel))
    for c in cands:
        if os.path.exists(c):
            return c
    return cands[0]


def resource_dir(name):
    """找只读资源目录（优先用户自己放的那份，其次随包的）。"""
    cands = [os.path.join(base_dir(), name)]
    meipass = getattr(sys, "_MEIPASS", "")
    if meipass:
        cands.append(os.path.join(meipass, name))
    cands.append(os.path.join(base_dir(), "_internal", name))
    for c in cands:                       # 先找有内容的
        if os.path.isdir(c):
            try:
                if os.listdir(c):
                    return c
            except OSError:
                pass
    for c in cands:
        if os.path.isdir(c):
            return c
    return cands[0]


def config_path():
    p = os.path.join(base_dir(), "config.json")
    if os.path.exists(p):
        return p
    # 不存在时只判断目录能否写，绝对不要用 open(p,"a") 试探——那会留下一个 0 字节文件，
    # 下次启动就会读到空配置，表现为"双击没反应"。
    if os.access(os.path.dirname(p) or ".", os.W_OK):
        return p
    d = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), APP_NAME)
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "config.json")


def profile_dir():
    return _write_dir(PROFILE_DIRNAME)


def _write_dir(name):
    """用户可写目录：优先 exe 旁边，不可写才退到 %APPDATA%。"""
    d = os.path.join(base_dir(), name)
    try:
        os.makedirs(d, exist_ok=True)
        return d
    except OSError:
        d = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), APP_NAME, name)
        os.makedirs(d, exist_ok=True)
        return d


def preset_dir():
    return resource_dir("presets")


# ---------------------------------------------------------------- 合并
def deep_merge(base, patch):
    out = copy.deepcopy(base)
    for k, v in (patch or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _drop_internal(data):
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if not str(k).startswith("_")}


def _normalize(cfg):
    """补齐缺省、纠正明显不合法的枚举值。"""
    cfg = deep_merge(DEFAULT_CONFIG, cfg or {})
    cfg["version"] = CONFIG_VERSION
    src = cfg["source"]
    src["method"] = (src.get("method") or "GET").upper()
    if src["method"] not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
        src["method"] = "GET"
    if not isinstance(src.get("headers"), dict):
        src["headers"] = {}
    if not isinstance(src.get("body"), dict):
        src["body"] = {}
    raw_params = src.get("params")
    if isinstance(raw_params, dict):
        # 兼容手写配置里的 {"k": "v"} 写法；内部与界面统一用 [{"name","value","enabled"}]
        src["params"] = [{"name": str(k), "value": v, "enabled": True}
                         for k, v in raw_params.items()]
    elif not isinstance(raw_params, list):
        src["params"] = []
    pag = src["pagination"]
    try:
        pag["page_size"] = max(1, int(pag.get("page_size") or 200))
    except (TypeError, ValueError):
        pag["page_size"] = 200
    try:
        pag["max_pages"] = max(1, int(pag.get("max_pages") or 50))
    except (TypeError, ValueError):
        pag["max_pages"] = 50
    # 老版本里的废弃字段（如按分组生成列的 dynamic）直接丢掉，避免残留在配置里
    t = cfg["transform"]
    t.pop("dynamic", None)
    exp = t.get("expand")
    if not isinstance(exp, dict):
        t["expand"] = {"enabled": False, "path": "", "parent_prefix": "parent.",
                       "keep_empty": False}
    tgt = cfg["target"]
    if not isinstance(tgt.get("columns"), list):
        tgt["columns"] = []
    if not isinstance(tgt.get("key_columns"), list):
        tgt["key_columns"] = [tgt["key_columns"]] if tgt.get("key_columns") else []
    if (cfg["db"].get("type") or "") not in DB_TYPES:
        cfg["db"]["type"] = "SQL Server"
    return cfg


# ---------------------------------------------------------------- 读写
def load_config(path=None):
    p = path or config_path()
    if not os.path.exists(p):
        return copy.deepcopy(DEFAULT_CONFIG)
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return copy.deepcopy(DEFAULT_CONFIG)
    return from_dict(data)


def from_dict(data):
    return _normalize(_drop_internal(data))


def _atomic_write_json(path, data):
    parent = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise


def save_config(cfg, path=None):
    p = path or config_path()
    _atomic_write_json(p, _drop_internal(cfg))
    return p


def clear_config(path=None):
    p = path or config_path()
    if os.path.exists(p):
        try:
            os.remove(p)
        except OSError:
            _atomic_write_json(p, DEFAULT_CONFIG)
    return p


# ---------------------------------------------------------------- 配置档案
def safe_profile_name(name):
    bad = '\\/:*?"<>|'
    s = "".join(("_" if ch in bad else ch) for ch in str(name or "")).strip()
    return (s or "未命名")[:60]


def list_profiles():
    d = profile_dir()
    out = []
    for fn in sorted(os.listdir(d)):
        if fn.lower().endswith(".json"):
            out.append(os.path.splitext(fn)[0])
    return out


def save_profile(name, cfg):
    p = os.path.join(profile_dir(), safe_profile_name(name) + ".json")
    _atomic_write_json(p, _drop_internal(cfg))
    return p


def load_profile(name):
    p = os.path.join(profile_dir(), safe_profile_name(name) + ".json")
    return load_config(p)


def delete_profile(name):
    p = os.path.join(profile_dir(), safe_profile_name(name) + ".json")
    if os.path.exists(p):
        os.remove(p)
        return True
    return False


def ensure_user_files():
    """打包后首次运行：把随包的 config.json 与示例配置复制到 exe 旁边（可写位置）。

    打包时 datas 会被塞进 `_internal`，用户看不到也改不了；这里复制出来，
    同时兜住"配置文件被写成 0 字节"导致的双击无反应。
    """
    copied = []
    dst = os.path.join(base_dir(), "config.json")
    src = resource_path("config.json")
    if os.path.abspath(src) != os.path.abspath(dst) and os.path.exists(src) \
            and os.path.getsize(src) > 0:
        if not os.path.exists(dst) or os.path.getsize(dst) == 0:
            try:
                shutil.copyfile(src, dst)
                copied.append(dst)
            except OSError:
                pass
    src_cfgs = resource_dir(PROFILE_DIRNAME)
    dst_cfgs = _write_dir(PROFILE_DIRNAME)
    if os.path.isdir(src_cfgs) and os.path.abspath(src_cfgs) != os.path.abspath(dst_cfgs):
        for f in sorted(os.listdir(src_cfgs)):
            if not f.lower().endswith(".json"):
                continue
            s = os.path.join(src_cfgs, f)
            d = os.path.join(dst_cfgs, f)
            if os.path.exists(d) or os.path.getsize(s) == 0:
                continue
            try:
                shutil.copyfile(s, d)
                copied.append(d)
            except OSError:
                pass
    return copied


def list_presets():
    d = preset_dir()
    if not os.path.isdir(d):
        return []
    return [os.path.splitext(f)[0] for f in sorted(os.listdir(d)) if f.lower().endswith(".json")]


def load_preset(name):
    p = os.path.join(preset_dir(), safe_profile_name(name) + ".json")
    return load_config(p)


# ---------------------------------------------------------------- 旧版迁移
def migrate_v1(old):
    """把旧版（v1，业务固定的写法）config.json 升成 v2 通用配置。

    只迁移能确定的映射：接口地址/签名、数据库连接、查询参数、目标表与写入模式。
    v1 里按分组写死的列，转成 v2 的动态列规则（见 transform.dynamic）。
    """
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    api = old.get("api") or {}
    db = old.get("db") or {}
    rt = old.get("runtime") or {}
    q = old.get("query") or {}
    mode = (old.get("mode") or "oneclick").lower()

    src = cfg["source"]
    src["base_url"] = api.get("base_url") or ""
    src["method"] = "POST"
    src["path"] = "/Business/ObtainCabinets"
    src["body_type"] = "form"
    src["records_path"] = "items"
    src["response"] = {"code_path": "code", "success_values": [1, "1", 200, "200"],
                       "message_path": "msg", "total_path": "totalElements"}
    src["pagination"].update({"style": "page", "inject": "body", "page_param": "page",
                              "size_param": "size", "start": 1,
                              "page_size": int(rt.get("page_size") or 200),
                              "max_pages": int(rt.get("max_pages") or 50)})
    src["auth"].update({
        "type": "sign", "api_key": api.get("api_key") or "",
        "api_secret": api.get("api_secret") or "",
        "sign_algo": "md5", "sign_template": "{api_key}{api_secret}{timestamp}",
        "sign_name": "sign", "sign_in": "body",
        "timestamp_name": "timeStamp", "timestamp_in": "body", "timestamp_unit": "s",
        "extra_fields": {"apiKey": "{api_key}"}, "extra_in": "body",
    })
    params = []
    for key, label in (("wldw_name", "往来单位名称"), ("code", "单位编码"),
                       ("customer_id", "客户ID"), ("start", "开始时间"), ("end", "结束时间"),
                       ("audit_time", "审核时间"), ("drug_upload_time", "更新日期")):
        v = q.get(key)
        if v in (None, "", []):
            continue
        if isinstance(v, (list, tuple)):
            v = v[0] if v else ""
        params.append({"name": key, "value": str(v), "enabled": True})
    src["params"] = params
    src["incremental"] = {"mode": "none", "param": "drug_upload_time",
                          "last_value": "", "date_format": "%Y-%m-%d",
                          "overlap_days": 0, "early_stop_field": "", "state_file": "state.json"}

    cfg["db"] = {"type": db.get("type") or "SQL Server", "host": db.get("host") or "",
                 "port": str(db.get("port") or ""), "database": db.get("database") or "",
                 "user": db.get("user") or "", "password": db.get("password") or "",
                 "schema": "", "charset": db.get("charset") or "",
                 "tds_version": db.get("tds_version") or "",
                 "service": db.get("service") or "",
                 "oracle_client": db.get("oracle_client") or "", "sqlite_path": ""}
    cfg["runtime"] = {"timeout": int(rt.get("timeout") or 30),
                      "retries": int(rt.get("retries") or 3),
                      "retry_backoff": 1.5, "interval_ms": 0,
                      "commit_every": int(rt.get("commit_every") or 500), "verify_ssl": True}
    sched = old.get("schedule") or {}
    cfg["schedule"] = {"enabled": bool(sched.get("enabled")),
                       "mode": sched.get("mode") or "interval",
                       "interval_min": int(sched.get("interval_min") or 30),
                       "daily_time": sched.get("daily_time") or "08:30",
                       "last_run": sched.get("last_run") or "", "use_incremental": False}

    if mode == "oneclick":
        oc = old.get("oneclick") or {}
        cfg["target"].update({"table": oc.get("table") or "HYQY_API",
                              "write_mode": "refresh" if (oc.get("write_mode") or "") == "refresh"
                              else "upsert",
                              "auto_create": True, "auto_columns": True,
                              "key_columns": ["UNIQ_KEY"]})
        cfg["transform"]["expand"] = {"enabled": True, "path": "items",
                                      "parent_prefix": "parent.", "keep_empty": False}
        cfg["transform"]["dynamic"] = {
            "enabled": True,
            "group_field": "qualification_type_name",
            "group_fallback": ["contract_type_name", "attorney_template_name"],
            "params_field": "qualification_params",
            "params_prefix": "qualification_params",
            "labels": {},           # 由 presets 里的标签文件补齐
            "default_prefix": "其他资料",
            "max_columns": 800,
        }
    else:
        m = old.get("mapping") or {}
        tables = [t for t in (m.get("tables") or []) if (t.get("table") or "").strip()]
        t0 = tables[int(m.get("current") or 0)] if tables and \
            int(m.get("current") or 0) < len(tables) else (tables[0] if tables else {})
        match = t0.get("match") or {}
        keys = [x for x in (match.get("credit_col"), match.get("code_col")) if x]
        cols = []
        for c in (t0.get("columns") or []):
            name = (c.get("col") or c.get("name") or "").strip()
            source = (c.get("source") or c.get("field") or "").strip()
            if not name or not source:
                continue
            cols.append({"name": name, "source": source, "const": "", "type": "", "length": 0,
                         "transform": [], "enabled": True})
        cfg["target"].update({"table": t0.get("table") or "",
                              "write_mode": "upsert", "key_columns": keys,
                              "auto_create": True, "auto_columns": not cols,
                              "columns": cols})
        cfg["transform"]["expand"] = {"enabled": True, "path": "items",
                                      "parent_prefix": "parent.", "keep_empty": False}
    cfg["name"] = old.get("_name") or "旧版配置迁移"
    return cfg


# ---------------------------------------------------------------- 校验
def validate(cfg):
    """返回 [(级别, 说明)]，级别 error 阻断运行，warn 只提示。"""
    out = []
    src = cfg.get("source") or {}
    if not (src.get("base_url") or "").strip():
        out.append(("error", "数据源：接口地址 base_url 没填"))
    if not (src.get("path") or "").strip() and not (src.get("base_url") or "").startswith("http"):
        out.append(("error", "数据源：请求路径 path 没填"))
    auth = src.get("auth") or {}
    at = (auth.get("type") or "none").lower()
    if at == "sign" and not (auth.get("api_key") or "").strip():
        out.append(("error", "鉴权：签名模式需要填写 api_key"))
    if at in ("basic",) and not (auth.get("username") or "").strip():
        out.append(("error", "鉴权：Basic 模式需要用户名"))
    if at == "login_token" and not (auth.get("login_path") or "").strip() \
            and not (auth.get("login_base_url") or "").strip().lower().startswith("http"):
        out.append(("error", "鉴权：登录取 Token 模式需要填写登录路径或完整的登录地址"))
    if at == "oauth2" and not (auth.get("token_url") or "").strip():
        out.append(("error", "鉴权：OAuth2 需要 token 地址"))

    tgt = cfg.get("target") or {}
    if not (tgt.get("table") or "").strip():
        out.append(("error", "目标表：表名没填"))
    wm = (tgt.get("write_mode") or "upsert").lower()
    if wm == "upsert" and not [k for k in (tgt.get("key_columns") or []) if str(k).strip()]:
        out.append(("warn", "写入模式是增量写入，但没有主键列，将退化为仅追加"))
    cols = [c for c in (tgt.get("columns") or []) if c.get("enabled", True) and (c.get("name") or "").strip()]
    if not cols and not tgt.get("auto_columns", True):
        out.append(("error", "字段映射：一列都没配置，且没有开启自动建列"))

    db = cfg.get("db") or {}
    t = (db.get("type") or "").strip()
    if t == "SQLite":
        if not (db.get("sqlite_path") or "").strip():
            out.append(("error", "数据库：SQLite 需要填写文件路径"))
    else:
        if not (db.get("host") or "").strip():
            out.append(("error", "数据库：服务器地址没填"))
        if not (db.get("database") or db.get("service") or "").strip():
            out.append(("warn", "数据库：库名/服务名为空，可能连不上"))
        if not (db.get("user") or "").strip():
            out.append(("error", "数据库：用户名没填"))

    pag = src.get("pagination") or {}
    if (pag.get("style") or "none") in ("cursor", "record_cursor") and \
            not (pag.get("cursor_param") or "").strip():
        out.append(("warn", "分页：游标模式没有填写游标参数名"))
    if (pag.get("style") or "") == "cursor" and not (pag.get("cursor_path") or "").strip():
        out.append(("error", "分页：游标模式需要填写响应里的游标路径"))
    if (pag.get("style") or "") in ("next_link", "link_header") and \
            (pag.get("style") == "next_link") and not (pag.get("next_link_path") or "").strip():
        out.append(("error", "分页：下一页链接模式需要填写 next_link_path"))

    exp = (cfg.get("transform") or {}).get("expand") or {}
    if exp.get("enabled") and not (exp.get("path") or "").strip():
        out.append(("warn", "子数组展开：已开启但没有填子数组路径，将按原样逐条写入"))
    return out
