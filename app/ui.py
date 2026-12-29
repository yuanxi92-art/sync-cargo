# -*- coding: utf-8 -*-
"""主窗口：数据源 / 鉴权 / 分页响应 / 字段映射 / 数据库 / 运行 / 计划。"""
import copy
import datetime
import json
import os
import re

from PySide6.QtCore import QObject, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog,
                               QFileDialog, QFormLayout, QGroupBox, QHBoxLayout, QHeaderView,
                               QInputDialog, QLabel, QLineEdit, QMainWindow, QMessageBox,
                               QPlainTextEdit, QProgressBar, QProgressDialog, QPushButton,
                               QScrollArea, QSpinBox, QSplitter, QTableWidget, QTableWidgetItem,
                               QTabWidget, QVBoxLayout, QWidget)

from . import config as cfgmod
from . import template as tpl
from .config import DEFAULT_CONFIG, load_config, save_config, validate
from .constants import (APP_NAME, APP_VERSION, AUTH_TYPES, BODY_TYPES, COLUMN_KINDS, DB_TYPES,
                        HTTP_METHODS, INCREMENTAL_MODES, INJECT_POSITIONS, PAGINATION_STYLES,
                        RECORDS_PATH_HINT, SIGN_ALGOS, TEMPLATE_VARS, TIMESTAMP_UNITS, TRANSFORMS,
                        WRITE_MODES)
from .dbs import DbError, make_adapter
from .mapping import Mapper
from .scheduler import Scheduler
from .source import HttpSource
from .sync import SyncEngine
from .ui_widgets import TableEditor, check, combo, edit, form, lab, set_combo, spin


# ---------------------------------------------------------------- 后台线程
class Worker(QObject):
    log = Signal(str)
    stats = Signal(dict)
    state = Signal(str)
    done = Signal(dict)
    fail = Signal(str)

    def __init__(self, engine):
        super().__init__()
        self.engine = engine

    def run(self):
        try:
            st = self.engine.run_once()
            self.done.emit(st)
        except Exception as e:  # 引擎已把细节写进日志，这里只报一句
            self.fail.emit(f"{type(e).__name__}: {e}")


class ActionWorker(QObject):
    """把短时网络/数据库探测放到后台线程执行，避免主窗口卡死未响应。"""
    ok = Signal(object)
    fail = Signal(str)

    def __init__(self, fn):
        super().__init__()
        self._fn = fn

    def run(self):
        try:
            self.ok.emit(self._fn())
        except Exception as e:
            self.fail.emit(str(e))


def _scroll(inner):
    sc = QScrollArea()
    sc.setWidgetResizable(True)
    sc.setWidget(inner)
    return sc


def _kind_of_dbtype(t):
    t = (t or "").lower()
    if any(k in t for k in ("int", "number", "decimal", "numeric")):
        return "int"
    if any(k in t for k in ("float", "double", "real", "money")):
        return "float"
    if "timestamp" in t or "datetime" in t:
        return "datetime"
    if "date" in t:
        return "date"
    if any(k in t for k in ("text", "clob", "long")):
        return "text"
    if any(k in t for k in ("blob", "binary", "image", "raw")):
        return "blob"
    return "str"


class MainWindow(QMainWindow):
    sched_fire = Signal()
    sched_log = Signal(str)

    def __init__(self):
        super().__init__()
        self.cfg = load_config()
        self.engine = None
        self.worker = None
        self.thread = None
        self.scheduler = None
        self._scheduled_run = False
        self._sched_cfg = {"schedule": dict(self.cfg.get("schedule") or {})}
        self._preview_records = []
        self.setWindowTitle(f"{APP_NAME} v{APP_VERSION}")
        self.resize(1180, 880)
        self._build_ui()
        self._load_to_ui()
        self.sched_fire.connect(self._on_sched)
        self.sched_log.connect(self._on_log)
        self._start_scheduler_if_needed()

    # ================================================================ 布局
    def _build_ui(self):
        central = QWidget()
        lay = QVBoxLayout(central)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(6)

        # 顶部：配置档案
        top = QHBoxLayout()
        top.addWidget(lab("配置档案"))
        self.c_profile = QComboBox()
        self.c_profile.setMinimumWidth(220)
        top.addWidget(self.c_profile)
        for text, slot in (("载入", self._profile_load), ("保存", self._profile_save),
                           ("另存为…", self._profile_save_as), ("删除", self._profile_delete),
                           ("导入…", self._profile_import), ("导出…", self._profile_export),
                           ("载入模板", self._preset_load), ("新建空白", self._new_blank)):
            b = QPushButton(text)
            b.setMinimumWidth(76)
            b.clicked.connect(slot)
            top.addWidget(b)
        top.addStretch(1)
        top.addWidget(lab(f"v{APP_VERSION}"))
        lay.addLayout(top)

        self.tabs = QTabWidget()
        self.tabs.addTab(_scroll(self._tab_source()), "① 数据源")
        self.tabs.addTab(_scroll(self._tab_auth()), "② 鉴权")
        self.tabs.addTab(_scroll(self._tab_paging()), "③ 分页与响应")
        self.tabs.addTab(_scroll(self._tab_mapping()), "④ 字段映射")
        self.tabs.addTab(_scroll(self._tab_db()), "⑤ 数据库")
        self.tabs.addTab(self._tab_run(), "⑥ 运行")
        self.tabs.addTab(_scroll(self._tab_schedule()), "⑦ 计划")
        lay.addWidget(self.tabs, 1)
        self.setCentralWidget(central)
        self.statusBar().showMessage("就绪")

    # ---------------------------------------------------------------- ① 数据源
    def _tab_source(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        f = form()
        self.e_name = edit()
        self.e_base = edit(ph="https://api.example.com")
        self.c_method = combo([(m, m) for m in HTTP_METHODS])
        self.e_path = edit(ph="/api/v1/items")
        self.c_bodytype = combo(BODY_TYPES)
        f.addRow(lab("任务名称", "只用于标识，不影响请求"), self.e_name)
        f.addRow(lab("接口地址", "不含路径的部分，如 https://open.example.com"), self.e_base)
        f.addRow(lab("请求方法"), self.c_method)
        f.addRow(lab("请求路径", "如 /Business/ObtainCabinets"), self.e_path)
        f.addRow(lab("请求体类型", "GET 一般选「无请求体」"), self.c_bodytype)
        lay.addLayout(f)

        lay.addWidget(lab("固定请求头", "值支持模板变量，见下方提示"))
        self.t_headers = TableEditor([{"key": "name", "label": "请求头", "width": 240},
                                      {"key": "value", "label": "值", "width": 520}], height=100)
        lay.addWidget(self.t_headers)

        lay.addWidget(lab("接口参数", "固定参数；留空或取消勾选就不发送。值可以写 {today:%Y-%m-%d}"))
        self.t_params = TableEditor([
            {"key": "enabled", "label": "启用", "kind": "check", "width": 50, "default": True},
            {"key": "name", "label": "参数名", "width": 220},
            {"key": "value", "label": "值 / 模板", "width": 420},
        ], height=150)
        lay.addWidget(self.t_params)

        lay.addWidget(lab("请求体字段", "仅 POST/PUT/PATCH 且请求体为 JSON/表单时使用；GET 会自动并入 URL 参数"))
        self.t_body = TableEditor([{"key": "name", "label": "字段名", "width": 240},
                                   {"key": "value", "label": "值 / 模板", "width": 520}], height=110)
        lay.addWidget(self.t_body)

        lay.addWidget(lab("原始请求体", "请求体类型选「原始文本」时使用，可写完整 JSON 模板"))
        self.e_bodyraw = QPlainTextEdit()
        self.e_bodyraw.setMaximumHeight(90)
        lay.addWidget(self.e_bodyraw)

        f2 = form()
        self.e_records = edit(ph="items")
        self.e_records.setToolTip(RECORDS_PATH_HINT)
        f2.addRow(lab("记录位置", RECORDS_PATH_HINT), self.e_records)
        lay.addLayout(f2)

        row = QHBoxLayout()
        b_test = QPushButton("测试接口")
        b_test.clicked.connect(self._test_api)
        b_prev = QPushButton("预览数据")
        b_prev.clicked.connect(self._preview_data)
        row.addWidget(b_test)
        row.addWidget(b_prev)
        row.addStretch(1)
        lay.addLayout(row)

        tips = QLabel("可用变量：" + "；".join(f"{k} {v}" for k, v in TEMPLATE_VARS))
        tips.setWordWrap(True)
        tips.setStyleSheet("color:#666;")
        lay.addWidget(tips)
        lay.addStretch(1)
        return w

    # ---------------------------------------------------------------- ② 鉴权
    def _tab_auth(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        f = form()
        self.c_auth = combo(AUTH_TYPES)
        self.c_auth.currentIndexChanged.connect(self._sync_auth)
        f.addRow(lab("鉴权方式"), self.c_auth)
        lay.addLayout(f)

        # 通用凭据
        self.g_cred = QGroupBox("凭据")
        cf = form(self.g_cred)
        self.e_apikey = edit()
        self.e_apisecret = edit()
        self.e_username = edit()
        self.e_password = edit()
        self.e_password.setEchoMode(QLineEdit.Password)
        self.e_token = edit()
        self.e_token.setEchoMode(QLineEdit.Password)
        self.e_tokenheader = edit("Authorization")
        self.e_tokenprefix = edit("Bearer ")
        self.c_tokenin = combo(INJECT_POSITIONS)
        cf.addRow(lab("api_key / 账号"), self.e_apikey)
        cf.addRow(lab("api_secret / 密钥"), self.e_apisecret)
        cf.addRow(lab("用户名"), self.e_username)
        cf.addRow(lab("密码"), self.e_password)
        cf.addRow(lab("Token"), self.e_token)
        cf.addRow(lab("Token 请求头"), self.e_tokenheader)
        cf.addRow(lab("Token 前缀", "如 Bearer ，留空则原样"), self.e_tokenprefix)
        cf.addRow(lab("Token 位置"), self.c_tokenin)
        lay.addWidget(self.g_cred)

        # API Key
        self.g_key = QGroupBox("API Key 位置")
        kf = form(self.g_key)
        self.e_keyname = edit("X-API-Key")
        self.c_keyin = combo(INJECT_POSITIONS)
        kf.addRow(lab("参数名"), self.e_keyname)
        kf.addRow(lab("放哪里"), self.c_keyin)
        lay.addWidget(self.g_key)

        # 签名
        self.g_sign = QGroupBox("签名参数")
        sf = form(self.g_sign)
        self.c_signalgo = combo(SIGN_ALGOS)
        self.c_signencode = combo([("hex", "十六进制 hex"), ("base64", "Base64")])
        self.e_signtpl = edit()
        self.e_signname = edit("sign")
        self.c_signin = combo(INJECT_POSITIONS)
        self.e_tsname = edit("timeStamp")
        self.c_tsin = combo(INJECT_POSITIONS)
        self.c_tsunit = combo(TIMESTAMP_UNITS)
        self.chk_signupper = check("签名结果转大写")
        self.e_extra = edit(ph='{"apiKey":"{api_key}"}')
        self.c_extrain = combo(INJECT_POSITIONS)
        sf.addRow(lab("算法"), self.c_signalgo)
        sf.addRow(lab("签名编码"), self.c_signencode)
        sf.addRow(lab("签名原文模板", "如 {api_key}{api_secret}{timestamp} 或 "
                                    "{params_sorted}&key={api_secret}"), self.e_signtpl)
        sf.addRow(lab("签名字段名"), self.e_signname)
        sf.addRow(lab("签名放哪里"), self.c_signin)
        sf.addRow(lab("时间戳字段名"), self.e_tsname)
        sf.addRow(lab("时间戳放哪里"), self.c_tsin)
        sf.addRow(lab("时间戳单位"), self.c_tsunit)
        sf.addRow(lab(""), self.chk_signupper)
        sf.addRow(lab("额外字段", "如 {\"apiKey\":\"{api_key}\"}"), self.e_extra)
        sf.addRow(lab("额外字段放哪里"), self.c_extrain)
        btn = QPushButton("试算签名")
        btn.clicked.connect(self._try_sign)
        self.lab_sign = lab("")
        self.lab_sign.setWordWrap(True)
        self.lab_sign.setStyleSheet("color:#1a7f37;")
        sf.addRow(btn, self.lab_sign)
        lay.addWidget(self.g_sign)

        # 登录取 token
        self.g_login = QGroupBox("先登录换 Token")
        lf = form(self.g_login)
        self.e_loginpath = edit(ph="/auth/login")
        self.c_loginmethod = combo([(m, m) for m in HTTP_METHODS])
        self.c_loginbtype = combo(BODY_TYPES)
        self.e_loginpayload = edit(ph='{"username":"{username}","password":"{password}"}')
        self.e_tokenpath = edit(ph="$.data.token")
        self.s_tokenexpire = spin(3600, 0, 864000)
        lf.addRow(lab("登录路径"), self.e_loginpath)
        lf.addRow(lab("登录请求方法"), self.c_loginmethod)
        lf.addRow(lab("登录请求体类型"), self.c_loginbtype)
        lf.addRow(lab("登录请求体", "JSON，值支持模板"), self.e_loginpayload)
        lf.addRow(lab("Token 在响应里的路径"), self.e_tokenpath)
        lf.addRow(lab("Token 有效期（秒）"), self.s_tokenexpire)
        lay.addWidget(self.g_login)

        # OAuth2
        self.g_oauth = QGroupBox("OAuth2 客户端凭证")
        of = form(self.g_oauth)
        self.e_tokenurl = edit(ph="https://api.example.com/oauth/token")
        self.e_clientid = edit(ph="留空则沿用上方用户名")
        self.e_clientsecret = edit(ph="留空则沿用上方密码")
        self.e_clientsecret.setEchoMode(QLineEdit.Password)
        self.e_scope = edit()
        of.addRow(lab("Token 地址"), self.e_tokenurl)
        of.addRow(lab("Client ID"), self.e_clientid)
        of.addRow(lab("Client Secret"), self.e_clientsecret)
        of.addRow(lab("Scope"), self.e_scope)
        lay.addWidget(self.g_oauth)

        lay.addStretch(1)
        return w

    def _sync_auth(self):
        t = self.c_auth.currentData()
        self.g_cred.setVisible(t in ("basic", "bearer", "api_key", "sign", "login_token", "oauth2"))
        self.g_key.setVisible(t == "api_key")
        self.g_sign.setVisible(t == "sign")
        self.g_login.setVisible(t == "login_token")
        self.g_oauth.setVisible(t == "oauth2")
        # 只保留与当前方式相关的凭据输入，避免误填
        self.e_apikey.setEnabled(t in ("sign", "api_key", "bearer", "oauth2", "login_token"))
        self.e_apisecret.setEnabled(t in ("sign", "api_key", "oauth2", "login_token"))
        for w in (self.e_username, self.e_password):
            w.setEnabled(t in ("basic", "login_token", "oauth2"))
        for w in (self.e_token, self.e_tokenheader, self.e_tokenprefix, self.c_tokenin):
            w.setEnabled(t in ("bearer", "login_token", "oauth2", "api_key"))

    def _try_sign(self):
        try:
            cfg = self._collect(quiet=True)
        except ValueError as e:
            self.lab_sign.setText(f"配置格式有误：{e}")
            return
        src = cfg["source"]
        auth = src["auth"]
        ctx = tpl.base_ctx({
            "api_key": auth.get("api_key") or "",
            "api_secret": auth.get("api_secret") or "",
            "username": auth.get("username") or "",
            "password": auth.get("password") or "",
            "page": (src.get("pagination") or {}).get("start", 1),
            "offset": (src.get("pagination") or {}).get("offset_start", 0),
            "limit": (src.get("pagination") or {}).get("page_size", 200),
            "page_size": (src.get("pagination") or {}).get("page_size", 200),
            "size": (src.get("pagination") or {}).get("page_size", 200),
            "cursor": (src.get("pagination") or {}).get("initial_cursor") or "",
            "last_run": (src.get("incremental") or {}).get("last_value") or "",
        })
        params = {}
        for p in (src.get("params") or []):
            if isinstance(p, dict) and p.get("name") and p.get("enabled", True):
                val = tpl.render(p.get("value"), ctx) if isinstance(p.get("value"), str) else p.get("value")
                if val not in (None, ""):
                    params[p["name"]] = val
        raw_body = src.get("body")
        if (src.get("body_type") or "none").lower() == "raw":
            body = tpl.render(src.get("body_raw") or "", ctx)
        elif isinstance(raw_body, dict):
            body = tpl.render_deep(raw_body, ctx)
        else:
            body = {}
        try:
            from .auth import Authenticator
            raw, sign = Authenticator.preview_sign(auth, params=params, body=body, ctx=ctx)
        except Exception as e:
            self.lab_sign.setText(f"签名失败：{e}")
            return
        self.lab_sign.setText(f"原文：{raw}\n签名：{sign}")

    # ---------------------------------------------------------------- ③ 分页与响应
    def _tab_paging(self):
        w = QWidget()
        lay = QVBoxLayout(w)

        g1 = QGroupBox("分页")
        f = form(g1)
        self.c_pagstyle = combo(PAGINATION_STYLES)
        self.c_pagstyle.currentIndexChanged.connect(self._sync_pag)
        self.c_inject = combo([("query", "URL 参数 Query"), ("body", "请求体 Body"),
                               ("both", "两处都放")])
        self.e_pageparam = edit("page")
        self.e_sizeparam = edit("size")
        self.s_start = spin(1, 0, 1000000)
        self.e_offsetparam = edit("offset")
        self.e_limitparam = edit("limit")
        self.s_offsetstart = spin(0, 0, 100000000)
        self.e_cursorparam = edit("cursor")
        self.e_cursorpath = edit(ph="$.data.nextCursor")
        self.e_cursorfield = edit(ph="updated_at")
        self.c_cursoragg = combo([("max", "取最大值（升序翻页）"), ("min", "取最小值")])
        self.e_nextlink = edit(ph="$.data.next")
        self.s_pagesize = spin(200, 1, 5000)
        self.s_maxpages = spin(50, 1, 100000)
        self.chk_short = check("返回条数少于每页条数就认为结束", True)
        self.chk_strict = check("页数与接口声明总数不符时报错")
        f.addRow(lab("分页方式"), self.c_pagstyle)
        f.addRow(lab("翻页参数放哪里"), self.c_inject)
        f.addRow(lab("页码参数名"), self.e_pageparam)
        f.addRow(lab("每页条数参数名"), self.e_sizeparam)
        f.addRow(lab("起始页码"), self.s_start)
        f.addRow(lab("偏移参数名"), self.e_offsetparam)
        f.addRow(lab("偏移步长参数名"), self.e_limitparam)
        f.addRow(lab("起始偏移"), self.s_offsetstart)
        f.addRow(lab("游标参数名"), self.e_cursorparam)
        f.addRow(lab("响应里游标的路径"), self.e_cursorpath)
        f.addRow(lab("记录游标字段"), self.e_cursorfield)
        f.addRow(lab("记录游标取值"), self.c_cursoragg)
        f.addRow(lab("下一页链接路径"), self.e_nextlink)
        f.addRow(lab("每页条数"), self.s_pagesize)
        f.addRow(lab("最多翻多少页"), self.s_maxpages)
        f.addRow(lab(""), self.chk_short)
        f.addRow(lab(""), self.chk_strict)
        lay.addWidget(g1)

        g2 = QGroupBox("响应校验（可选）")
        f2 = form(g2)
        self.e_codepath = edit(ph="code")
        self.e_success = edit(ph="1,200")
        self.e_msgpath = edit(ph="msg")
        self.e_totalpath = edit(ph="totalElements")
        f2.addRow(lab("状态码字段路径"), self.e_codepath)
        f2.addRow(lab("表示成功的值", "逗号分隔，如 1,200"), self.e_success)
        f2.addRow(lab("错误信息字段路径"), self.e_msgpath)
        f2.addRow(lab("总数在响应里的路径", "用于显示进度"), self.e_totalpath)
        lay.addWidget(g2)

        g3 = QGroupBox("增量")
        f3 = form(g3)
        self.c_incmode = combo(INCREMENTAL_MODES)
        self.e_incparam = edit(ph="updated_after")
        self.s_overlap = spin(0, 0, 365)
        self.e_incfmt = edit("%Y-%m-%d")
        self.e_incfield = edit(ph="updated_at")
        f3.addRow(lab("增量方式"), self.c_incmode)
        f3.addRow(lab("参数名", "把上次成功的游标值填进这个参数"), self.e_incparam)
        f3.addRow(lab("回退天数", "避免边界数据被漏掉"), self.s_overlap)
        f3.addRow(lab("日期格式"), self.e_incfmt)
        f3.addRow(lab("判断新旧用的字段", "「遇到旧数据就停」时使用"), self.e_incfield)
        lay.addWidget(g3)
        lay.addStretch(1)
        return w

    def _sync_pag(self):
        s = self.c_pagstyle.currentData()
        show = {
            "page": (self.e_pageparam, self.e_sizeparam, self.s_start),
            "offset": (self.e_offsetparam, self.e_limitparam, self.s_offsetstart),
            "cursor": (self.e_cursorparam, self.e_cursorpath),
            "record_cursor": (self.e_cursorparam, self.e_cursorfield, self.c_cursoragg),
            "next_link": (self.e_nextlink,),
            "link_header": (),
            "none": (),
        }.get(s, ())
        for wdg in (self.e_pageparam, self.e_sizeparam, self.s_start, self.e_offsetparam,
                    self.e_limitparam, self.s_offsetstart, self.e_cursorparam, self.e_cursorpath,
                    self.e_cursorfield, self.c_cursoragg, self.e_nextlink):
            wdg.setEnabled(wdg in show)

    # ---------------------------------------------------------------- ④ 字段映射
    def _tab_mapping(self):
        w = QWidget()
        lay = QVBoxLayout(w)

        g0 = QGroupBox("目标表与写入")
        f = form(g0)
        self.e_table = edit(ph="my_table")
        self.e_schema = edit(ph="dbo / public")
        self.c_writemode = combo(WRITE_MODES)
        self.e_keys = edit(ph="ID 或 id, type")
        self.chk_autocreate = check("目标表不存在时自动建表", True)
        self.chk_autocols = check("没有配置列时按实际数据自动建列", True)
        self.s_batch = spin(500, 1, 50000)
        f.addRow(lab("目标表"), self.e_table)
        f.addRow(lab("Schema"), self.e_schema)
        f.addRow(lab("写入模式"), self.c_writemode)
        f.addRow(lab("主键列", "增量写入按这些列判断新增/更新，逗号分隔"), self.e_keys)
        f.addRow(lab(""), self.chk_autocreate)
        f.addRow(lab(""), self.chk_autocols)
        f.addRow(lab("每批行数"), self.s_batch)
        lay.addWidget(g0)

        g1 = QGroupBox("数据结构")
        f1 = form(g1)
        self.chk_expand = check("把记录里的子数组展开成多行")
        self.e_expandpath = edit(ph="items")
        self.e_parentprefix = edit("parent.")
        self.chk_keepempty = check("子数组为空时仍保留一行（仅含上层字段）")
        self.chk_keepraw = check("保留每条记录的原始 JSON")
        self.chk_flatten = check("嵌套对象拍平成 a.b 列名", True)
        self.chk_bufferall = check("先取全量再定列（字段在后续页才出现时开启）")
        f1.addRow(lab(""), self.chk_expand)
        f1.addRow(lab("子数组路径"), self.e_expandpath)
        f1.addRow(lab("上层字段前缀", "展开后引用上层字段用 parent.xxx"), self.e_parentprefix)
        f1.addRow(lab(""), self.chk_keepempty)
        f1.addRow(lab(""), self.chk_flatten)
        f1.addRow(lab(""), self.chk_keepraw)
        f1.addRow(lab(""), self.chk_bufferall)
        lay.addWidget(g1)

        g2 = QGroupBox("列映射说明（通用）")
        tip = QLabel(
            "来源表达式支持：\n"
            "  • 字段路径：title、customer.name、data[0].id（子记录没有的字段会自动回落到上层）\n"
            "  • 展开子数组后取上层字段：parent.order_no\n"
            "  • 多个候选取第一个非空：mobile|phone|tel\n"
            "  • 模板/常量：{now:%Y-%m-%d}、{row_no}，或在「常量 / 模板」列直接写值\n"
            "  • 哈希列：@md5:列A,列B 或 @row_md5（整行算完后回填，适合当唯一键）\n"
            "  • 右侧「清洗」列可填 trim、upper、digits、date、empty_null、md5 等，逗号分隔按顺序执行\n"
            "不配列映射时会按实际返回自动建列（列名=拍平后的字段名，可直接跑通后再精修）。")
        tip.setWordWrap(True)
        gl = QVBoxLayout(g2)
        gl.addWidget(tip)
        lay.addWidget(g2)

        g3 = QGroupBox("列映射")
        b = QHBoxLayout()
        self.btn_auto = QPushButton("按预览数据自动生成")
        self.btn_auto.clicked.connect(self._auto_columns)
        self.btn_fromdb = QPushButton("从目标表导入列")
        self.btn_fromdb.clicked.connect(self._columns_from_db)
        self.btn_preview = QPushButton("预览映射结果")
        self.btn_preview.clicked.connect(self._preview_rows)
        for x in (self.btn_auto, self.btn_fromdb, self.btn_preview):
            b.addWidget(x)
        b.addStretch(1)
        g3l = QVBoxLayout(g3)
        g3l.addLayout(b)
        self.t_cols = TableEditor([
            {"key": "name", "label": "目标列", "width": 190},
            {"key": "source", "label": "来源表达式", "width": 230},
            {"key": "const", "label": "常量 / 模板", "width": 150},
            {"key": "type", "label": "类型", "kind": "combo", "options": COLUMN_KINDS, "width": 110},
            {"key": "length", "label": "长度", "kind": "int", "width": 70},
            {"key": "transform", "label": "清洗（逗号）", "width": 150},
            {"key": "on", "label": "启用", "kind": "check", "width": 50, "default": True},
        ], height=300)
        g3l.addWidget(self.t_cols)
        lay.addWidget(g3, 1)
        return w

    # ---------------------------------------------------------------- ⑤ 数据库
    def _tab_db(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        f = form()
        self.c_dbtype = combo([(t, t) for t in DB_TYPES])
        self.c_dbtype.currentIndexChanged.connect(self._sync_db)
        self.e_host = edit()
        self.e_port = edit("1433")
        self.e_database = edit()
        self.e_dbuser = edit()
        self.e_dbpwd = edit()
        self.e_dbpwd.setEchoMode(QLineEdit.Password)
        self.e_dbschema = edit()
        self.e_charset = edit()
        self.e_tds = edit()
        self.e_service = edit()
        self.e_oracleclient = edit()
        self.e_sqlitepath = edit()
        f.addRow(lab("数据库类型"), self.c_dbtype)
        f.addRow(lab("服务器"), self.e_host)
        f.addRow(lab("端口"), self.e_port)
        f.addRow(lab("库名"), self.e_database)
        f.addRow(lab("用户名"), self.e_dbuser)
        f.addRow(lab("密码"), self.e_dbpwd)
        f.addRow(lab("Schema"), self.e_dbschema)
        f.addRow(lab("字符集"), self.e_charset)
        f.addRow(lab("TDS 版本", "SQL Server 专用，留空自动尝试"), self.e_tds)
        f.addRow(lab("服务名", "Oracle 专用"), self.e_service)
        f.addRow(lab("Oracle 客户端目录", "旧版库需要 Instant Client"), self.e_oracleclient)
        f.addRow(lab("SQLite 文件"), self.e_sqlitepath)
        lay.addLayout(f)

        row = QHBoxLayout()
        b_test = QPushButton("测试连接")
        b_test.clicked.connect(self._test_db)
        b_tables = QPushButton("读表列表")
        b_tables.clicked.connect(self._load_tables)
        self.c_tables = QComboBox()
        self.c_tables.setMinimumWidth(260)
        b_cols = QPushButton("读列并填进映射")
        b_cols.clicked.connect(self._load_table_cols)
        row.addWidget(b_test)
        row.addWidget(b_tables)
        row.addWidget(self.c_tables, 1)
        row.addWidget(b_cols)
        lay.addLayout(row)

        self.lab_db = QLabel("")
        self.lab_db.setWordWrap(True)
        lay.addWidget(self.lab_db)
        lay.addStretch(1)
        return w

    def _sync_db(self):
        t = self.c_dbtype.currentData()
        sqlite = t == "SQLite"
        oracle = t == "Oracle"
        self.e_sqlitepath.setEnabled(sqlite)
        for w in (self.e_host, self.e_port, self.e_database, self.e_dbuser, self.e_dbpwd):
            w.setEnabled(not sqlite)
        self.e_service.setEnabled(oracle)
        self.e_oracleclient.setEnabled(oracle)
        self.e_tds.setEnabled(t == "SQL Server")
        defaults = {"SQL Server": "1433", "MySQL": "3306", "Oracle": "1521", "PostgreSQL": "5432"}
        if t in defaults and self.e_port.text().strip() in ("", "1433", "3306", "1521", "5432"):
            self.e_port.setText(defaults[t])

    # ---------------------------------------------------------------- ⑥ 运行
    def _tab_run(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        row = QHBoxLayout()
        self.btn_check = QPushButton("校验配置")
        self.btn_check.clicked.connect(self._check_cfg)
        self.btn_start = QPushButton("开始同步")
        self.btn_start.clicked.connect(lambda: self._start(False))
        self.btn_pause = QPushButton("暂停")
        self.btn_pause.clicked.connect(self._pause)
        self.btn_resume = QPushButton("继续")
        self.btn_resume.clicked.connect(self._resume)
        self.btn_stop = QPushButton("停止")
        self.btn_stop.clicked.connect(self._stop)
        self.btn_save = QPushButton("保存配置")
        self.btn_save.clicked.connect(lambda: self._save_cfg(True))
        for b in (self.btn_check, self.btn_start, self.btn_pause, self.btn_resume,
                  self.btn_stop, self.btn_save):
            b.setMinimumWidth(96)
            row.addWidget(b)
        row.addStretch(1)
        lay.addLayout(row)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        lay.addWidget(self.progress)

        self.lab_stats = QLabel("未运行")
        f = QFont()
        f.setBold(True)
        self.lab_stats.setFont(f)
        lay.addWidget(self.lab_stats)

        self.txt_log = QPlainTextEdit()
        self.txt_log.setReadOnly(True)
        self.txt_log.setMaximumBlockCount(5000)
        lay.addWidget(self.txt_log, 1)

        self._set_running(False)
        return w

    # ---------------------------------------------------------------- ⑦ 计划
    def _tab_schedule(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        f = form()
        self.chk_sched = check("启用定时同步（程序保持开着即可）")
        self.c_schedmode = combo([("interval", "每隔 N 分钟"), ("daily", "每天固定时刻")])
        self.s_interval = spin(30, 1, 10080)
        self.e_dailytime = edit("08:30")
        self.chk_schedinc = check("定时任务使用增量参数（关闭则每次全量）")
        self.chk_sched.toggled.connect(self._on_sched_changed)
        self.c_schedmode.currentIndexChanged.connect(self._on_sched_changed)
        self.s_interval.valueChanged.connect(self._on_sched_changed)
        self.e_dailytime.textChanged.connect(self._on_sched_changed)
        self.chk_schedinc.toggled.connect(self._on_sched_changed)
        f.addRow(lab(""), self.chk_sched)
        f.addRow(lab("触发方式"), self.c_schedmode)
        f.addRow(lab("间隔分钟"), self.s_interval)
        f.addRow(lab("每天时刻"), self.e_dailytime)
        f.addRow(lab(""), self.chk_schedinc)
        lay.addLayout(f)
        self.lab_next = QLabel("")
        lay.addWidget(self.lab_next)
        lay.addStretch(1)
        return w

    # ================================================================ 配置读写
    def _load_to_ui(self):
        c = self.cfg
        src = c.get("source") or {}
        auth = src.get("auth") or {}
        pag = src.get("pagination") or {}
        inc = src.get("incremental") or {}
        t = c.get("transform") or {}
        tgt = c.get("target") or {}
        db = c.get("db") or {}
        rt = c.get("runtime") or {}
        sch = c.get("schedule") or {}

        self.e_name.setText(c.get("name") or "")
        self.e_base.setText(src.get("base_url") or "")
        set_combo(self.c_method, src.get("method") or "GET")
        self.e_path.setText(src.get("path") or "")
        set_combo(self.c_bodytype, src.get("body_type") or "none")
        self.t_headers.set_rows([{"name": k, "value": v}
                                 for k, v in (src.get("headers") or {}).items()])
        self.t_params.set_rows(src.get("params") or [])
        self.t_body.set_rows([{"name": k, "value": v}
                              for k, v in (src.get("body") or {}).items()])
        self.e_bodyraw.setPlainText(src.get("body_raw") or "")
        self.e_records.setText(src.get("records_path") or "")

        set_combo(self.c_auth, auth.get("type") or "none")
        self.e_apikey.setText(auth.get("api_key") or "")
        self.e_apisecret.setText(auth.get("api_secret") or "")
        self.e_username.setText(auth.get("username") or "")
        self.e_password.setText(auth.get("password") or "")
        self.e_token.setText(auth.get("token") or "")
        self.e_tokenheader.setText(auth.get("token_header") or "Authorization")
        self.e_tokenprefix.setText(auth.get("token_prefix") if auth.get("token_prefix") is not None else "Bearer ")
        set_combo(self.c_tokenin, auth.get("token_in") or "header")
        self.e_keyname.setText(auth.get("key_name") or "X-API-Key")
        set_combo(self.c_keyin, auth.get("key_in") or "header")
        set_combo(self.c_signalgo, auth.get("sign_algo") or "md5")
        set_combo(self.c_signencode, auth.get("sign_encode") or "hex")
        self.e_signtpl.setText(auth.get("sign_template") or "")
        self.e_signname.setText(auth.get("sign_name") or "sign")
        set_combo(self.c_signin, auth.get("sign_in") or "body")
        self.e_tsname.setText(auth.get("timestamp_name") or "")
        set_combo(self.c_tsin, auth.get("timestamp_in") or auth.get("sign_in") or "body")
        set_combo(self.c_tsunit, auth.get("timestamp_unit") or "s")
        self.chk_signupper.setChecked(bool(auth.get("sign_upper")))
        try:
            self.e_extra.setText(json.dumps(auth.get("extra_fields") or {}, ensure_ascii=False)
                                 if auth.get("extra_fields") else "")
        except (TypeError, ValueError):
            self.e_extra.setText("")
        set_combo(self.c_extrain, auth.get("extra_in") or "body")
        self.e_loginpath.setText(auth.get("login_path") or "")
        set_combo(self.c_loginmethod, auth.get("login_method") or "POST")
        set_combo(self.c_loginbtype, auth.get("login_body_type") or "json")
        try:
            self.e_loginpayload.setText(json.dumps(auth.get("login_payload") or {}, ensure_ascii=False)
                                        if auth.get("login_payload") else "")
        except (TypeError, ValueError):
            self.e_loginpayload.setText("")
        self.e_tokenpath.setText(auth.get("token_path") or "")
        self.s_tokenexpire.setValue(int(auth.get("token_expire_seconds") or 0))
        self.e_tokenurl.setText(auth.get("token_url") or "")
        self.e_clientid.setText(auth.get("client_id") or "")
        self.e_clientsecret.setText(auth.get("client_secret") or "")
        self.e_scope.setText(auth.get("scope") or "")

        set_combo(self.c_pagstyle, pag.get("style") or "none")
        set_combo(self.c_inject, pag.get("inject") or "query")
        self.e_pageparam.setText(pag.get("page_param") or "page")
        self.e_sizeparam.setText(pag.get("size_param") or "size")
        self.s_start.setValue(int(pag.get("start") if pag.get("start") is not None else 1))
        self.e_offsetparam.setText(pag.get("offset_param") or "offset")
        self.e_limitparam.setText(pag.get("limit_param") or "limit")
        self.s_offsetstart.setValue(int(pag.get("offset_start") or 0))
        self.e_cursorparam.setText(pag.get("cursor_param") or "cursor")
        self.e_cursorpath.setText(pag.get("cursor_path") or "")
        self.e_cursorfield.setText(pag.get("cursor_field") or "")
        set_combo(self.c_cursoragg, pag.get("cursor_agg") or "max")
        self.e_nextlink.setText(pag.get("next_link_path") or "")
        self.s_pagesize.setValue(int(pag.get("page_size") or 200))
        self.s_maxpages.setValue(int(pag.get("max_pages") or 50))
        self.chk_short.setChecked(bool(pag.get("stop_when_short", True)))
        self.chk_strict.setChecked(bool(pag.get("strict_total")))

        resp = src.get("response") or {}
        self.e_codepath.setText(resp.get("code_path") or "")
        vals = resp.get("success_values") or []
        self.e_success.setText(",".join(str(x) for x in vals))
        self.e_msgpath.setText(resp.get("message_path") or "")
        self.e_totalpath.setText(resp.get("total_path") or "")

        set_combo(self.c_incmode, inc.get("mode") or "none")
        self.e_incparam.setText(inc.get("param") or "")
        self.s_overlap.setValue(int(inc.get("overlap_days") or 0))
        self.e_incfmt.setText(inc.get("date_format") or "%Y-%m-%d")
        self.e_incfield.setText(inc.get("early_stop_field") or "")

        self.e_table.setText(tgt.get("table") or "")
        self.e_schema.setText(tgt.get("schema") or "")
        set_combo(self.c_writemode, tgt.get("write_mode") or "upsert")
        self.e_keys.setText(", ".join(tgt.get("key_columns") or []))
        self.chk_autocreate.setChecked(bool(tgt.get("auto_create", True)))
        self.chk_autocols.setChecked(bool(tgt.get("auto_columns", True)))
        self.s_batch.setValue(int(tgt.get("batch_size") or 500))

        expand = t.get("expand") or {}
        self.chk_expand.setChecked(bool(expand.get("enabled")))
        self.e_expandpath.setText(expand.get("path") or "")
        self.e_parentprefix.setText(expand.get("parent_prefix") or "parent.")
        self.chk_keepempty.setChecked(bool(expand.get("keep_empty")))
        self.chk_keepraw.setChecked(bool(t.get("keep_raw")))
        self.chk_flatten.setChecked(bool(t.get("flatten", True)))
        self.chk_bufferall.setChecked(bool(tgt.get("buffer_all")))

        rows = []
        for c0 in (tgt.get("columns") or []):
            rows.append({
                "name": c0.get("name") or "", "source": c0.get("source") or "",
                "const": c0.get("const") or "", "type": c0.get("type") or "",
                "length": int(c0.get("length") or 0),
                "transform": ",".join(c0.get("transform") or []),
                "on": c0.get("enabled", True),
            })
        self.t_cols.set_rows(rows)

        set_combo(self.c_dbtype, db.get("type") or "SQL Server")
        self.e_host.setText(db.get("host") or "")
        self.e_port.setText(str(db.get("port") or ""))
        self.e_database.setText(db.get("database") or "")
        self.e_dbuser.setText(db.get("user") or "")
        self.e_dbpwd.setText(db.get("password") or "")
        self.e_dbschema.setText(db.get("schema") or "")
        self.e_charset.setText(db.get("charset") or "")
        self.e_tds.setText(db.get("tds_version") or "")
        self.e_service.setText(db.get("service") or "")
        self.e_oracleclient.setText(db.get("oracle_client") or "")
        self.e_sqlitepath.setText(db.get("sqlite_path") or "")

        self.chk_sched.setChecked(bool(sch.get("enabled")))
        set_combo(self.c_schedmode, sch.get("mode") or "interval")
        self.s_interval.setValue(int(sch.get("interval_min") or 30))
        self.e_dailytime.setText(sch.get("daily_time") or "08:30")
        self.chk_schedinc.setChecked(bool(sch.get("use_incremental")))

        self._sync_auth()
        self._sync_pag()
        self._sync_db()
        self._refresh_profiles(clear_unmatched=True)
        self._on_sched_changed()

    def _collect(self, quiet=False):
        c = copy.deepcopy(self.cfg)
        src = c.setdefault("source", {})
        auth = src.setdefault("auth", {})
        pag = src.setdefault("pagination", {})
        inc = src.setdefault("incremental", {})
        t = c.setdefault("transform", {})
        tgt = c.setdefault("target", {})
        db = c.setdefault("db", {})

        c["name"] = self.e_name.text().strip() or "未命名任务"
        src["base_url"] = self.e_base.text().strip()
        src["method"] = self.c_method.currentData()
        src["path"] = self.e_path.text().strip()
        src["body_type"] = self.c_bodytype.currentData()
        src["headers"] = {r["name"]: r["value"] for r in self.t_headers.rows() if r.get("name")}
        src["params"] = [{"name": r["name"], "value": r.get("value", ""),
                          "enabled": bool(r.get("enabled", True))}
                         for r in self.t_params.rows() if r.get("name")]
        src["body"] = {r["name"]: r.get("value", "") for r in self.t_body.rows() if r.get("name")}
        src["body_raw"] = self.e_bodyraw.toPlainText()
        src["records_path"] = self.e_records.text().strip()

        auth["type"] = self.c_auth.currentData()
        auth["api_key"] = self.e_apikey.text().strip()
        auth["api_secret"] = self.e_apisecret.text()
        auth["username"] = self.e_username.text()
        auth["password"] = self.e_password.text()
        auth["token"] = self.e_token.text()
        auth["token_header"] = self.e_tokenheader.text().strip() or "Authorization"
        auth["token_prefix"] = self.e_tokenprefix.text()
        auth["token_in"] = self.c_tokenin.currentData()
        auth["key_name"] = self.e_keyname.text().strip() or "X-API-Key"
        auth["key_in"] = self.c_keyin.currentData()
        auth["sign_algo"] = self.c_signalgo.currentData()
        auth["sign_encode"] = self.c_signencode.currentData() or "hex"
        auth["sign_template"] = self.e_signtpl.text()
        auth["sign_name"] = self.e_signname.text().strip() or "sign"
        auth["sign_in"] = self.c_signin.currentData()
        auth["timestamp_name"] = self.e_tsname.text().strip()
        auth["timestamp_in"] = self.c_tsin.currentData()
        auth["timestamp_unit"] = self.c_tsunit.currentData()
        auth["sign_upper"] = self.chk_signupper.isChecked()
        raw_extra = self.e_extra.text().strip()
        if raw_extra:
            try:
                extra = json.loads(raw_extra)
                if not isinstance(extra, dict):
                    raise ValueError("额外字段必须是 JSON 对象")
                auth["extra_fields"] = extra
            except ValueError:
                if quiet:
                    raise ValueError("鉴权「额外字段」需要是 JSON 对象")
                QMessageBox.warning(self, "额外字段格式不对", "「额外字段」需要是 JSON 对象，已按空处理")
                auth["extra_fields"] = {}
        else:
            auth["extra_fields"] = {}
        auth["extra_in"] = self.c_extrain.currentData()
        auth["login_path"] = self.e_loginpath.text().strip()
        auth["login_method"] = self.c_loginmethod.currentData() or "POST"
        auth["login_body_type"] = self.c_loginbtype.currentData()
        payload = self.e_loginpayload.text().strip()
        if payload:
            try:
                p2 = json.loads(payload)
                if not isinstance(p2, dict):
                    raise ValueError("登录请求体必须是 JSON 对象")
                auth["login_payload"] = p2
            except ValueError:
                if quiet:
                    raise ValueError("鉴权「登录请求体」需要是 JSON 对象")
                auth["login_payload"] = {}
        else:
            auth["login_payload"] = {}
        auth["token_path"] = self.e_tokenpath.text().strip()
        auth["token_expire_seconds"] = self.s_tokenexpire.value()
        auth["token_url"] = self.e_tokenurl.text().strip()
        auth["client_id"] = self.e_clientid.text().strip()
        auth["client_secret"] = self.e_clientsecret.text()
        auth["scope"] = self.e_scope.text().strip()

        pag["style"] = self.c_pagstyle.currentData()
        pag["inject"] = self.c_inject.currentData()
        pag["page_param"] = self.e_pageparam.text().strip()
        pag["size_param"] = self.e_sizeparam.text().strip()
        pag["start"] = self.s_start.value()
        pag["offset_param"] = self.e_offsetparam.text().strip()
        pag["limit_param"] = self.e_limitparam.text().strip()
        pag["offset_start"] = self.s_offsetstart.value()
        pag["cursor_param"] = self.e_cursorparam.text().strip()
        pag["cursor_path"] = self.e_cursorpath.text().strip()
        pag["cursor_field"] = self.e_cursorfield.text().strip()
        pag["cursor_agg"] = self.c_cursoragg.currentData()
        pag["next_link_path"] = self.e_nextlink.text().strip()
        pag["page_size"] = self.s_pagesize.value()
        pag["max_pages"] = self.s_maxpages.value()
        pag["stop_when_short"] = self.chk_short.isChecked()
        pag["strict_total"] = self.chk_strict.isChecked()

        src["response"] = {
            "code_path": self.e_codepath.text().strip(),
            "success_values": [x.strip() for x in re.split(r"[,，]", self.e_success.text()) if x.strip()],
            "message_path": self.e_msgpath.text().strip(),
            "total_path": self.e_totalpath.text().strip(),
        }
        inc["mode"] = self.c_incmode.currentData()
        inc["param"] = self.e_incparam.text().strip()
        inc["overlap_days"] = self.s_overlap.value()
        inc["date_format"] = self.e_incfmt.text().strip() or "%Y-%m-%d"
        inc["early_stop_field"] = self.e_incfield.text().strip()

        tgt["table"] = self.e_table.text().strip()
        tgt["schema"] = self.e_schema.text().strip()
        tgt["write_mode"] = self.c_writemode.currentData()
        tgt["key_columns"] = [x.strip() for x in re.split(r"[,，]", self.e_keys.text()) if x.strip()]
        tgt["auto_create"] = self.chk_autocreate.isChecked()
        tgt["auto_columns"] = self.chk_autocols.isChecked()
        tgt["batch_size"] = self.s_batch.value()
        if self.chk_bufferall.isChecked():
            tgt["buffer_all"] = True
        else:
            tgt.pop("buffer_all", None)
        cols = []
        for r in self.t_cols.rows():
            if not r.get("name"):
                continue
            cols.append({
                "name": r["name"], "source": r.get("source", ""), "const": r.get("const", ""),
                "type": r.get("type") or "", "length": int(r.get("length") or 0),
                "transform": [x.strip() for x in re.split(r"[,，]", str(r.get("transform") or ""))
                              if x.strip()],
                "enabled": bool(r.get("on", True)),
            })
        tgt["columns"] = cols

        t["flatten"] = self.chk_flatten.isChecked()
        exp = t.setdefault("expand", {})
        exp["enabled"] = self.chk_expand.isChecked()
        exp["path"] = self.e_expandpath.text().strip()
        exp["parent_prefix"] = self.e_parentprefix.text().strip() or "parent."
        exp["keep_empty"] = self.chk_keepempty.isChecked()
        t["keep_raw"] = self.chk_keepraw.isChecked()
        t.pop("dynamic", None)          # 旧版遗留字段，保存时清掉

        db["type"] = self.c_dbtype.currentData()
        db["host"] = self.e_host.text().strip()
        db["port"] = self.e_port.text().strip()
        db["database"] = self.e_database.text().strip()
        db["user"] = self.e_dbuser.text().strip()
        db["password"] = self.e_dbpwd.text()
        db["schema"] = self.e_dbschema.text().strip()
        db["charset"] = self.e_charset.text().strip()
        db["tds_version"] = self.e_tds.text().strip()
        db["service"] = self.e_service.text().strip()
        db["oracle_client"] = self.e_oracleclient.text().strip()
        db["sqlite_path"] = self.e_sqlitepath.text().strip()

        sch = c.setdefault("schedule", {})
        sch["enabled"] = self.chk_sched.isChecked()
        sch["mode"] = self.c_schedmode.currentData()
        sch["interval_min"] = self.s_interval.value()
        sch["daily_time"] = self.e_dailytime.text().strip() or "08:30"
        sch["use_incremental"] = self.chk_schedinc.isChecked()
        return c

    # ================================================================ 配置档案
    def _refresh_profiles(self, clear_unmatched=False):
        cur = self.c_profile.currentText()
        self.c_profile.clear()
        names = cfgmod.list_profiles()
        self.c_profile.addItems(names)
        prof = self.cfg.get("_profile")
        if prof and prof in names:
            self.c_profile.setCurrentText(prof)
        elif not clear_unmatched and cur and cur in names:
            self.c_profile.setCurrentText(cur)
        else:
            self.c_profile.setCurrentIndex(-1)

    def _profile_load(self):
        name = self.c_profile.currentText()
        if not name:
            return
        try:
            self.cfg = cfgmod.load_profile(name)
        except Exception as e:
            QMessageBox.warning(self, "载入失败", str(e))
            return
        self.cfg["_profile"] = name
        self._load_to_ui()
        self.statusBar().showMessage(f"已载入配置：{name}")

    def _profile_save(self):
        cfg = self._collect()
        raw_name = self.c_profile.currentText().strip() or cfg.get("name") or "未命名"
        name = cfgmod.safe_profile_name(raw_name)
        try:
            p = cfgmod.save_profile(name, cfg)
            save_config(cfg)
        except OSError as e:
            QMessageBox.warning(self, "保存失败", str(e))
            return
        cfg["_profile"] = name
        self.cfg = cfg
        self._refresh_profiles()
        self.c_profile.setCurrentText(name)
        self.statusBar().showMessage(f"已保存：{p}")

    def _profile_save_as(self):
        name, ok = QInputDialog.getText(self, "另存为", "配置名称：",
                                        text=self.c_profile.currentText() or self.e_name.text())
        if not ok or not name.strip():
            return
        sname = cfgmod.safe_profile_name(name.strip())
        cfg = self._collect()
        try:
            cfgmod.save_profile(sname, cfg)
        except OSError as e:
            QMessageBox.warning(self, "保存失败", str(e))
            return
        cfg["_profile"] = sname
        self.cfg = cfg
        self._refresh_profiles()
        self.c_profile.setCurrentText(sname)
        self.statusBar().showMessage(f"已另存为：{sname}")

    def _profile_delete(self):
        name = self.c_profile.currentText()
        if not name:
            return
        if QMessageBox.question(self, "删除配置", f"确定删除配置档案「{name}」？") != QMessageBox.Yes:
            return
        cfgmod.delete_profile(name)
        if self.cfg.get("_profile") == name:
            self.cfg.pop("_profile", None)
        self._refresh_profiles(clear_unmatched=True)

    def _profile_import(self):
        p, _ = QFileDialog.getOpenFileName(self, "导入配置", "", "JSON (*.json)")
        if not p:
            return
        try:
            self.cfg = load_config(p)
        except Exception as e:
            QMessageBox.warning(self, "导入失败", str(e))
            return
        self.cfg.pop("_profile", None)
        self._load_to_ui()
        self.statusBar().showMessage(f"已导入：{os.path.basename(p)}")

    def _profile_export(self):
        p, _ = QFileDialog.getSaveFileName(self, "导出配置", "config.json", "JSON (*.json)")
        if not p:
            return
        try:
            save_config(self._collect(), p)
        except OSError as e:
            QMessageBox.warning(self, "导出失败", str(e))
            return
        self.statusBar().showMessage(f"已导出：{p}")

    def _preset_load(self):
        names = cfgmod.list_presets()
        if not names:
            QMessageBox.information(self, "没有模板", "presets 目录下没有找到模板配置")
            return
        name, ok = QInputDialog.getItem(self, "载入模板", "选择内置模板：", names, 0, False)
        if not ok or not name:
            return
        try:
            self.cfg = cfgmod.load_preset(name)
        except Exception as e:
            QMessageBox.warning(self, "载入失败", str(e))
            return
        self.cfg.pop("_profile", None)
        self._load_to_ui()
        self.statusBar().showMessage(f"已载入模板：{name}（记得改数据库连接与接口凭据）")

    def _new_blank(self):
        if QMessageBox.question(self, "新建空白", "清空当前界面，回到默认配置？") != QMessageBox.Yes:
            return
        self.cfg = copy.deepcopy(DEFAULT_CONFIG)
        self.cfg.pop("_profile", None)
        self._load_to_ui()

    def _save_cfg(self, tip=False):
        cfg = self._collect()
        try:
            p = save_config(cfg)
        except OSError as e:
            QMessageBox.warning(self, "保存失败", str(e))
            return
        self.cfg = cfg
        if tip:
            self.statusBar().showMessage(f"配置已保存：{p}")

    # ================================================================ 测试与预览
    def _check_cfg(self):
        cfg = self._collect()
        problems = validate(cfg)
        if not problems:
            QMessageBox.information(self, "校验通过", "配置看起来没问题，可以开始同步了")
            return
        text = "\n".join(("❌ " if lv == "error" else "⚠ ") + m for lv, m in problems)
        QMessageBox.warning(self, "校验结果", text)

    def _test_api(self):
        cfg = self._collect()
        self.statusBar().showMessage("正在测试接口…")
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            src = HttpSource(cfg["source"], cfg["runtime"], log=lambda m: None)
            res = src.test()
            src.close()
        finally:
            QApplication.restoreOverrideCursor()
        if res.get("ok"):
            QMessageBox.information(
                self, "接口连通",
                f"HTTP {res.get('status')}，{res.get('elapsed')}s\n"
                f"本页 {res.get('count')} 条，总数 {res.get('total')}\n"
                f"URL：{res.get('url')}\n\n"
                f"记录字段：{'、'.join(res.get('keys') or [])[:800]}")
            self.statusBar().showMessage("接口测试通过")
        else:
            QMessageBox.critical(self, "接口测试失败", str(res.get("error")))
            self.statusBar().showMessage("接口测试失败")

    def _fetch_preview(self, limit=20):
        cfg = self._collect()
        src = HttpSource(cfg["source"], cfg["runtime"], log=lambda m: None)
        try:
            return src.preview(limit)
        finally:
            src.close()

    def _preview_data(self):
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            out = self._fetch_preview(20)
        finally:
            QApplication.restoreOverrideCursor()
        if not out.get("ok"):
            QMessageBox.critical(self, "预览失败", str(out.get("error")))
            return
        self._preview_records = out.get("records") or []
        self._show_records(self._preview_records, f"预览：{out.get('url')}  共 {out.get('total')} 条")

    def _show_records(self, records, title):
        dlg = QDialog(self)
        dlg.setWindowTitle(title)
        dlg.resize(980, 620)
        v = QVBoxLayout(dlg)
        rows = []
        keys = []
        for r in records:
            if isinstance(r, dict):
                flat = {}
                for k, val in r.items():
                    if isinstance(val, (dict, list)):
                        flat[k] = json.dumps(val, ensure_ascii=False)[:200]
                    else:
                        flat[k] = val
                rows.append(flat)
                for k in flat:
                    if k not in keys:
                        keys.append(k)
            else:
                rows.append({"_": r})
                if "_" not in keys:
                    keys.append("_")
        tbl = QTableWidget(len(rows), len(keys))
        tbl.setHorizontalHeaderLabels(keys)
        for i, r in enumerate(rows):
            for j, k in enumerate(keys):
                tbl.setItem(i, j, QTableWidgetItem("" if r.get(k) is None else str(r.get(k))))
        tbl.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        tbl.setEditTriggers(QAbstractItemView.NoEditTriggers)
        v.addWidget(tbl, 1)
        btn = QPushButton("关闭")
        btn.clicked.connect(dlg.accept)
        v.addWidget(btn)
        dlg.exec()

    # ---------------------------------------------------------------- 映射辅助
    def _prepare_mapper(self, records=None, force_auto=False):
        cfg = self._collect()
        if force_auto:      # 自动生成忽略现有列，强制按实际数据重新识别
            cfg["target"]["columns"] = []
            cfg["target"]["auto_columns"] = True
        if records is None:
            out = self._fetch_preview(200)
            if not out.get("ok"):
                QMessageBox.critical(self, "取数失败", str(out.get("error")))
                return None, None
            records = out.get("records") or []
        mapper = Mapper(cfg, log=lambda m: None)
        mapper.prepare(records)
        return mapper, records

    def _auto_columns(self):
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            mapper, records = self._prepare_mapper(None, force_auto=True)
        finally:
            QApplication.restoreOverrideCursor()
        if mapper is None:
            return
        cols = mapper.all_columns()
        if not cols:
            QMessageBox.information(self, "没有字段", "取到的数据里没有可用字段")
            return
        # 来源写真实的字段路径（嵌套对象是 a.b 形式），不是列名，否则拍平后的列会取不到值
        rows = [{"name": c["name"], "source": c.get("key") or c["name"], "const": "",
                 "type": c["type"] or "str", "length": c.get("length") or 0,
                 "transform": "", "on": True} for c in cols]
        self.t_cols.set_rows(rows)
        self.chk_autocols.setChecked(False)
        self.statusBar().showMessage(
            f"已按预览数据生成 {len(cols)} 列映射（来源为实际字段路径，可再改；不需要的列可取消启用）")

    def _columns_from_db(self):
        cfg = self._collect()
        table = cfg["target"].get("table")
        if not table:
            QMessageBox.information(self, "提示", "先填目标表名")
            return
        if cfg["target"].get("schema") and "." not in table:
            table = f"{cfg['target']['schema']}.{table}"
        ad = make_adapter(cfg["db"].get("type"), cfg["db"], logger=lambda m: None)
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            ad.connect()
            cols = ad.list_columns(table)
        except DbError as e:
            QMessageBox.critical(self, "读取失败", str(e))
            return
        finally:
            ad.close()
            QApplication.restoreOverrideCursor()
        rows = [{"name": c["name"], "source": "", "const": "", "type": _kind_of_dbtype(c["type"]),
                 "length": c.get("length") or 0, "transform": "", "on": True} for c in cols]
        self.t_cols.set_rows(rows)
        self.chk_autocols.setChecked(False)
        self.statusBar().showMessage(f"已导入 {len(cols)} 列，请填写来源表达式")

    def _preview_rows(self):
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            mapper, records = self._prepare_mapper(None)
        finally:
            QApplication.restoreOverrideCursor()
        if mapper is None:
            return
        pairs = list(mapper.iter_pairs(records))[:20]
        built = []
        for i, (rec, parent) in enumerate(pairs):
            built.append(mapper.build_row(rec, parent, index=i + 1))
        cols = mapper.all_columns()
        # 只显示有值的列，避免几百个空列
        used = [c["name"] for c in cols if any(r.get(c["name"]) not in (None, "") for r in built)]
        dlg = QDialog(self)
        dlg.setWindowTitle(f"映射结果预览（前 {len(built)} 行，{len(used)} 个有值的列）")
        dlg.resize(1100, 620)
        v = QVBoxLayout(dlg)
        tbl = QTableWidget(len(built), len(used))
        tbl.setHorizontalHeaderLabels(used)
        for i, r in enumerate(built):
            for j, name in enumerate(used):
                val = r.get(name)
                tbl.setItem(i, j, QTableWidgetItem("" if val is None else str(val)))
        tbl.setEditTriggers(QAbstractItemView.NoEditTriggers)
        v.addWidget(tbl, 1)
        btn = QPushButton("关闭")
        btn.clicked.connect(dlg.accept)
        v.addWidget(btn)
        dlg.exec()

    def _test_db(self):
        cfg = self._collect()
        ad = make_adapter(cfg["db"].get("type"), cfg["db"], logger=lambda m: None)
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            ad.connect()
            ver = ad.server_version()
            n = len(ad.list_tables())
            self.lab_db.setText(f"连接成功：{ver}，可见 {n} 张表")
        except DbError as e:
            self.lab_db.setText(f"连接失败：{e}")
            QMessageBox.critical(self, "连接失败", str(e))
        finally:
            ad.close()
            QApplication.restoreOverrideCursor()

    def _load_tables(self):
        cfg = self._collect()
        ad = make_adapter(cfg["db"].get("type"), cfg["db"], logger=lambda m: None)
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            ad.connect()
            tables = ad.list_tables()
        except DbError as e:
            QMessageBox.critical(self, "读取失败", str(e))
            return
        finally:
            ad.close()
            QApplication.restoreOverrideCursor()
        self.c_tables.clear()
        self.c_tables.addItems(tables)
        self.statusBar().showMessage(f"共 {len(tables)} 张表")

    def _load_table_cols(self):
        table = self.c_tables.currentText().strip() or self.e_table.text().strip()
        if not table:
            return
        self.e_table.setText(table)
        self._columns_from_db()

    # ================================================================ 运行
    def _set_running(self, running):
        self.btn_start.setEnabled(not running)
        self.btn_pause.setEnabled(running)
        self.btn_resume.setEnabled(running)
        self.btn_stop.setEnabled(running)
        self.btn_check.setEnabled(not running)

    def _start(self, scheduled=False):
        self._scheduled_run = bool(scheduled)
        if self.thread and self.thread.isRunning():
            if not scheduled:
                QMessageBox.information(self, "正在运行", "上一轮还没结束")
            else:
                self._on_log("定时触发时上一轮仍在运行，本次跳过")
            return
        try:
            cfg = self._collect()
        except Exception as e:
            if not scheduled:
                QMessageBox.warning(self, "读取界面配置失败", str(e))
            else:
                self._on_log(f"定时任务读取配置失败，本次跳过：{e}")
            return
        errs = [m for lv, m in validate(cfg) if lv == "error"]
        if errs:
            msg = "\n".join(errs)
            if not scheduled:
                QMessageBox.warning(self, "配置不完整", msg)
            else:
                # 定时任务不能弹模态框阻塞界面，否则后续定时轮次会全部停摆
                self._on_log(f"定时任务配置不完整，本次跳过：{msg}")
                self.statusBar().showMessage("定时任务配置不完整，已跳过")
            return
        try:
            save_config(cfg)
        except OSError:
            pass
        self.cfg = cfg
        # 本次运行用独立副本：定时任务是否带增量参数由计划页开关决定，关闭时本次按全量拉取；
        # 这个临时开关不写回配置文件
        run_cfg = copy.deepcopy(cfg)
        rt = run_cfg.setdefault("runtime", {})
        if scheduled and not (cfg.get("schedule") or {}).get("use_incremental"):
            rt["ignore_incremental"] = True
        else:
            rt.pop("ignore_incremental", None)
        self.worker = Worker(None)
        self.engine = SyncEngine(
            run_cfg,
            log=self.worker.log.emit,
            on_stats=lambda s, phase: self.worker.stats.emit(s),
            on_state=self.worker.state.emit,
        )
        self.worker.engine = self.engine
        self.thread = QThread()
        self.worker.moveToThread(self.thread)
        self.worker.log.connect(self._on_log)
        self.worker.stats.connect(self._on_stats)
        self.worker.state.connect(self._on_state)
        self.worker.done.connect(self._on_done)
        self.worker.fail.connect(self._on_fail)
        self.thread.started.connect(self.worker.run)
        self.worker.done.connect(self.thread.quit)
        self.worker.fail.connect(self.thread.quit)
        self.txt_log.clear()
        self._on_log(f"==== 开始同步 {datetime.datetime.now():%Y-%m-%d %H:%M:%S}"
                     f"{'（定时触发）' if scheduled else ''} ====")
        self.progress.setRange(0, 0)
        self._set_running(True)
        self.thread.start()

    def _pause(self):
        if self.engine:
            self.engine.pause()

    def _resume(self):
        if self.engine:
            self.engine.resume()

    def _stop(self):
        if self.engine:
            self.engine.stop()

    def _on_log(self, msg):
        self.txt_log.appendPlainText(msg)
        self.statusBar().showMessage(msg[-120:])

    def _on_stats(self, s):
        total = s.get("total") or 0
        if total:
            self.progress.setRange(0, int(total))
            self.progress.setValue(min(int(s.get("records") or 0), int(total)))
        self.lab_stats.setText(
            f"页 {s.get('pages')} / 记录 {s.get('records')} / 行 {s.get('rows')} / "
            f"新增 {s.get('inserted')} / 更新 {s.get('updated')} / 错误 {s.get('errors')} / "
            f"{s.get('elapsed')}s")

    def _on_state(self, st):
        if st == "paused":
            self.btn_pause.setEnabled(False)
            self.btn_resume.setEnabled(True)
        elif st == "running":
            self.btn_pause.setEnabled(True)
            self.btn_resume.setEnabled(False)

    def _on_done(self, st):
        self._set_running(False)
        self.progress.setRange(0, 100)
        self.progress.setValue(100)
        self._on_log("==== 本轮结束 ====")
        self.statusBar().showMessage(
            f"完成：新增 {st.get('inserted')}，更新 {st.get('updated')}，错误 {st.get('errors')}")
        if self.cfg.get("schedule", {}).get("enabled"):
            self.cfg["schedule"]["last_run"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            try:
                save_config(self.cfg)
            except OSError:
                pass

    def _on_fail(self, msg):
        self._set_running(False)
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self._on_log(f"失败：{msg}")
        if not self._scheduled_run:
            QMessageBox.critical(self, "同步失败", msg)
        else:
            # 定时触发失败只记日志/状态栏，不弹模态框，下一轮照常执行
            self._on_log("定时任务本轮失败，已记录，等待下一轮")
        self.statusBar().showMessage("同步失败")

    # ================================================================ 计划
    def _on_sched_changed(self, *_args):
        """计划页任一参数变化后，立即更新线程快照并重算下次运行时间。"""
        self._sched_cfg = self._sched_snapshot()
        if self.scheduler:
            self.scheduler.sync_snapshot(self._sched_cfg)
        self._refresh_next_run()

    def _start_scheduler_if_needed(self):
        self._sched_cfg = self._sched_snapshot()
        self.scheduler = Scheduler(self._cfg_for_sched, self.sched_fire.emit,
                                   log=self.sched_log.emit)
        self.scheduler.start()
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._refresh_next_run)
        self._timer.start(5000)
        self._refresh_next_run()

    def _on_sched(self):
        if self.thread and self.thread.isRunning():
            self._on_log("定时触发时上一轮仍在运行，本次跳过")
            return
        self._start(True)

    def _sched_snapshot(self):
        """只在主线程调用：只读计划页几个控件，生成普通 dict 给调度线程用。

        不调用 _collect()，避免它在非预期时机弹框或做多余工作。
        """
        try:
            return {"schedule": {
                "enabled": self.chk_sched.isChecked(),
                "mode": self.c_schedmode.currentData(),
                "interval_min": self.s_interval.value(),
                "daily_time": self.e_dailytime.text().strip() or "08:30",
                "use_incremental": self.chk_schedinc.isChecked(),
            }}
        except Exception:
            return getattr(self, "_sched_cfg", {"schedule": {}})

    def _cfg_for_sched(self):
        # 调度线程只读主线程更新好的普通 dict，不直接碰 Qt 控件
        return self._sched_cfg

    def _refresh_next_run(self):
        try:
            self._sched_cfg = self._sched_snapshot()
            nxt = self.scheduler.next_run if self.scheduler else None
            if nxt:
                self.lab_next.setText(f"下次运行：{nxt:%Y-%m-%d %H:%M:%S}")
            else:
                self.lab_next.setText("定时同步未启用")
        except Exception:
            pass

    def closeEvent(self, event):
        if self.thread and self.thread.isRunning():
            if QMessageBox.question(self, "正在运行", "同步还没结束，确定退出？") != QMessageBox.Yes:
                event.ignore()
                return
            self.engine.stop()
            self.thread.quit()
            self.thread.wait(3000)
        try:
            self.scheduler and self.scheduler.stop()
        except Exception:
            pass
        event.accept()
