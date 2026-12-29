# -*- coding: utf-8 -*-
"""生成随包的通用模板（presets）、示例配置（configs）与默认 config.json。

全部内容都是通用场景：不绑定任何具体业务平台或分类规则。
在工程根目录运行：  python docs/make_templates.py
"""
import copy
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app.config import DEFAULT_CONFIG, _drop_internal, save_config  # noqa: E402
from app.constants import CONFIG_VERSION  # noqa: E402


def base(name):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["version"] = CONFIG_VERSION
    cfg["name"] = name
    return cfg


def sqlite(db_file):
    return {"type": "SQLite", "sqlite_path": db_file}


# ---------------------------------------------------------------- 预设 1：GET 列表 + 自动建列
def preset_get_list():
    c = base("示例：GET 列表（自动建列）")
    s = c["source"]
    s.update({
        "base_url": "https://jsonplaceholder.typicode.com",
        "method": "GET",
        "path": "/posts",
        "body_type": "none",
        "records_path": "",
    })
    c["target"].update({
        "table": "posts",
        "write_mode": "upsert",
        "key_columns": ["id"],
        "auto_columns": True,
        "columns": [],
    })
    c["db"] = sqlite("demo_posts.db")
    return c


# ---------------------------------------------------------------- 预设 2：GET 分页 + 静态字段映射
def preset_get_paged():
    c = base("示例：GET 分页 + 字段映射")
    s = c["source"]
    s.update({
        "base_url": "https://jsonplaceholder.typicode.com",
        "method": "GET",
        "path": "/comments",
        "body_type": "none",
        "records_path": "",
    })
    s["pagination"].update({
        "style": "page",
        "inject": "query",
        "page_param": "_page",
        "size_param": "_limit",
        "start": 1,
        "page_size": 50,
        "max_pages": 20,
        "stop_when_short": True,
    })
    c["target"].update({
        "table": "comments",
        "write_mode": "upsert",
        "key_columns": ["ID"],
        "auto_columns": False,
        "columns": [
            {"name": "ID", "source": "id", "const": "", "type": "int", "length": 0,
             "transform": [], "enabled": True},
            {"name": "POST_ID", "source": "postId", "const": "", "type": "int", "length": 0,
             "transform": [], "enabled": True},
            {"name": "NAME", "source": "name", "const": "", "type": "str", "length": 200,
             "transform": ["trim"], "enabled": True},
            {"name": "EMAIL", "source": "email|contact", "const": "", "type": "str", "length": 200,
             "transform": ["trim", "lower"], "enabled": True},
            {"name": "BODY", "source": "body", "const": "", "type": "text", "length": 0,
             "transform": [], "enabled": True},
            {"name": "SYNCED_AT", "source": "", "const": "{now:%Y-%m-%d %H:%M:%S}",
             "type": "datetime", "length": 0, "transform": [], "enabled": True},
        ],
    })
    c["db"] = sqlite("demo_comments.db")
    return c


# ---------------------------------------------------------------- 预设 3：POST 表单 + 签名 + 分页（占位模板）
def preset_post_sign():
    c = base("模板：POST 表单 + 签名 + 分页（把地址与密钥换成你的）")
    s = c["source"]
    s.update({
        "base_url": "https://api.example.com",
        "method": "POST",
        "path": "/api/v1/list",
        "body_type": "form",
        "records_path": "data.list",
    })
    s["response"].update({
        "code_path": "code",
        "success_values": [0, "0", 200, "200"],
        "message_path": "msg",
        "total_path": "data.total",
    })
    s["auth"].update({
        "type": "sign",
        "api_key": "your-api-key",
        "api_secret": "your-api-secret",
        "sign_algo": "md5",
        "sign_template": "{api_key}{api_secret}{timestamp}",
        "sign_name": "sign",
        "sign_in": "body",
        "timestamp_name": "timestamp",
        "timestamp_in": "body",
        "timestamp_unit": "ms",
        "extra_fields": {"apiKey": "{api_key}"},
        "extra_in": "body",
    })
    s["pagination"].update({
        "style": "page",
        "inject": "body",
        "page_param": "page",
        "size_param": "size",
        "start": 1,
        "page_size": 100,
        "max_pages": 50,
        "stop_when_short": True,
    })
    c["target"].update({
        "table": "api_list",
        "write_mode": "upsert",
        "key_columns": [],
        "auto_columns": True,
        "columns": [],
    })
    c["db"] = {"type": "SQL Server", "host": "127.0.0.1", "port": "1433",
               "database": "your_database", "user": "your_user", "password": ""}
    return c


# ---------------------------------------------------------------- 预设 4：展开子数组 + 嵌套字段映射（占位模板）
def preset_expand():
    c = base("模板：展开子数组 + 嵌套字段映射（把地址换成你的）")
    s = c["source"]
    s.update({
        "base_url": "https://api.example.com",
        "method": "GET",
        "path": "/orders",
        "body_type": "none",
        "records_path": "data.list",
    })
    s["pagination"].update({"style": "page", "inject": "query", "page_param": "page",
                            "size_param": "size", "start": 1, "page_size": 100,
                            "max_pages": 50, "stop_when_short": True})
    c["transform"]["expand"].update({
        "enabled": True,
        "path": "items",
        "parent_prefix": "parent.",
        "keep_empty": False,
    })
    c["target"].update({
        "table": "order_items",
        "write_mode": "upsert",
        "key_columns": ["ROW_HASH"],
        "auto_columns": False,
        "columns": [
            {"name": "ORDER_NO", "source": "parent.order_no", "const": "", "type": "str",
             "length": 64, "transform": [], "enabled": True},
            {"name": "CUSTOMER", "source": "parent.customer.name|parent.customer_name",
             "const": "", "type": "str", "length": 200, "transform": ["trim"], "enabled": True},
            {"name": "SKU", "source": "sku.code|code", "const": "", "type": "str",
             "length": 64, "transform": [], "enabled": True},
            {"name": "QTY", "source": "qty|quantity", "const": "", "type": "int",
             "length": 0, "transform": [], "enabled": True},
            {"name": "REMARK", "source": "remark", "const": "", "type": "str",
             "length": 500, "transform": ["trim"], "enabled": True},
            {"name": "ROW_HASH", "source": "@md5:ORDER_NO,SKU", "const": "", "type": "str",
             "length": 32, "transform": [], "enabled": True},
        ],
    })
    c["db"] = {"type": "SQL Server", "host": "127.0.0.1", "port": "1433",
               "database": "your_database", "user": "your_user", "password": ""}
    return c


# ---------------------------------------------------------------- 示例配置 3：POST 表单 + 拍平嵌套响应
def demo_post_form():
    c = base("示例3：POST 表单（httpbin 回显，拍平嵌套）")
    s = c["source"]
    s.update({
        "base_url": "https://httpbin.org",
        "method": "POST",
        "path": "/post",
        "body_type": "form",
        "records_path": "",
    })
    s["body"] = {"q": "hello", "page": "{page}"}
    c["target"].update({
        "table": "httpbin_echo",
        "write_mode": "append",
        "key_columns": [],
        "auto_columns": True,
        "columns": [],
    })
    c["db"] = sqlite("demo_httpbin.db")
    return c


def dump(path, cfg):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(_drop_internal(cfg), f, ensure_ascii=False, indent=2)
    print("写入", os.path.relpath(path, ROOT))


def main():
    presets = {
        "示例_GET列表_自动建列": preset_get_list(),
        "示例_GET分页_字段映射": preset_get_paged(),
        "模板_POST表单_签名分页": preset_post_sign(),
        "模板_子数组展开_嵌套映射": preset_expand(),
    }
    for name, cfg in presets.items():
        dump(os.path.join(ROOT, "presets", name + ".json"), cfg)

    demos = {
        "示例1_文章列表_自动建列_SQLite": preset_get_list(),
        "示例2_评论分页_字段映射_SQLite": preset_get_paged(),
        "示例3_POST表单_httpbin_SQLite": demo_post_form(),
    }
    for name, cfg in demos.items():
        dump(os.path.join(ROOT, "configs", name + ".json"), cfg)

    default = base("新建同步任务")
    save_config(default, os.path.join(ROOT, "config.json"))
    print("写入 config.json")


if __name__ == "__main__":
    main()