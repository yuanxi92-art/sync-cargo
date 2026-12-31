# -*- coding: utf-8 -*-
"""字段映射层：把接口返回的一条记录变成目标表的一行（完全由配置驱动，不认识任何业务含义）。

两种取列方式，可混用：
    1. 自动建列   没写列时，按拍平后的字段名自动生成（先跑通，再按需改成静态映射）
    2. 静态映射   target.columns 里显式写「目标列 ← 来源表达式」

值表达式（target.columns[].source）：
    title                      记录里的字段（支持 a.b.c / data[0].x；子记录没有则回落到上层）
    parent.order_no            展开子数组时，取上一层记录的字段
    a|b|c                      多个候选，取第一个非空的值
    {now:%Y-%m-%d}             模板，见 template.py
    @row_no / @index           行号（从 1 开始）
    @md5:列A,列B / @row_md5    整行算完后回填 md5，常用来当唯一键
"""
import datetime
import hashlib
import json
import re

from . import template as tpl
from .jsonx import as_text, flatten, resolve

_ILLEGAL_COL = re.compile(r'[\\/:*?"<>|\[\]\r\n\t]+')
_SPACE = re.compile(r"\s+")

_MYSQL_MAX = 64
_ORACLE_MAX = 30
_SQLSERVER_MAX = 128


def sanitize_name(name, max_len=64):
    s = str(name or "").strip()
    s = _ILLEGAL_COL.sub("_", s)
    s = _SPACE.sub("_", s)
    s = s.strip(" ._")
    if not s:
        s = "col"
    if s[0].isdigit():
        s = "c_" + s
    return s[:max_len]


def col_limit(dialect):
    return {"oracle": _ORACLE_MAX, "mysql": _MYSQL_MAX}.get((dialect or "").lower(), _SQLSERVER_MAX)


_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}")


def looks_date(v):
    return isinstance(v, str) and bool(_DATE_RE.match(v.strip()))


def looks_datetime(v):
    return isinstance(v, str) and bool(_DATETIME_RE.match(v.strip()))


def infer_kind(values):
    """根据样本值猜列类型，返回 (kind, length)。"""
    vals = [v for v in values if v not in (None, "")]
    if not vals:
        return "str", 400
    longest = 0
    all_int = True
    all_num = True
    all_date = True
    all_dt = True
    has_complex = False
    for v in vals:
        if isinstance(v, (dict, list)):
            has_complex = True
            continue
        s = as_text(v)
        if s is None:
            continue
        longest = max(longest, len(s))
        if isinstance(v, bool):
            all_int = False
            all_num = False
            all_date = all_dt = False
            continue
        if isinstance(v, int):
            if abs(v) > 9223372036854775807:
                all_int = False
                all_num = False
            all_date = all_dt = False
            continue
        if isinstance(v, float):
            all_int = False
            all_date = all_dt = False
            continue
        # 字符串一律按文本推断：只有 JSON 里真正的数字才建数值列。
        # 以前把 "95140050" 这类数字串推断成 int，后面一旦出现 "BT20261231S001" 这类编号
        # 就转换失败写空值（静默丢数据）；编号型字段（前导零/字母）不能按数字处理。
        all_int = False
        all_num = False
        all_date = all_date and looks_date(s)
        all_dt = all_dt and (looks_datetime(s) or looks_date(s))
    if has_complex:
        return "text", 0
    if all_int:
        return "int", 0
    if all_num:
        return "float", 0
    if all_date:
        return "date", 0
    if all_dt and longest <= 19:
        return "datetime", 0
    if longest > 2000:
        return "text", 0
    # 最小 400：自动建列按样本推断，样本偏短时给足余量，避免后续稍长的值被截断
    return "str", max(400, min(longest * 2, 4000))


def coerce_value(v, kind):
    """按目标列类型清洗，失败返回 None（宁可为空也不要整批报错）。"""
    if v is None:
        return None
    if isinstance(v, bool):
        if kind == "int":
            return 1 if v else 0
        if kind == "float":
            return 1.0 if v else 0.0
        return "1" if v else "0"
    if isinstance(v, (dict, list)):
        v = as_text(v)
    if isinstance(v, str):
        s = v.strip()
        if s == "":
            return None
        if kind == "int":
            # 必须整串都是整数，不能把 "12abc" 截成 12（静默写错数据）
            t = s.replace(",", "").replace(" ", "")
            return int(t) if re.match(r"^[+-]?\d+$", t) else None
        if kind == "float":
            t = s.replace(",", "").replace(" ", "")
            try:
                return float(t)
            except ValueError:
                return None
        if kind in ("date", "datetime"):
            return s[:19].replace("T", " ")
        return s
    if kind == "int" and isinstance(v, float):
        # 浮点写进整数列：整数值（1.0）收下，带小数的宁可留空告警也不能悄悄四舍五入
        return int(v) if v.is_integer() else None
    if kind in ("date", "datetime") and isinstance(v, (datetime.date, datetime.datetime)):
        return v.strftime("%Y-%m-%d %H:%M:%S") if isinstance(v, datetime.datetime) \
            else v.strftime("%Y-%m-%d")
    return v


def apply_transforms(value, actions):
    """按顺序执行清洗动作。"""
    if not actions:
        return value
    for act in actions:
        if not act:
            continue
        name, _, arg = str(act).partition(":")
        name = name.strip().lower()
        try:
            if name == "trim":
                value = value.strip() if isinstance(value, str) else value
            elif name == "strip":
                value = re.sub(r"\s+", "", value) if isinstance(value, str) else value
            elif name == "upper":
                value = value.upper() if isinstance(value, str) else value
            elif name == "lower":
                value = value.lower() if isinstance(value, str) else value
            elif name == "digits":
                value = re.sub(r"\D", "", str(value)) if value is not None else value
            elif name == "int":
                v = coerce_value(value, "int")
                value = v
            elif name == "float":
                value = coerce_value(value, "float")
            elif name == "date":
                fmt = arg.strip() or "%Y-%m-%d"
                if isinstance(value, (datetime.date, datetime.datetime)):
                    value = value.strftime(fmt)
                elif isinstance(value, str) and value.strip():
                    value = tpl._fmt(value, fmt)  # noqa: SLF001 复用同一套日期解析
            elif name == "datetime":
                value = coerce_value(value, "datetime")
            elif name == "empty_null":
                value = None if (isinstance(value, str) and not value.strip()) else value
            elif name == "md5":
                value = hashlib.md5(str(value).encode("utf-8")).hexdigest() if value is not None else None
            elif name == "md5_prefix":
                value = hashlib.md5(str(value).encode("utf-8")).hexdigest() if value is not None else None
                value = (arg or "") + (value or "")
            elif name == "json":
                value = as_text(value)
            elif name == "bool01":
                if isinstance(value, bool):
                    value = 1 if value else 0
                elif isinstance(value, str):
                    value = 1 if value.strip().lower() in ("true", "1", "y", "yes", "是") else 0
            # 未知动作忽略，不打断整批
        except (TypeError, ValueError, AttributeError):
            continue
    return value


class Mapper:
    """把记录映射成行；同时负责列发现与建表所需的列定义。"""

    def __init__(self, cfg, log=None):
        self.cfg = cfg or {}
        t = self.cfg.get("transform") or {}
        self.tcfg = t
        self.expand = t.get("expand") or {}
        self.tgt = self.cfg.get("target") or {}
        self.log = log or (lambda m: None)
        self.static = self._normalize_columns(self.tgt.get("columns") or [])
        self.auto = bool(self.tgt.get("auto_columns", True)) and not self.static
        self.auto_cols = []           # 自动建列：[{name,key,type,length}]
        self._auto_tmp = {}           # 列名 -> 原始拍平 key
        self._samples = {}
        self._maxlen = {}             # 原始拍平 key -> 已见数据的最长文本长度（样本只取前 50 个，长度另算）

    # ---------------------------------------------------------------- 列定义
    def _normalize_columns(self, cols):
        out = []
        seen = set()
        limit = self.column_limit()
        for c in cols:
            if not isinstance(c, dict):
                continue
            name = (c.get("name") or "").strip()
            if not name or c.get("enabled") is False:
                continue
            name = sanitize_name(name, limit)
            key = name.upper()
            if key in seen:
                self.log(f"列名重复，已跳过：{name}")
                continue
            seen.add(key)
            out.append({
                "name": name,
                "source": (c.get("source") or "").strip(),
                "const": c.get("const") or "",
                "type": (c.get("type") or "").strip(),
                "length": int(c.get("length") or 0),
                "transform": list(c.get("transform") or []),
            })
        return out

    def column_limit(self):
        t = (self.cfg.get("db") or {}).get("type") or ""
        return col_limit({"SQL Server": "mssql", "MySQL": "mysql", "Oracle": "oracle",
                          "PostgreSQL": "postgres", "SQLite": "sqlite"}.get(t, "mssql"))

    # ---------------------------------------------------------------- 展开
    def iter_pairs(self, records):
        """展开子数组：每条上层记录派生出多行（上层字段用 parent. 引用）。

        展开只看一层：上层记录里名为 path 的数组，每个元素（对象）成为一条待写记录。
        """
        if not self.expand.get("enabled"):
            for r in records:
                yield r, None
            return
        path = (self.expand.get("path") or "").strip()
        if not path:
            for r in records:
                yield r, None
            return
        keep_empty = bool(self.expand.get("keep_empty"))
        for parent in records:
            kids = resolve(parent, path)
            if isinstance(kids, dict):
                kids = [kids]
            if not isinstance(kids, list):
                kids = []
            if not kids and keep_empty:
                yield parent, parent
                continue
            for kid in kids:
                if isinstance(kid, dict):
                    yield kid, parent

    @staticmethod
    def _unique_name(base, existing, limit):
        """列名去重，且后缀也要算进方言标识符长度上限（Oracle 30 字符不能顶格再加 2）。"""
        if base.upper() not in existing:
            return base
        i = 2
        while True:
            suffix = str(i)
            head = base[:max(1, limit - len(suffix))] if limit > len(suffix) else base[:1]
            cand = (head + suffix)[:limit]
            if cand.upper() not in existing:
                return cand
            i += 1

    # ---------------------------------------------------------------- 列发现
    def prepare(self, records):
        """扫描数据，按拍平后的字段名补全自动列；返回本次新增的列名列表。"""
        limit = self.column_limit()
        sep = self.tcfg.get("flatten_sep") or "."
        added = []
        if self.auto:
            for rec, _parent in self.iter_pairs(records):
                if not isinstance(rec, dict):
                    continue
                flat = flatten(rec, sep) if self.tcfg.get("flatten", True) else dict(rec)
                existing = {n.upper() for n in self._auto_tmp}
                for k, v in flat.items():
                    orig = str(k)
                    if orig in self._samples:
                        if len(self._samples[orig]) < 50:
                            self._samples[orig].append(v)
                        continue
                    name = sanitize_name(orig.replace(sep, "_"), limit)
                    name = self._unique_name(name, existing, limit)
                    existing.add(name.upper())
                    self._auto_tmp[name] = orig
                    self._samples[orig] = [v]
                    added.append(name)
        if self.auto and self._auto_tmp:
            # 长度按「已见全部值」统计：样本只留前 50 个，但长文本往往在后面才出现
            for rec, _parent in self.iter_pairs(records):
                if isinstance(rec, dict):
                    flat = flatten(rec, sep) if self.tcfg.get("flatten", True) else dict(rec)
                    for k, v in flat.items():
                        if v is None:
                            continue
                        t = v if isinstance(v, str) else as_text(v)
                        ln = len(t or "")
                        if ln > (self._maxlen.get(str(k)) or 0):
                            self._maxlen[str(k)] = ln
            out = []
            for name, orig in self._auto_tmp.items():
                kind, length = infer_kind(self._samples.get(orig) or [])
                mx = self._maxlen.get(orig) or 0
                if kind == "str" and mx > 2000:
                    kind, length = "text", 0
                elif kind == "str" and mx > 0 and length:
                    # 与 infer_kind 同样留一倍余量，封顶 4000（再长下一级就是 text/CLOB）
                    length = max(length, min(max(mx * 2, 400), 4000))
                out.append({"name": name, "key": orig, "type": kind, "length": length})
            self.auto_cols = out
            if added:
                if len(added) == len(out):
                    self.log(f"自动识别出 {len(out)} 个字段")
                else:
                    self.log(f"新发现 {len(added)} 个字段（累计 {len(out)} 列）："
                             + "、".join(added[:8]) + ("…" if len(added) > 8 else ""))
        return added

    def all_columns(self):
        """建表用的列定义：[{name,type,length}]，顺序：静态列 → 自动列 → 原始 JSON。"""
        out = []
        seen = set()

        def add(name, kind, length=0, key=""):
            k = str(name).upper()
            if k in seen:
                return
            seen.add(k)
            item = {"name": name, "type": kind or "str", "length": length or 0}
            if key:
                item["key"] = key
            out.append(item)

        for c in self.static:
            add(c["name"], c["type"] or "str", c["length"])
        if self.auto:
            for c in self.auto_cols:
                add(c["name"], c["type"], c["length"], c.get("key") or "")
        if self.tcfg.get("keep_raw"):
            add(self.tcfg.get("raw_column") or "_raw", "text")
        return out

    # ---------------------------------------------------------------- 取值
    @staticmethod
    def _is_blank(v):
        return v is None or (isinstance(v, str) and not v.strip())

    def _value(self, spec, rec, parent, ctx):
        const = spec.get("const")
        if const not in (None, ""):
            return tpl.render(const, ctx) if isinstance(const, str) else const
        src = (spec.get("source") or "").strip()
        if not src:
            return None
        # 多候选：a|b|c 依次尝试，取第一个非空（上游同一含义散在不同字段时用）
        if "|" in src and not src.startswith("@") and not tpl.is_template(src):
            for part in src.split("|"):
                part = part.strip()
                if not part:
                    continue
                v = self._value({"source": part}, rec, parent, ctx)
                if self._is_blank(v):
                    continue
                return v
            return None
        if src.startswith("@"):
            if src == "@row_md5" or src.startswith("@md5:"):
                return None      # 需要整行算完再回填，见 build_row 末尾
            return ctx.get(src[1:])
        # 纯模板（含 {变量}）直接渲染，方便写 {now:%Y-%m-%d} / {row_no}
        if tpl.is_template(src) and not src.startswith("parent."):
            return tpl.render(src, ctx)
        if src.startswith("parent.") or src.startswith("$parent."):
            if parent is None:
                return None
            rest = src.split(".", 1)[1] if "." in src else ""
            return resolve(parent, rest)
        v = resolve(rec, src)
        if v is None and parent is not None:
            v = resolve(parent, src)   # 子记录没有的字段，回落到上层
        return v

    def build_row(self, rec, parent, ctx=None, index=0):
        ctx = dict(ctx or {})
        ctx.setdefault("row_no", index)
        ctx.setdefault("index", index)
        ctx.update(tpl.base_ctx())
        row = {}
        for c in self.static:
            v = self._value(c, rec, parent, ctx)
            v = apply_transforms(v, c["transform"])
            kind = c["type"] or "str"
            # 不按配置长度截断：静默截断会丢数据，超长交由数据库明确报错（BaseAdapter.coerce 会记录告警）
            row[c["name"]] = coerce_value(v, kind)

        if self.auto:
            sep = self.tcfg.get("flatten_sep") or "."
            flat = flatten(rec, sep) if self.tcfg.get("flatten", True) else dict(rec)
            for c in self.auto_cols:
                name = c["name"]
                if name in row:
                    continue
                raw_v = flat.get(c.get("key") or name)
                kind = c.get("type") or "str"
                val = coerce_value(raw_v, kind)
                if val is None and not self._is_blank(raw_v):
                    self.log(f"提醒：自动列 {name}（{kind}）无法转换值 {str(raw_v)[:80]!r}，将写入空值")
                row[name] = val

        if self.tcfg.get("keep_raw"):
            try:
                row[self.tcfg.get("raw_column") or "_raw"] = json.dumps(rec, ensure_ascii=False)
            except (TypeError, ValueError):
                row[self.tcfg.get("raw_column") or "_raw"] = str(rec)

        # 整行算完后再回填哈希列，方便拿来做唯一键
        for c in self.static:
            src = (c.get("source") or "").strip()
            if not src.startswith("@md5") and src != "@row_md5":
                continue
            if src == "@row_md5":
                parts = [f"{k}={as_text(v)}" for k, v in row.items() if k != c["name"]]
            else:
                cols = [x.strip() for x in src.split(":", 1)[1].split(",") if x.strip()]
                parts = [f"{x}={as_text(row.get(x))}" for x in cols]
            if not any(p.split("=", 1)[1] for p in parts):
                row[c["name"]] = None
                continue
            row[c["name"]] = hashlib.md5("|".join(parts).encode("utf-8")).hexdigest()
        return row

    # ---------------------------------------------------------------- 主键
    def key_values(self, row):
        keys = [str(k).strip() for k in (self.tgt.get("key_columns") or []) if str(k).strip()]
        return tuple(row.get(k) for k in keys) if keys else None