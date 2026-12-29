# -*- coding: utf-8 -*-
"""轻量 JSON 路径工具：取单个值、取数组、展开嵌套对象。

只实现取数需要的语法，避免额外依赖：
    items               对象键
    data.list           多级键
    $.data.list         允许 $ / $. 前缀
    data[0].name        数组下标
    data[*]             数组通配（返回列表）
    rows[*].id          通配后再取字段（返回列表）
    a.b-c               键里带点/横线的，用 ["a.b-c"] 或原样匹配
"""
import json
import re

_INDEX_RE = re.compile(r"\[(\*|\d+)\]")


class PathError(Exception):
    pass


def _tokens(path):
    """把路径切成 token 列表：[("key","data"), ("idx",0), ("wild",None)]"""
    p = str(path or "").strip()
    if p in ("", "$", "."):
        return []
    if p == "$.":
        return []
    if p.startswith("$."):
        p = p[2:]
    elif p.startswith("$"):
        p = p[1:]
    p = p.lstrip(".")
    out = []
    for seg in p.split("."):
        if seg == "":
            continue
        pos = 0
        for m in _INDEX_RE.finditer(seg):
            if m.start() > pos:
                out.append(("key", seg[pos:m.start()]))
            arg = m.group(1)
            out.append(("wild", None) if arg == "*" else ("idx", int(arg)))
            pos = m.end()
        if pos < len(seg):
            out.append(("key", seg[pos:]))
    return out


def _walk_one(node, tok):
    kind, arg = tok
    if kind == "key":
        if isinstance(node, dict):
            if arg in node:
                return [node[arg]]
            return []
        if isinstance(node, list):
            # 数组上取字段：自动展开（兼容 records_path 写成 data.name 的情况）
            return [x[arg] for x in node if isinstance(x, dict) and arg in x]
        return []
    if kind == "idx":
        if isinstance(node, list) and -len(node) <= arg < len(node):
            return [node[arg]]
        return []
    if kind == "wild":
        return list(node) if isinstance(node, list) else []
    return []


def resolve_all(obj, path):
    """返回路径命中的全部值（列表）。不存在返回 []。"""
    nodes = [obj]
    for tok in _tokens(path):
        nxt = []
        for n in nodes:
            nxt.extend(_walk_one(n, tok))
        nodes = nxt
        if not nodes:
            return []
    return nodes


def resolve(obj, path, default=None):
    """返回单个值：命中第一个；命中多个时返回列表。"""
    vals = resolve_all(obj, path)
    if not vals:
        return default
    if len(vals) == 1:
        return vals[0]
    return vals


def resolve_list(obj, path):
    """按路径取记录数组，尽量宽容：

    - 命中的是 list -> 原样返回
    - 命中的是 dict -> [dict]
    - 命中多个 list -> 合并
    - 路径为空 -> obj 本身是 list 就返回，是 dict 就包一层
    """
    vals = resolve_all(obj, path)
    if not vals:
        if not str(path or "").strip():
            if isinstance(obj, list):
                return list(obj)
            if isinstance(obj, dict):
                return [obj]
            return []
        return []
    out = []
    for v in vals:
        if isinstance(v, list):
            out.extend(v)
        else:
            out.append(v)
    return out


def get_in(obj, path, default=None):
    """安全取值，支持 dict/list 混用；不做通配展开。"""
    cur = obj
    for tok in _tokens(path):
        kind, arg = tok
        if kind == "key":
            if isinstance(cur, dict) and arg in cur:
                cur = cur[arg]
            elif isinstance(cur, list):
                # 列表上取键：批量取，返回列表
                cur = [x.get(arg) if isinstance(x, dict) else None for x in cur]
            else:
                return default
        elif kind == "idx":
            if isinstance(cur, list) and -len(cur) <= arg < len(cur):
                cur = cur[arg]
            else:
                return default
        elif kind == "wild":
            if not isinstance(cur, list):
                return default
    return cur


def flatten(obj, sep=".", prefix="", max_depth=6, _depth=0):
    """嵌套对象拍平：{"a":{"b":1}} -> {"a.b":1}。

    数组不展开（保持原样，交给 expand 处理），只在值里保留 JSON 字符串化的能力。
    """
    out = {}
    if not isinstance(obj, dict):
        return out
    for k, v in obj.items():
        key = f"{prefix}{sep}{k}" if prefix else str(k)
        if isinstance(v, dict) and v and _depth < max_depth:
            out.update(flatten(v, sep, key, max_depth, _depth + 1))
        elif isinstance(v, (dict, list)):
            try:
                out[key] = json.dumps(v, ensure_ascii=False)
            except (TypeError, ValueError):
                out[key] = str(v)
        else:
            out[key] = v
    return out


def as_text(v):
    """任意值转可入库文本：dict/list 转 JSON，None 保持 None。"""
    if v is None:
        return None
    if isinstance(v, str):
        return v
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, (dict, list)):
        try:
            return json.dumps(v, ensure_ascii=False)
        except (TypeError, ValueError):
            return str(v)
    return str(v)


def load_json_text(text):
    """宽松解析：容忍 BOM、前后空白、以及被包成字符串的 JSON。"""
    if text is None:
        return None
    s = text.strip().lstrip("\ufeff")
    if not s:
        return None
    try:
        return json.loads(s)
    except ValueError:
        pass
    # 有些接口 Content-Type 是 json 但返回的是被转义的字符串
    if s.startswith('"') and s.endswith('"') and len(s) > 2:
        try:
            return json.loads(json.loads(s))
        except ValueError:
            return None
    return None
