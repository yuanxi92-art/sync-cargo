# -*- coding: utf-8 -*-
"""变量模板渲染：让请求参数、签名串、常量列都能写 {today:%Y-%m-%d} 这类表达式。

用正则只替换 {变量名} / {变量名:格式}，不碰 JSON 里的普通花括号，
所以原始 JSON 请求体模板可以直接写 {"page": "{page}"}。
{{ }} 用来转义成字面量花括号。
"""
import datetime
import re
import uuid

_RE = re.compile(r"\{\{|\}\}|\{([A-Za-z_][A-Za-z0-9_]*)(?::([^{}]*))?\}")


def new_uuid():
    return uuid.uuid4().hex


def render(tpl, ctx):
    """把模板里的 {变量} 换成 ctx 中的值；未知变量原样保留（便于排查）。"""
    if tpl is None:
        return None
    if not isinstance(tpl, str):
        return tpl
    if "{" not in tpl:
        return tpl

    def _sub(m):
        whole = m.group(0)
        if whole == "{{":
            return "{"
        if whole == "}}":
            return "}"
        name = m.group(1)
        fmt = m.group(2)
        if name not in ctx:
            return whole
        return _fmt(ctx[name], fmt)

    return _RE.sub(_sub, tpl)


def _fmt(value, fmt):
    if value is None:
        return ""
    if fmt:
        if isinstance(value, (datetime.datetime, datetime.date)):
            try:
                return value.strftime(fmt)
            except (ValueError, TypeError):
                return str(value)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            try:
                return format(value, fmt)
            except (ValueError, TypeError):
                return str(value)
        if isinstance(value, str):
            # 字符串上的 :%Y-%m-%d 允许先解析再格式化，方便把接口返回的时间改格式
            for p in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d", "%Y%m%d"):
                try:
                    return datetime.datetime.strptime(value.strip(), p).strftime(fmt)
                except (ValueError, TypeError):
                    continue
            try:
                return format(value, fmt)
            except (ValueError, TypeError):
                return value
    if isinstance(value, (datetime.datetime, datetime.date)):
        return value.strftime("%Y-%m-%d")
    return str(value)


def is_template(tpl):
    return isinstance(tpl, str) and _RE.search(tpl) is not None


def render_deep(obj, ctx):
    """递归渲染 dict/list 里的字符串。"""
    if isinstance(obj, str):
        return render(obj, ctx)
    if isinstance(obj, list):
        return [render_deep(x, ctx) for x in obj]
    if isinstance(obj, dict):
        return {k: render_deep(v, ctx) for k, v in obj.items()}
    return obj


def base_ctx(extra=None):
    """常用上下文：时间、时间戳、随机串。"""
    now = datetime.datetime.now()
    ctx = {
        "now": now,
        "today": now.replace(hour=0, minute=0, second=0, microsecond=0),
        "timestamp": int(now.timestamp()),
        "timestamp_s": int(now.timestamp()),
        "timestamp_ms": int(now.timestamp() * 1000),
        "uuid": new_uuid(),
        "date": now,
    }
    if extra:
        ctx.update(extra)
    return ctx


def params_sorted(params, secret_key=None, secret_value=None, skip=()):
    """把参数按 key 排序拼成 k=v&k=v，供签名模板使用。

    secret_key/secret_value 用于把密钥按「key=value」追加到最后（很多开放平台这么签）。
    """
    items = []
    for k in sorted(params or {}):
        if k in skip:
            continue
        v = params[k]
        if v is None or v == "":
            continue
        if isinstance(v, (dict, list)):
            continue
        items.append(f"{k}={v}")
    if secret_key:
        items.append(f"{secret_key}={secret_value if secret_value is not None else ''}")
    return "&".join(items)
