# -*- coding: utf-8 -*-
"""枚举与常量：所有可选值集中在这里，界面下拉与配置校验共用一份。"""

APP_NAME = "通用接口同步工具"
APP_VERSION = "2.1.2"
CONFIG_VERSION = 3

# ---------------------------------------------------------------- 数据源
HTTP_METHODS = ["GET", "POST", "PUT", "PATCH"]

# (值, 界面文字, 说明)
BODY_TYPES = [
    ("form", "表单 form-urlencoded", "Content-Type: application/x-www-form-urlencoded"),
    ("multipart", "表单 multipart/form-data",
     "Content-Type: multipart/form-data；字段值里的对象/数组会转成 JSON 字符串发送"),
    ("json", "JSON", "Content-Type: application/json，参数按 JSON 对象发送"),
    ("raw", "原始文本", "直接发送原始字符串（模板渲染后）"),
    ("none", "无请求体", "GET/DELETE 常用"),
]

# 参数/签名注入位置
INJECT_POSITIONS = [
    ("header", "请求头 Header"),
    ("query", "URL 参数 Query"),
    ("body", "请求体 Body"),
]

AUTH_TYPES = [
    ("none", "无鉴权"),
    ("basic", "Basic 账号密码"),
    ("bearer", "Bearer Token"),
    ("api_key", "API Key（可放 Header/Query/Body）"),
    ("sign", "自定义签名（MD5/HMAC 等）"),
    ("login_token", "先登录换 Token"),
    ("oauth2", "OAuth2 客户端凭证"),
]

SIGN_ALGOS = [
    ("md5", "MD5"),
    ("sha1", "SHA1"),
    ("sha256", "SHA256"),
    ("hmac_md5", "HMAC-MD5"),
    ("hmac_sha1", "HMAC-SHA1"),
    ("hmac_sha256", "HMAC-SHA256"),
]

TIMESTAMP_UNITS = [("s", "秒（10 位）"), ("ms", "毫秒（13 位）")]

# ---------------------------------------------------------------- 分页
PAGINATION_STYLES = [
    ("none", "不分页（只请求一次）"),
    ("page", "页码：page / size"),
    ("offset", "偏移：offset / limit"),
    ("cursor", "游标：响应里返回 token，下一页带上"),
    ("next_link", "下一页链接：响应里返回完整 URL"),
    ("link_header", "HTTP Link 响应头"),
    ("record_cursor", "记录游标：按记录某字段的最大值翻页"),
]

# ---------------------------------------------------------------- 写入
WRITE_MODES = [
    ("upsert", "增量写入（按主键：有则更新，无则新增）"),
    ("append", "仅追加（不去重）"),
    ("refresh", "覆盖写入（先清空目标表再写，失败自动回滚）"),
]

# 目标列类型
COLUMN_KINDS = [
    ("str", "短文本 str"),
    ("text", "长文本 text"),
    ("int", "整数 int"),
    ("float", "小数 float"),
    ("date", "日期 date"),
    ("datetime", "日期时间 datetime"),
    ("blob", "二进制 blob"),
]

# 值清洗动作（可串联，界面上按顺序执行）
TRANSFORMS = [
    ("trim", "去首尾空格"),
    ("strip", "去所有空白"),
    ("upper", "转大写"),
    ("lower", "转小写"),
    ("digits", "只保留数字"),
    ("int", "转整数"),
    ("float", "转小数"),
    ("date", "转日期 YYYY-MM-DD"),
    ("datetime", "转日期时间"),
    ("empty_null", "空字符串转 NULL"),
    ("md5", "MD5"),
    ("md5_prefix", "MD5 加前缀"),
    ("json", "转 JSON 文本"),
    ("bool01", "布尔转 1/0"),
]

DB_TYPES = ["SQL Server", "MySQL", "Oracle", "PostgreSQL", "SQLite"]

# 增量策略
INCREMENTAL_MODES = [
    ("none", "全量拉取"),
    ("param", "用上次成功的游标值作为接口参数"),
    ("early_stop", "接口按时间倒序，遇到旧数据就停"),
]

# 记录抽取说明（界面提示用）
RECORDS_PATH_HINT = "记录数组所在位置，如：items、data.list、$.data[*]；留空表示响应本身就是数组"

TEMPLATE_VARS = [
    ("{now}", "当前时间，可写成 {now:%Y-%m-%d %H:%M:%S}"),
    ("{today}", "今天 00:00，可写成 {today:%Y-%m-%d}"),
    ("{timestamp}", "当前时间戳"),
    ("{page}", "当前页码"),
    ("{offset}", "当前偏移量"),
    ("{limit}", "每页条数"),
    ("{cursor}", "上一页返回的游标"),
    ("{row_no}", "行号（从 1 开始）"),
    ("{last_run}", "上次成功同步时间"),
    ("{api_key} / {api_secret}", "鉴权里填写的主账号/密钥"),
    ("{uuid}", "32 位随机串"),
]
