# -*- coding: utf-8 -*-
"""数据库适配层：SQL Server / MySQL / Oracle 统一接口。"""
import re
import datetime
import time


class DbError(Exception):
    pass


IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$#]*$")


def split_ident(table: str):
    parts = [p for p in (table or "").strip().split(".") if p]
    if not parts or len(parts) > 2:
        raise DbError(f"表名不合法：{table}")
    for p in parts:
        if not IDENT_RE.match(p):
            raise DbError(f"表名不合法：{table}（只允许字母、数字、下划线）")
    return parts


def _is_num_type(t: str) -> bool:
    t = (t or "").lower()
    return any(k in t for k in ("int", "number", "decimal", "numeric", "float",
                                "double", "real", "money"))


def _is_date_type(t: str) -> bool:
    t = (t or "").lower()
    return "date" in t or "time" in t


class BaseAdapter:
    dialect = ""
    display = ""

    def __init__(self, profile: dict, logger=None):
        self.profile = profile or {}
        self.log = logger or (lambda m: None)
        self.conn = None
        self._meta = {}

    # -- 连接管理 ------------------------------------------------------
    def connect(self):
        raise NotImplementedError

    def close(self):
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
            self.conn = None

    def ensure(self):
        if self.conn is None:
            self.connect()
            return
        try:
            self._ping()
        except Exception:
            self.log("数据库连接已断开，正在重连…")
            self.close()
            self.connect()

    def _ping(self):
        raise NotImplementedError

    def ping_check(self) -> bool:
        """轻量探活：失败则重连一次。每页/每批调用一次，避免逐行探活的额外开销。"""
        if self.conn is None:
            self.connect()
            return True
        try:
            self._ping()
            return True
        except Exception as e:
            self.log(f"连接探活失败（{e}），尝试重连…")
            self.close()
            self.connect()
            return True

    def reset(self):
        self.close()

    def server_version(self) -> str:
        raise NotImplementedError

    # -- 结构读取 ------------------------------------------------------
    def list_tables(self):
        raise NotImplementedError

    def list_columns(self, table: str):
        """返回 [{name, type, length, nullable}]"""
        raise NotImplementedError

    def table_exists(self, table: str) -> bool:
        try:
            names = [t.lower() for t in self.list_tables()]
            t = table.lower()
            if "." in t:
                if any(n == t for n in names):
                    return True
                if self.dialect in ("oracle", "mysql", "sqlite"):
                    short = t.split(".")[-1]
                    return any(n.split(".")[-1] == short for n in names)
                return False
            short = t
            for n in names:
                if n == t or n.split(".")[-1] == short:
                    return True
            return False
        except Exception:
            return False

    # -- SQL 片段 ------------------------------------------------------
    def quote(self, ident: str) -> str:
        return ident

    def quote_table(self, table: str) -> str:
        return ".".join(self.quote(p) for p in split_ident(table))

    def placeholder(self, seq) -> str:
        raise NotImplementedError

    def build_values(self, count):
        return ", ".join(self.placeholder(i + 1) for i in range(count))

    # -- 执行 ------------------------------------------------------
    def execute(self, sql, params=None, fetch=False):
        if self.conn is None:
            self.connect()
        cur = self.conn.cursor()
        try:
            cur.execute(sql, params if params else None)
            if fetch:
                return cur.fetchall()
            try:
                return cur.rowcount
            except Exception:
                return None
        except Exception as e:
            raise DbError(f"{self.display} 执行失败：{e}\nSQL: {sql[:300]}") from e
        finally:
            try:
                cur.close()
            except Exception:
                pass

    def commit(self):
        if self.conn is not None:
            try:
                self.conn.commit()
            except Exception as e:
                msg = str(e)
                # DDL 已隐式提交时，后续 COMMIT 会报 3902，可安全忽略
                if "3902" in msg or "no corresponding BEGIN" in msg:
                    return
                raise DbError(f"{self.display} 提交事务失败：{msg}") from e

    def rollback(self):
        if self.conn is not None:
            try:
                self.conn.rollback()
            except Exception:
                pass

    # -- 业务操作 ------------------------------------------------------
    def create_standard_table(self, table: str, columns: list):
        """按逻辑列定义建表；表已存在时自动补齐新增字段（字段升级）。

        columns: [(列名, 中文说明, 类型组[, 长度])]。返回 True 仅表示"新建了表"。
        """
        # SQL Server/MySQL 的列名大小写不敏感，接口同一字段可能返回
        # “发送单位id”和“发送单位ID”两种中文名；不去重会直接建表失败。
        incoming = columns
        columns, seen = [], set()
        for c in incoming:
            name = str(c[0])
            kind = str(c[2]) if len(c) > 2 else "str"
            try:
                length = int(c[3] or 0) if len(c) > 3 else 0
            except (TypeError, ValueError):
                length = 0
            u = name.upper()
            if u in seen:
                continue
            seen.add(u)
            columns.append((name, kind, length))
        if not self.table_exists(table):
            ddl_cols = []
            for name, kind, length in columns:
                ddl_cols.append(f"{self.quote(name)} {self.map_type(kind, length)}")
            sql = f"CREATE TABLE {self.quote_table(table)} (\n  " + ",\n  ".join(ddl_cols) + "\n)"
            self.execute(sql)
            self.commit()
            return True
        # 表已存在：逐一比对字段定义，把后加的字段 ALTER 进去。
        # 老版本建的表若不加这一步，新增列会导致 INSERT 报"列名无效"整轮失败。
        try:
            existing = {str(c["name"]).lower() for c in self.list_columns(table)}
        except Exception:
            return False
        added = []
        for name, kind, length in columns:
            if name.lower() in existing:
                continue
            try:
                self.execute(self.add_column_sql(table, name, kind, length))
                self.commit()
                added.append(name)
            except DbError as e:
                self.log(f"补列 {name} 失败（本轮将跳过该列）：{e}")
        if added:
            self.log(f"表 {table} 已自动补齐 {len(added)} 个新增字段")
        return False

    def add_column_sql(self, table: str, name: str, kind: str, length: int = 0) -> str:
        """给已存在的表追加一列；SQL Server / MySQL 通用，Oracle 单独覆盖。"""
        return (f"ALTER TABLE {self.quote_table(table)} "
                f"ADD {self.quote(name)} {self.map_type(kind, length)} NULL")

    def create_unique_index(self, table: str, column: str, index_name: str):
        try:
            sql = f"CREATE UNIQUE INDEX {self.quote(index_name)} ON {self.quote_table(table)} ({self.quote(column)})"
            self.execute(sql)
            self.commit()
        except DbError as e:
            if "exist" not in str(e).lower():
                self.log(f"唯一索引创建失败（可忽略）：{e}")

    def map_type(self, kind: str, length: int = 0) -> str:
        raise NotImplementedError

    def select_keys(self, table: str, cols, key_values):
        """按多个键列各取候选行（任一命中），分块查询避免参数超限。"""
        sel = ", ".join(self.quote(c) for c in cols)
        qt = self.quote_table(table)
        out = []
        for col, vals in key_values.items():
            vals = [v for v in dict.fromkeys(vals) if v not in (None, "")]
            for i in range(0, len(vals), 500):
                chunk = vals[i:i + 500]
                sql = (f"SELECT {sel} FROM {qt} "
                       f"WHERE {self.quote(col)} IN ({self.build_values(len(chunk))})")
                out.extend(self.execute(sql, list(chunk), fetch=True) or [])
        return out

    def delete_pair(self, table: str, col1: str, val1, col2: str, val2):
        sql = (f"DELETE FROM {self.quote_table(table)} "
               f"WHERE {self.quote(col1)} = {self.placeholder(1)} "
               f"AND {self.quote(col2)} = {self.placeholder(2)}")
        self.execute(sql, [val1, val2])

    def delete_all(self, table: str, commit: bool = True):
        self.execute(f"DELETE FROM {self.quote_table(table)}")
        if commit:
            self.commit()

    def select_in(self, table: str, select_cols, where_col: str, values):
        if not values:
            return []
        cols = ", ".join(self.quote(c) for c in select_cols)
        vals = list(dict.fromkeys(values))
        out = []
        # Oracle IN 上限 1000、SQL Server 参数上限 2100；批大小由用户配置时不能整批塞进一条 IN
        for i in range(0, len(vals), 500):
            part = vals[i:i + 500]
            sql = (f"SELECT {cols} FROM {self.quote_table(table)} "
                   f"WHERE {self.quote(where_col)} IN ({self.build_values(len(part))})")
            out.extend(self.execute(sql, list(part), fetch=True) or [])
        return out

    def _execute_write(self, sql, params):
        return self.execute(sql, params)

    def _execute_many(self, sql, rows):
        if not rows:
            return
        if self.conn is None:
            self.connect()
        cur = self.conn.cursor()
        try:
            cur.executemany(sql, rows)
        except Exception as e:
            raise DbError(f"{self.display} 批量执行失败：{e}\nSQL: {sql[:300]}") from e
        finally:
            try:
                cur.close()
            except Exception:
                pass

    def insert_many(self, table: str, cols, rows, chunk: int = 0):
        """单条语句多行插入，减少网络往返。"""
        if not rows:
            return 0
        if not chunk:
            # SQL Server 的 INSERT ... VALUES 单条最多 1000 行、最多 2100 个参数
            chunk = max(1, min(len(rows), 1000, 2000 // max(1, len(cols))))
        one = "(" + ", ".join(self.placeholder(i + 1) for i in range(len(cols))) + ")"
        done = 0
        for i in range(0, len(rows), chunk):
            part = rows[i:i + chunk]
            sql = (f"INSERT INTO {self.quote_table(table)} "
                   f"({', '.join(self.quote(c) for c in cols)}) VALUES "
                   + ", ".join(one for _ in part))
            flat = [v for row in part for v in row]
            rc = self.execute(sql, flat)
            done += rc if isinstance(rc, int) and rc >= 0 else len(part)
        return done

    def update_many(self, table: str, set_cols, where_col, rows, chunk: int = 0,
                    where_col2: str = None, null2: bool = False, null_extra: str = None):
        """默认逐行更新（Oracle 等）；子类可覆盖为多行更新。

        null2=True 表示第二匹配列取 IS NULL（用于第二主键列为空的记录），
        绝不能在没有第二条件的情况下只按第一个主键批量覆盖。
        """
        if not rows or not set_cols:
            return 0
        n = len(set_cols)
        done = 0
        for r in rows:
            sql = (f"UPDATE {self.quote_table(table)} SET "
                   + ", ".join(f"{self.quote(c)} = {self.placeholder(i + 1)}"
                               for i, c in enumerate(set_cols))
                   + f" WHERE {self.quote(where_col)} = {self.placeholder(n + 1)}")
            params = list(r[:n]) + [r[n]]
            if where_col2:
                if null2:
                    sql += f" AND {self.quote(where_col2)} IS NULL"
                else:
                    sql += f" AND {self.quote(where_col2)} = {self.placeholder(n + 2)}"
                    params.append(r[n + 1])
            if null_extra:
                sql += f" AND {self.quote(null_extra)} IS NULL"
            rc = self._execute_write(sql, params)
            done += rc if isinstance(rc, int) and rc >= 0 else 1
        return done

    def insert_row(self, table: str, cols, vals):
        sql = (f"INSERT INTO {self.quote_table(table)} "
               f"({', '.join(self.quote(c) for c in cols)}) VALUES ({self.build_values(len(cols))})")
        self._execute_write(sql, list(vals))

    def update_row(self, table: str, set_cols, set_vals, where_col, where_val,
                   null_extra: str = None):
        sets = ", ".join(f"{self.quote(c)} = {self.placeholder(i + 1)}"
                         for i, c in enumerate(set_cols))
        wh = self.placeholder(len(set_cols) + 1)
        sql = f"UPDATE {self.quote_table(table)} SET {sets} WHERE {self.quote(where_col)} = {wh}"
        if null_extra:
            sql += f" AND {self.quote(null_extra)} IS NULL"
        self._execute_write(sql, list(set_vals) + [where_val])

    def count(self, table: str) -> int:
        rows = self.execute(f"SELECT COUNT(*) FROM {self.quote_table(table)}", fetch=True)
        try:
            return int(rows[0][0]) if rows else 0
        except (TypeError, ValueError, IndexError):
            return 0

    def update_where(self, table: str, set_cols, set_vals, where: dict):
        """按任意条件组合更新一行；where 里值为 None 时用 IS NULL。"""
        sets = ", ".join(f"{self.quote(c)} = {self.placeholder(i + 1)}"
                         for i, c in enumerate(set_cols))
        conds, params, seq = [], list(set_vals), len(set_cols)
        for col, val in (where or {}).items():
            if val is None:
                conds.append(f"{self.quote(col)} IS NULL")
            else:
                seq += 1
                conds.append(f"{self.quote(col)} = {self.placeholder(seq)}")
                params.append(val)
        sql = (f"UPDATE {self.quote_table(table)} SET {sets} WHERE "
               + (" AND ".join(conds) if conds else "1=1"))
        return self._execute_write(sql, params)

    def coerce(self, value, colmeta: dict):
        """按目标列类型转换值，避免类型不匹配报错。"""
        if value is None:
            return None
        if isinstance(value, str):
            value = value.strip()
            if value == "":
                return None
        ctype = (colmeta or {}).get("type", "")
        length = (colmeta or {}).get("length")
        if _is_num_type(ctype):
            if isinstance(value, (int, float)):
                return value
            s = str(value).replace(",", "").strip()
            try:
                if "." in s:
                    return float(s)
                return int(s)
            except Exception:
                return None
        if _is_date_type(ctype):
            if isinstance(value, (datetime.datetime, datetime.date)):
                return value
            s = str(value).strip().replace("T", " ")[:19]
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d", "%Y%m%d"):
                try:
                    return datetime.datetime.strptime(s, fmt)
                except Exception:
                    continue
            return None
        if isinstance(value, (bytes, bytearray, memoryview)):
            return bytes(value)
        if isinstance(value, (datetime.date, datetime.datetime)):
            return str(value)
        s = str(value)
        if length and length > 0 and len(s) > length:
            # 不再静默截断：截断会丢数据且无感知。交给数据库判断，超长会明确报错
            cname = str((colmeta or {}).get("name") or "")
            warned = getattr(self, "_len_warned", None)
            if warned is None:
                warned = self._len_warned = set()
            if cname not in warned:
                warned.add(cname)
                self.log(f"列 {cname} 的值长度 {len(s)} 超过列定义长度 {length}，"
                         f"已按原值提交；若数据库报截断/超长，请把该列类型改为 text 或加大长度")
        return s


# ------------------------------------------------------------------ SQL Server
class MssqlAdapter(BaseAdapter):
    dialect = "mssql"
    display = "SQL Server"
    TDS_LADDER = ["7.4", "7.3", "7.2", "7.1", "7.0"]
    TDS_CACHE = {}

    def __init__(self, profile, logger=None):
        super().__init__(profile, logger)
        self.tds_version = None

    def connect(self):
        try:
            import pymssql
        except ImportError as e:
            raise DbError("缺少 pymssql 驱动") from e
        p = self.profile
        host = p.get("host", "")
        try:
            port = int(p.get("port") or 1433)
        except (TypeError, ValueError):
            raise DbError(f"SQL Server 端口不合法：{p.get('port')}")
        user = p.get("user", "")
        pwd = p.get("password", "")
        dbname = p.get("database", "")
        charset = (p.get("charset") or "utf8").strip() or "utf8"
        # 中文值写入统一走 GBK 字节（见 coerce）：varchar 列收到的是 GBK 字节，nvarchar
        # 列走 Unicode。客户端字符集若填 cp936，pymssql 也会把服务端回传值按 GBK 解码，
        # 实际能正确读出中文；但工具内部统一按 utf8 处理回传字节，故这里仍纠正为 utf8，
        # 避免混用两套解码假设（不影响中文入库，仅影响客户端侧读回显示）。
        if charset.lower().replace("-", "") in ("cp936", "gbk", "gb2312", "cp20936"):
            self.log(f"字符集 {charset} 已改用 utf8：工具内部统一按 utf8 解析服务端回传值，不影响中文入库；直连查询 varchar 中文列请使用 cp936 客户端")
            charset = "utf8"
        fixed_tds = (p.get("tds_version") or "").strip()
        cache_key = (host, port, user, dbname)
        cached = self.TDS_CACHE.get(cache_key)
        if fixed_tds:
            ladder = [fixed_tds]
        elif cached:
            ladder = [cached] + [t for t in self.TDS_LADDER if t != cached]
        else:
            ladder = list(self.TDS_LADDER)
        # 整体建连预算：避免 5 个 TDS 版本 × 10s 串行叠加，让不可达主机卡 50 秒
        budget = float(p.get("connect_budget") or 15)
        t0 = time.time()
        # ① TCP 预检：pymssql 会把 DNS 失败、端口不通也包成 18456，先在这一层分离出来，
        #    既避免误报“账号或密码不正确”，也省掉对着不可达主机连试 5 个 TDS 版本。
        import socket
        # 预检超时默认取 budget 与 6 秒的较小值；慢网络下可在 config.json 的
        # db.probe_timeout 单独调大/调小，不影响后续 TDS 阶梯的总预算。
        probe_timeout = float(p.get("probe_timeout") or max(2.0, min(budget, 6.0)))
        try:
            sock = socket.create_connection((host, port), timeout=probe_timeout)
            sock.close()
        except socket.gaierror:
            raise DbError(
                f"SQL Server 连接失败（{time.time() - t0:.1f}s）"
                f"（主机名无法解析，请检查服务器地址拼写或 DNS 设置）：{host}")
        except OSError as e:
            raise DbError(
                f"SQL Server 连接失败（{time.time() - t0:.1f}s）"
                f"（网络不通或主机端口不可达，请检查 IP、端口与防火墙：{host}:{port}，"
                f"{type(e).__name__}）：{e}")

        errs = []
        last_msg = ""
        login_msg = ""
        login_tds = ""
        for idx, tds in enumerate(ladder):
            left = budget - (time.time() - t0)
            if idx and left <= 1:
                errs.append(f"TDS {tds}: 跳过（建连已用 {time.time() - t0:.1f}s，达上限 {budget:.0f}s）")
                continue
            login_timeout = int(max(2, min(float(p.get("login_timeout") or 6),
                                          left if left > 0 else 2)))
            try:
                self.conn = pymssql.connect(
                    server=host, port=port, user=user, password=pwd, database=dbname,
                    charset=charset, tds_version=tds,
                    login_timeout=login_timeout,
                    timeout=int(p.get("timeout") or 60),
                    autocommit=False,
                )
                self.tds_version = tds
                self.TDS_CACHE[cache_key] = tds
                self.log(f"SQL Server 连接成功（TDS {tds}，{time.time() - t0:.1f}s）")
                return
            except Exception as e:
                msg = str(e)
                last_msg = msg
                errs.append(f"TDS {tds}: {msg}")
                self.conn = None
                low = msg.lower()
                # 网络层失败再降级 TDS 没有意义。
                if any(k in low for k in ("20009", "refused", "no route", "unreachable",
                                          "10060", "10061", "unable to connect")):
                    break
                # 20018/4060 是服务端已经回包的业务级报错（登录失败、库不存在），
                # 说明这一档握手是成功的。此时结论已确定，必须立即停止降级：
                # 否则缓存命中把 7.0 排在最前时，后面的 7.1/7.2 会用 20017 覆盖真因
                # （V5-01：先连成功、再改错密码，提示退回“协议版本较旧”）。
                if "20018" in msg or "4060" in msg or "cannot open database" in low:
                    login_msg, login_tds = msg, tds
                    break

        joined = "；".join(errs)
        tail_low = (last_msg or "").lower()
        if login_msg:
            # 凭据错误与“库名不存在/无权访问”都会报 18456：不带库名再连一次即可区分。
            hint = self._auth_or_db_hint(pymssql, host, port, user, pwd, dbname,
                                         charset, login_tds)
            detail = self._tidy(login_msg)
        elif "20017" in tail_low or "unexpected eof" in tail_low:
            hint = "（服务器协议版本较旧或握手被中断，建议手动指定 TDS 7.0）"
            detail = self._tidy(last_msg)
        else:
            hint = "（请检查主机、端口、库名、账号与网络连通性）"
            detail = self._tidy(last_msg or joined)
        raise DbError(f"SQL Server 连接失败（{time.time() - t0:.1f}s）{hint}：{detail}")

    @staticmethod
    def _decode_dblib(msg):
        """pymssql 的报错里带 b'...' 字节串（GBK 中文），转成可读文本。"""
        if not msg:
            return ""
        m = re.search(r"""b(['"])(.*?)\1""", msg, re.S)
        if not m:
            return msg
        try:
            import ast
            raw = ast.literal_eval(m.group(0))
        except Exception:
            return msg
        for enc in ("utf-8", "gbk"):
            try:
                return raw.decode(enc)
            except Exception:
                continue
        return raw.decode("utf-8", "ignore")

    @classmethod
    def _tidy(cls, msg):
        """去掉 DB-Lib 包装噪音，只留真正原因，避免界面上一屏英文。"""
        text = cls._decode_dblib(msg)
        lines = []
        for ln in text.splitlines():
            s = re.sub(r"DB-Lib error message \d+, severity \d+:", "", ln).strip()
            if not s or s.startswith("General SQL Server error"):
                continue
            if s.startswith("TDS server connection failed"):
                continue
            lines.append(s)
        # 服务端只回了 DB-Lib 包装、没有业务文本时，不要把这堆英文噪音丢给用户
        return "；".join(lines) if lines else "服务端未返回详细原因"

    @staticmethod
    def _auth_or_db_hint(pymssql, host, port, user, pwd, dbname, charset, tds):
        """不带库名重连：能连上说明账号没问题，问题在库名；连不上则是凭据问题。"""
        if not dbname:
            return "（账号或密码不正确）"
        try:
            conn = pymssql.connect(server=host, port=port, user=user, password=pwd,
                                   charset=charset, tds_version=tds,
                                   login_timeout=4, autocommit=True)
            try:
                conn.close()
            except Exception:
                pass
            return f"（目标数据库不存在或当前账号无权访问，请检查库名：{dbname}）"
        except Exception:
            return "（账号或密码不正确）"

    def _ping(self):
        cur = self.conn.cursor()
        cur.execute("SELECT 1")
        cur.fetchone()
        cur.close()

    def server_version(self):
        rows = self.execute("SELECT @@VERSION", fetch=True)
        return (rows[0][0] or "").split("\n")[0] if rows else ""

    def list_tables(self):
        sql = ("SELECT s.name + '.' + t.name FROM sys.tables t "
               "JOIN sys.schemas s ON s.schema_id = t.schema_id ORDER BY 1")
        return [r[0] for r in self.execute(sql, fetch=True)]

    def list_columns(self, table):
        parts = split_ident(table)
        schema = parts[0] if len(parts) == 2 else "dbo"
        name = parts[-1]
        sql = ("SELECT c.name, ty.name, c.max_length, c.is_nullable, c.precision, c.scale "
               "FROM sys.columns c JOIN sys.types ty ON ty.user_type_id = c.user_type_id "
               "WHERE c.object_id = OBJECT_ID(%s) ORDER BY c.column_id")
        rows = self.execute(sql, [f"{schema}.{name}"], fetch=True)
        cols = []
        for r in rows:
            tname = (r[1] or "").lower()
            length = None
            if tname in ("varchar", "nvarchar", "char", "nchar", "varbinary", "binary") and r[2]:
                length = int(r[2])
                if tname.startswith("n") and length > 0:
                    # sys.columns.max_length 对 nchar/nvarchar 是字节数，字符上限要除以 2
                    length = length // 2
                if length <= 0 or length > 4000:
                    length = None
            if tname in ("decimal", "numeric") and r[4]:
                tname = f"decimal({r[4]},{r[5]})"
            cols.append({"name": r[0], "type": tname, "length": length, "nullable": bool(r[3])})
        return cols

    def quote(self, ident):
        return f"[{ident}]"

    def placeholder(self, seq):
        return "%s"

    def insert_row(self, table: str, cols, vals):
        """pymssql 会把 bytes 当 varchar 发送，二进制列需显式 CONVERT 成 VARBINARY。"""
        parts = []
        for v in vals:
            if isinstance(v, (bytes, bytearray, memoryview)):
                parts.append("CONVERT(VARBINARY(MAX), %s)")
            else:
                parts.append("%s")
        sql = (f"INSERT INTO {self.quote_table(table)} "
               f"({', '.join(self.quote(c) for c in cols)}) VALUES ({', '.join(parts)})")
        self._execute_write(sql, list(vals))

    def insert_many(self, table: str, cols, rows, chunk: int = 0):
        """单条语句多行插入，减少网络往返；含二进制列时自动包 CONVERT(VARBINARY(MAX), %s)。"""
        if not rows:
            return 0
        if not chunk:
            chunk = max(1, min(len(rows), 1000, 2000 // max(1, len(cols))))
        qt = self.quote_table(table)
        qcols = ", ".join(self.quote(c) for c in cols)
        one = "(" + ", ".join("%s" for _ in cols) + ")"
        done = 0
        for i in range(0, len(rows), chunk):
            part = rows[i:i + chunk]
            has_bin = any(isinstance(v, (bytes, bytearray, memoryview)) for r in part for v in r)
            if has_bin:
                row_tpls = [
                    "(" + ", ".join("CONVERT(VARBINARY(MAX), %s)" if isinstance(v, (bytes, bytearray, memoryview)) else "%s" for v in r) + ")"
                    for r in part
                ]
                sql = f"INSERT INTO {qt} ({qcols}) VALUES " + ", ".join(row_tpls)
            else:
                sql = f"INSERT INTO {qt} ({qcols}) VALUES " + ", ".join(one for _ in part)
            flat = [v for row in part for v in row]
            rc = self.execute(sql, flat)
            done += rc if isinstance(rc, int) and rc >= 0 else len(part)
        return done

    def map_type(self, kind, length=0):
        if kind == "str":
            n = int(length or 0) or 400
            return "NVARCHAR(MAX)" if n > 4000 else f"NVARCHAR({n})"
        return {"text": "NVARCHAR(MAX)", "blob": "VARBINARY(MAX)",
                "int": "BIGINT", "float": "FLOAT", "date": "DATE",
                "datetime": "DATETIME"}.get(kind, "NVARCHAR(400)")

    def update_many(self, table: str, set_cols, where_col, rows, chunk: int = 0,
                    where_col2: str = None, null2: bool = False, null_extra: str = None):
        """UPDATE ... FROM (VALUES ...)：一条语句更新多行，可带第二匹配条件。"""
        if not rows or not set_cols:
            return 0
        nparam = len(set_cols) + (1 if (where_col2 and not null2) else 0)
        nparam += 1  # 主匹配键
        if not chunk:
            chunk = max(1, min(len(rows), 1900 // max(1, nparam)))
        qt = self.quote_table(table)
        names = (["k"] + (["t"] if (where_col2 and not null2) else [])
                 + [f"v{i + 1}" for i in range(len(set_cols))])
        assign = ", ".join(f"t.{self.quote(c)} = s.v{i + 1}" for i, c in enumerate(set_cols))
        key_expr = (f"CONVERT({self._nv([r[len(set_cols)] for r in rows])}, "
                    f"t.{self.quote(where_col)})")
        t_expr = (self._nv([r[len(set_cols) + 1] for r in rows if len(r) > len(set_cols) + 1])
                  if where_col2 and not null2 else "")

        def _ph(v):
            # 与 insert_row 保持一致：GBK 字节按 VARBINARY 传入再隐式转 varchar，
            # 否则 VALUES 里会被推成别的类型，更新时把中文折成 '?'（实测 XYDM 被改坏）。
            if isinstance(v, (bytes, bytearray, memoryview)):
                return "CONVERT(VARBINARY(MAX), %s)"
            return "%s"

        def _row_expr(r):
            vals = [r[len(set_cols)]]
            if where_col2 and not null2:
                vals.append(r[len(set_cols) + 1])
            vals.extend(r[:len(set_cols)])
            return "(" + ", ".join(_ph(v) for v in vals) + ")"

        done = 0
        for i in range(0, len(rows), chunk):
            part = rows[i:i + chunk]
            sql = (f"UPDATE t SET {assign} FROM {qt} AS t, (VALUES "
                   + ", ".join(_row_expr(r) for r in part)
                   + f") AS s({', '.join(names)}) "
                   f"WHERE {key_expr} = s.k")
            if where_col2:
                if null2:
                    sql += f" AND t.{self.quote(where_col2)} IS NULL"
                else:
                    sql += f" AND CONVERT({t_expr}, t.{self.quote(where_col2)}) = s.t"
            if null_extra:
                sql += f" AND t.{self.quote(null_extra)} IS NULL"
            flat = []
            for r in part:
                flat.append(r[len(set_cols)])          # 主键值
                if where_col2 and not null2:
                    flat.append(r[len(set_cols) + 1])
                flat.extend(r[:len(set_cols)])
            rc = self.execute(sql, flat)
            done += rc if isinstance(rc, int) and rc >= 0 else len(part)
        return done

    def select_keys(self, table: str, cols, key_values):
        """按 NVARCHAR 转换比较，兼容 GBK 存储的非 Unicode 列；按 500 个值分块执行避免超限。"""
        sel = ", ".join(f"CONVERT(NVARCHAR(MAX), {self.quote(c)})" for c in cols)
        qt = self.quote_table(table)
        out = []
        for col, vals in key_values.items():
            vals = [v for v in dict.fromkeys(vals) if v not in (None, "")]
            for i in range(0, len(vals), 500):
                chunk = vals[i:i + 500]
                sql = (f"SELECT {sel} FROM {qt} "
                       f"WHERE CONVERT({self._nv(chunk)}, {self.quote(col)}) "
                       f"IN ({self.build_values(len(chunk))})")
                out.extend(self.execute(sql, list(chunk), fetch=True) or [])
        return out

    def coerce(self, value, colmeta):
        # 非 Unicode 列不再自己转 GBK 字节：pymssql 在大批量 VALUES 里绑定 bytes 时
        # 会把中文折成 '?'（实测 鄂AA0270045 -> ??日??5，多轮之间内容漂移）。
        # 直接交 Unicode，由服务端按列排序规则(Chinese_PRC_CI_AS)转成 GBK 存储，
        # 与手工执行 SQL 的结果一致。
        return super().coerce(value, colmeta)

    def select_in(self, table: str, select_cols, where_col: str, values):
        """按 NVARCHAR 转换比较，兼容 GBK 存储的非 Unicode 列；分块避开 2100 参数上限。"""
        if not values:
            return []
        cols = ", ".join(f"CONVERT(NVARCHAR(MAX), {self.quote(c)})" for c in select_cols)
        vals = list(dict.fromkeys(values))
        out = []
        for i in range(0, len(vals), 500):
            chunk = vals[i:i + 500]
            sql = (f"SELECT {cols} FROM {self.quote_table(table)} "
                   f"WHERE CONVERT({self._nv(chunk)}, {self.quote(where_col)}) "
                   f"IN ({self.build_values(len(chunk))})")
            out.extend(self.execute(sql, list(chunk), fetch=True) or [])
        return out

    def delete_pair(self, table: str, col1: str, val1, col2: str, val2):
        sql = (f"DELETE FROM {self.quote_table(table)} "
               f"WHERE CONVERT({self._nv([val1])}, {self.quote(col1)}) = {self.placeholder(1)} "
               f"AND CONVERT({self._nv([val2])}, {self.quote(col2)}) = {self.placeholder(2)}")
        self.execute(sql, [val1, val2])

    @staticmethod
    def _nv(vals):
        """键值都 <=400 字符时用 NVARCHAR(400) 比较（快 10 倍），超长才用 MAX 防截断。"""
        longest = 0
        for v in vals:
            if isinstance(v, str) and len(v) > longest:
                longest = len(v)
        return "NVARCHAR(MAX)" if longest > 400 else "NVARCHAR(400)"


# ------------------------------------------------------------------ MySQL
class MysqlAdapter(BaseAdapter):
    dialect = "mysql"
    display = "MySQL"

    def connect(self):
        try:
            import pymysql
        except ImportError as e:
            raise DbError("缺少 pymysql 驱动") from e
        p = self.profile
        try:
            port = int(p.get("port") or 3306)
        except (TypeError, ValueError):
            raise DbError(f"MySQL 端口不合法：{p.get('port')}")
        kwargs = dict(host=p.get("host", ""), port=port,
                      user=p.get("user", ""), password=p.get("password", ""),
                      database=p.get("database") or None,
                      connect_timeout=int(p.get("login_timeout") or 10),
                      read_timeout=int(p.get("timeout") or 60),
                      write_timeout=int(p.get("timeout") or 60),
                      autocommit=False, cursorclass=pymysql.cursors.Cursor,
                      client_flag=pymysql.constants.CLIENT.FOUND_ROWS)
        errs = []
        # 只有“字符集不被服务端支持/无法初始化”才值得降级重试 utf8/latin1；
        # 密码错误、库名错误、端口不可达等换字符集也没用，立即报错避免白等三倍超时。
        charset_retry_codes = (1115, 1273, 2019)
        for charset in (p.get("charset") or "utf8mb4", "utf8", "latin1"):
            try:
                self.conn = pymysql.connect(charset=charset, **kwargs)
                self.log(f"MySQL 连接成功（字符集 {charset}）")
                return
            except Exception as e:
                errs.append(f"{charset}: {e}")
                self.conn = None
                code = e.args[0] if e.args and isinstance(e.args[0], int) else None
                if code not in charset_retry_codes:
                    break
        raise DbError("MySQL 连接失败：" + "；".join(errs[-2:]))

    def _ping(self):
        self.conn.ping(reconnect=True)

    def server_version(self):
        rows = self.execute("SELECT VERSION()", fetch=True)
        return rows[0][0] if rows else ""

    def list_tables(self):
        rows = self.execute("SHOW FULL TABLES WHERE Table_type='BASE TABLE'", fetch=True)
        return [r[0] for r in rows]

    def list_columns(self, table):
        parts = split_ident(table)
        name = parts[-1]
        if len(parts) == 2:
            sql = ("SELECT COLUMN_NAME, DATA_TYPE, CHARACTER_MAXIMUM_LENGTH, IS_NULLABLE "
                   "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = %s "
                   "AND TABLE_NAME = %s ORDER BY ORDINAL_POSITION")
            rows = self.execute(sql, [parts[0], name], fetch=True)
        else:
            sql = ("SELECT COLUMN_NAME, DATA_TYPE, CHARACTER_MAXIMUM_LENGTH, IS_NULLABLE "
                   "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
                   "AND TABLE_NAME = %s ORDER BY ORDINAL_POSITION")
            rows = self.execute(sql, [name], fetch=True)
        return [{"name": r[0], "type": (r[1] or "").lower(),
                 "length": int(r[2]) if r[2] not in (None, "") else None,
                 "nullable": str(r[3]).upper() == "YES"} for r in rows]

    def quote(self, ident):
        return f"`{ident}`"

    def placeholder(self, seq):
        return "%s"

    def insert_many(self, table: str, cols, rows, chunk: int = 0):
        """单条语句多行插入，减少网络往返；含二进制列时自动包 CONVERT(VARBINARY(MAX), %s)。"""
        if not rows:
            return 0
        if not chunk:
            chunk = max(1, min(len(rows), 1000, 2000 // max(1, len(cols))))
        qt = self.quote_table(table)
        qcols = ", ".join(self.quote(c) for c in cols)
        one = "(" + ", ".join("%s" for _ in cols) + ")"
        done = 0
        for i in range(0, len(rows), chunk):
            part = rows[i:i + chunk]
            has_bin = any(isinstance(v, (bytes, bytearray, memoryview)) for r in part for v in r)
            if has_bin:
                row_tpls = [
                    "(" + ", ".join("CONVERT(VARBINARY(MAX), %s)" if isinstance(v, (bytes, bytearray, memoryview)) else "%s" for v in r) + ")"
                    for r in part
                ]
                sql = f"INSERT INTO {qt} ({qcols}) VALUES " + ", ".join(row_tpls)
            else:
                sql = f"INSERT INTO {qt} ({qcols}) VALUES " + ", ".join(one for _ in part)
            flat = [v for row in part for v in row]
            rc = self.execute(sql, flat)
            done += rc if isinstance(rc, int) and rc >= 0 else len(part)
        return done

    def map_type(self, kind, length=0):
        if kind == "str":
            n = int(length or 0) or 400
            # 超过 1000 字符用 LONGTEXT：不截断，也避免多列 VARCHAR 撑爆 MySQL 行大小上限
            return "LONGTEXT" if n > 1000 else f"VARCHAR({n})"
        return {"text": "LONGTEXT", "blob": "LONGBLOB",
                "int": "BIGINT", "float": "DOUBLE", "date": "DATE",
                "datetime": "DATETIME"}.get(kind, "VARCHAR(400)")

    def update_many(self, table: str, set_cols, where_col, rows, chunk: int = 0,
                    where_col2: str = None, null2: bool = False, null_extra: str = None):
        """UPDATE ... JOIN (UNION ALL ...)：一条语句更新多行。

        null2=True 时第二匹配列取 IS NULL（第二主键列为空的记录），
        避免只按第一个主键批量覆盖，把同键其它行刷成同一份值。
        """
        if not rows or not set_cols:
            return 0
        if not chunk:
            chunk = max(1, min(len(rows), 200))
        qt = self.quote_table(table)
        has2 = bool(where_col2) and not null2
        nparam = len(set_cols) + (2 if has2 else 1)
        offset = 3 if has2 else 2
        first = ("SELECT " + ", ".join(
            [self.placeholder(1) + " AS k"]
            + ([self.placeholder(2) + " AS t"] if has2 else [])
            + [self.placeholder(i + offset) + f" AS v{i + 1}"
               for i in range(len(set_cols))]))
        rest = "SELECT " + ", ".join(self.placeholder(i + 1) for i in range(nparam))
        assign = ", ".join(f"t.{self.quote(c)} = s.v{i + 1}" for i, c in enumerate(set_cols))
        if has2:
            join2 = f"AND t.{self.quote(where_col2)} = s.t "
        elif where_col2:
            join2 = f"AND t.{self.quote(where_col2)} IS NULL "
        else:
            join2 = ""
        if null_extra:
            join2 += f"AND t.{self.quote(null_extra)} IS NULL "
        done = 0
        for i in range(0, len(rows), chunk):
            part = rows[i:i + chunk]
            sql = (f"UPDATE {qt} AS t JOIN ("
                   + " UNION ALL ".join([first] + [rest for _ in range(len(part) - 1)])
                   + f") AS s ON t.{self.quote(where_col)} = s.k " + join2
                   + f"SET {assign}")
            flat = []
            for r in part:
                flat.append(r[len(set_cols)])
                if has2:
                    flat.append(r[len(set_cols) + 1])
                flat.extend(r[:len(set_cols)])
            rc = self.execute(sql, flat)
            done += rc if isinstance(rc, int) and rc >= 0 else len(part)
        return done


# ------------------------------------------------------------------ Oracle
class OracleAdapter(BaseAdapter):
    dialect = "oracle"
    display = "Oracle"
    _thick_loaded = False

    def __init__(self, profile, logger=None):
        super().__init__(profile, logger)

    def connect(self):
        try:
            import oracledb
        except ImportError as e:
            raise DbError("缺少 oracledb 驱动（pip install oracledb）") from e
        p = self.profile
        lib_dir = (p.get("oracle_client") or "").strip()
        is_thin = getattr(oracledb, "is_thin_mode", lambda: not OracleAdapter._thick_loaded)
        if lib_dir and not OracleAdapter._thick_loaded and is_thin():
            try:
                oracledb.init_oracle_client(lib_dir=lib_dir)
                OracleAdapter._thick_loaded = True
                self.log("Oracle 客户端(Thick 模式)已加载")
            except Exception as e:
                self.log(f"Thick 模式加载失败，改用 Thin：{e}")
        dsn = (p.get("dsn") or "").strip()
        if not dsn:
            host = p.get("host", "")
            try:
                port = int(p.get("port") or 1521)
            except (TypeError, ValueError):
                raise DbError(f"Oracle 端口不合法：{p.get('port')}")
            svc = (p.get("service") or p.get("database") or "").strip()
            dsn = f"{host}:{port}/{svc}" if svc else f"{host}:{port}"
        kw = {"user": p.get("user", ""), "password": p.get("password", ""), "dsn": dsn}
        tcp_to = float(p.get("login_timeout") or 10)
        try:
            self.conn = oracledb.connect(tcp_connect_timeout=tcp_to, **kw)
            self.log(f"Oracle 连接成功（DSN={dsn}）")
        except TypeError:
            try:
                self.conn = oracledb.connect(**kw)
                self.log(f"Oracle 连接成功（DSN={dsn}）")
            except Exception as e:
                msg = str(e)
                hint = "（目标库版本过旧，Thin 模式不支持，请在“Oracle 客户端库目录”指定 Instant Client 路径）" if "DPY-3010" in msg else ""
                raise DbError(f"Oracle 连接失败{hint}：{msg}")
        except Exception as e:
            msg = str(e)
            hint = ""
            if "DPY-3010" in msg:
                hint = "（目标库版本过旧，Thin 模式不支持，请在“Oracle 客户端库目录”指定 Instant Client 路径）"
            raise DbError(f"Oracle 连接失败{hint}：{msg}")

    def _ping(self):
        self.execute("SELECT 1 FROM DUAL", fetch=True)

    def server_version(self):
        ver = getattr(self.conn, "version", "") if self.conn else ""
        if ver:
            return f"Oracle {ver}"
        for sql in ("SELECT banner FROM v$version WHERE ROWNUM = 1",
                    "SELECT version FROM v$instance"):
            try:
                rows = self.execute(sql, fetch=True)
                if rows and rows[0][0]:
                    return str(rows[0][0])
            except Exception:
                continue
        return "Oracle"

    def list_tables(self):
        rows = self.execute("SELECT table_name FROM user_tables ORDER BY 1", fetch=True)
        return [r[0] for r in rows]

    def execute(self, sql, params=None, fetch=False):
        """查询时把 CLOB/BLOB 定位器读成实际的 str/bytes，避免上层拿到 LOB 对象。"""
        if self.conn is None:
            self.connect()
        cur = self.conn.cursor()
        try:
            cur.execute(sql, params if params else None)
            if fetch:
                rows = cur.fetchall()
                out = []
                for row in rows:
                    vals = []
                    for v in row:
                        if (not isinstance(v, (str, bytes, bytearray))
                                and hasattr(v, "read")):
                            try:
                                v = v.read()
                            except Exception:
                                pass
                        vals.append(v)
                    out.append(tuple(vals))
                return out
            try:
                return cur.rowcount
            except Exception:
                return None
        except Exception as e:
            raise DbError(f"{self.display} 执行失败：{e}\nSQL: {sql[:300]}") from e
        finally:
            try:
                cur.close()
            except Exception:
                pass

    def list_columns(self, table):
        parts = split_ident(table)
        name = parts[-1]
        if len(parts) == 2:
            sql = ("SELECT column_name, data_type, data_length, char_length, nullable "
                   "FROM all_tab_columns WHERE owner = :1 AND table_name = :2 ORDER BY column_id")
            rows = self.execute(sql, [parts[0].upper(), name.upper()], fetch=True)
        else:
            sql = ("SELECT column_name, data_type, data_length, char_length, nullable "
                   "FROM user_tab_columns WHERE table_name = :1 ORDER BY column_id")
            rows = self.execute(sql, [name.upper()], fetch=True)
        out = []
        for r in rows:
            typ = (r[1] or "").lower()
            # VARCHAR2(n CHAR) 的 data_length 是字节数（UTF-8 下可能是字符数的 3~4 倍），
            # 字符类型优先用 char_length，保持与其它库“长度=字符数”的口径一致。
            if typ in ("varchar2", "nvarchar2", "char", "nchar") and r[3] is not None:
                length = int(r[3])
            elif typ in ("raw", "varchar", "nvarchar") and r[2] is not None:
                length = int(r[2])
            else:
                length = None
            out.append({"name": r[0], "type": typ, "length": length,
                        "nullable": str(r[4]).upper() == "Y"})
        return out

    def _execute_write(self, sql, params):
        """长文本按 CLOB 绑定，避免 ORA-01461。"""
        import oracledb
        self.ensure()
        cur = self.conn.cursor()
        try:
            sizes = []
            for v in params:
                if isinstance(v, str) and len(v) > 2000:
                    sizes.append(oracledb.DB_TYPE_CLOB)
                else:
                    sizes.append(None)
            if any(s is not None for s in sizes):
                try:
                    cur.setinputsizes(*sizes)
                except Exception:
                    pass
            cur.execute(sql, params)
            try:
                return cur.rowcount
            except Exception:
                return None
        except Exception as e:
            raise DbError(f"{self.display} 执行失败：{e}\nSQL: {sql[:300]}") from e
        finally:
            try:
                cur.close()
            except Exception:
                pass

    def quote(self, ident):
        return f'"{ident.upper()}"'

    def _execute_many(self, sql, rows):
        """Oracle 逐行写入以便按列设置 CLOB 绑定。"""
        for r in rows:
            self._execute_write(sql, r)

    def placeholder(self, seq):
        return f":{seq}"

    def insert_many(self, table: str, cols, rows, chunk: int = 0):
        """单条语句多行插入，减少网络往返；含二进制列时自动包 CONVERT(VARBINARY(MAX), %s)。"""
        if not rows:
            return 0
        if not chunk:
            chunk = max(1, min(len(rows), 1000, 2000 // max(1, len(cols))))
        qt = self.quote_table(table)
        qcols = ", ".join(self.quote(c) for c in cols)
        one = "(" + ", ".join("%s" for _ in cols) + ")"
        done = 0
        for i in range(0, len(rows), chunk):
            part = rows[i:i + chunk]
            has_bin = any(isinstance(v, (bytes, bytearray, memoryview)) for r in part for v in r)
            if has_bin:
                row_tpls = [
                    "(" + ", ".join("CONVERT(VARBINARY(MAX), %s)" if isinstance(v, (bytes, bytearray, memoryview)) else "%s" for v in r) + ")"
                    for r in part
                ]
                sql = f"INSERT INTO {qt} ({qcols}) VALUES " + ", ".join(row_tpls)
            else:
                sql = f"INSERT INTO {qt} ({qcols}) VALUES " + ", ".join(one for _ in part)
            flat = [v for row in part for v in row]
            rc = self.execute(sql, flat)
            done += rc if isinstance(rc, int) and rc >= 0 else len(part)
        return done

    def map_type(self, kind, length=0):
        if kind == "str":
            n = int(length or 0) or 400
            # Oracle VARCHAR2 上限 4000 字节，中文按 CHAR 声明最多 4000 字符也易超字节；
            # 超过 1000 字符改用 CLOB，避免 ORA-12899 或截断
            return "CLOB" if n > 1000 else f"VARCHAR2({n} CHAR)"
        return {"text": "CLOB", "blob": "BLOB",
                "int": "NUMBER(19)", "float": "BINARY_DOUBLE", "date": "DATE",
                "datetime": "DATE"}.get(kind, "VARCHAR2(400 CHAR)")

    def add_column_sql(self, table, name, kind, length=0):
        # Oracle 追加多列必须带括号，单列也统一用括号形式
        return (f"ALTER TABLE {self.quote_table(table)} "
                f"ADD ({self.quote(name)} {self.map_type(kind, length)})")

    def insert_many(self, table: str, cols, rows, chunk: int = 0):
        """Oracle 批量插入（不含超长 CLOB/二进制时走 executemany 提速，否则逐行设输入类型）。"""
        if not rows:
            return 0
        sql = (f"INSERT INTO {self.quote_table(table)} "
               f"({', '.join(self.quote(c) for c in cols)}) VALUES ({self.build_values(len(cols))})")
        step = chunk or 500
        done = 0
        for i in range(0, len(rows), step):
            part = rows[i:i + step]
            has_lob = any(
                isinstance(v, (bytes, bytearray, memoryview)) or (isinstance(v, str) and len(v) > 2000)
                for r in part for v in r
            )
            if not has_lob and len(part) > 1:
                try:
                    self._execute_many_batch(sql, part)
                    done += len(part)
                    continue
                except DbError:
                    pass
            for r in part:
                self._execute_write(sql, r)
                done += 1
        return done

    def _execute_many_batch(self, sql, rows):
        self.ensure()
        cur = self.conn.cursor()
        try:
            cur.executemany(sql, [list(r) for r in rows])
        except Exception as e:
            raise DbError(f"{self.display} 批量执行失败：{e}\nSQL: {sql[:300]}") from e
        finally:
            try:
                cur.close()
            except Exception:
                pass


# ------------------------------------------------------------------ PostgreSQL
class PostgresAdapter(BaseAdapter):
    dialect = "postgres"
    display = "PostgreSQL"

    def connect(self):
        mod = None
        try:
            import psycopg2 as mod          # 优先 psycopg2
        except ImportError:
            try:
                import psycopg as mod       # 退回 psycopg3
            except ImportError as e:
                raise DbError("缺少 PostgreSQL 驱动（pip install psycopg2-binary）") from e
        p = self.profile
        try:
            port = int(p.get("port") or 5432)
        except (TypeError, ValueError):
            raise DbError(f"PostgreSQL 端口不合法：{p.get('port')}")
        kwargs = dict(host=p.get("host", ""), port=port,
                      user=p.get("user", ""), password=p.get("password", ""),
                      dbname=p.get("database") or None,
                      connect_timeout=int(p.get("login_timeout") or 10))
        if p.get("charset"):
            kwargs["client_encoding"] = p.get("charset")
        scheme = (p.get("schema") or "").strip()
        try:
            self.conn = mod.connect(**kwargs)
            self.conn.autocommit = False
            if scheme:
                cur = self.conn.cursor()
                cur.execute(f'SET search_path TO "{scheme}"')
                cur.close()
                self.conn.commit()
            self.log(f"PostgreSQL 连接成功（{p.get('host')}:{kwargs['port']}/{kwargs['dbname']}）")
        except Exception as e:
            raise DbError(f"PostgreSQL 连接失败：{e}")

    def _ping(self):
        cur = self.conn.cursor()
        cur.execute("SELECT 1")
        cur.fetchone()
        cur.close()

    def server_version(self):
        rows = self.execute("SELECT version()", fetch=True)
        return (rows[0][0] or "").split(",")[0] if rows else ""

    def list_tables(self):
        rows = self.execute(
            "SELECT table_schema || '.' || table_name FROM information_schema.tables "
            "WHERE table_schema NOT IN ('pg_catalog','information_schema') "
            "ORDER BY 1", fetch=True)
        return [r[0] for r in rows]

    def list_columns(self, table):
        parts = split_ident(table)
        schema = parts[0] if len(parts) == 2 else (self.profile.get("schema") or "public")
        name = parts[-1]
        sql = ("SELECT column_name, data_type, character_maximum_length, is_nullable "
               "FROM information_schema.columns WHERE table_schema = %s AND table_name = %s "
               "ORDER BY ordinal_position")
        rows = self.execute(sql, [schema, name], fetch=True)
        return [{"name": r[0], "type": (r[1] or "").lower(),
                 "length": int(r[2]) if r[2] not in (None, "") else None,
                 "nullable": str(r[3]).upper() == "YES"} for r in rows]

    def quote(self, ident):
        return f'"{ident}"'

    def placeholder(self, seq):
        return "%s"

    def insert_many(self, table: str, cols, rows, chunk: int = 0):
        """单条语句多行插入，减少网络往返；含二进制列时自动包 CONVERT(VARBINARY(MAX), %s)。"""
        if not rows:
            return 0
        if not chunk:
            chunk = max(1, min(len(rows), 1000, 2000 // max(1, len(cols))))
        qt = self.quote_table(table)
        qcols = ", ".join(self.quote(c) for c in cols)
        one = "(" + ", ".join("%s" for _ in cols) + ")"
        done = 0
        for i in range(0, len(rows), chunk):
            part = rows[i:i + chunk]
            has_bin = any(isinstance(v, (bytes, bytearray, memoryview)) for r in part for v in r)
            if has_bin:
                row_tpls = [
                    "(" + ", ".join("CONVERT(VARBINARY(MAX), %s)" if isinstance(v, (bytes, bytearray, memoryview)) else "%s" for v in r) + ")"
                    for r in part
                ]
                sql = f"INSERT INTO {qt} ({qcols}) VALUES " + ", ".join(row_tpls)
            else:
                sql = f"INSERT INTO {qt} ({qcols}) VALUES " + ", ".join(one for _ in part)
            flat = [v for row in part for v in row]
            rc = self.execute(sql, flat)
            done += rc if isinstance(rc, int) and rc >= 0 else len(part)
        return done

    def map_type(self, kind, length=0):
        if kind == "str":
            n = int(length or 0) or 400
            return "TEXT" if n > 4000 else f"VARCHAR({n})"
        return {"text": "TEXT", "blob": "BYTEA",
                "int": "BIGINT", "float": "DOUBLE PRECISION", "date": "DATE",
                "datetime": "TIMESTAMP"}.get(kind, "VARCHAR(400)")

    def add_column_sql(self, table, name, kind, length=0):
        return f"ALTER TABLE {self.quote_table(table)} ADD COLUMN {self.quote(name)} {self.map_type(kind, length)}"

    def create_unique_index(self, table, column, index_name):
        """PostgreSQL 的索引名是库级唯一的，重名先删再接，避免影响其它表。"""
        try:
            self.execute(f"DROP INDEX IF EXISTS {self.quote(index_name)}")
            self.execute(f"CREATE UNIQUE INDEX {self.quote(index_name)} ON "
                         f"{self.quote_table(table)} ({self.quote(column)})")
            self.commit()
        except DbError as e:
            self.log(f"唯一索引创建失败（可忽略）：{e}")

    def insert_many(self, table: str, cols, rows, chunk: int = 0):
        """psycopg 的 executemany 走 cursor，用 VALUES 多行更快。"""
        if not rows:
            return 0
        if not chunk:
            chunk = max(1, min(len(rows), 2000 // max(1, len(cols))))
        one = "(" + ", ".join(self.placeholder(i + 1) for i in range(len(cols))) + ")"
        done = 0
        for i in range(0, len(rows), chunk):
            part = rows[i:i + chunk]
            sql = (f"INSERT INTO {self.quote_table(table)} "
                   f"({', '.join(self.quote(c) for c in cols)}) VALUES "
                   + ", ".join(one for _ in part))
            rc = self.execute(sql, [v for row in part for v in row])
            done += rc if isinstance(rc, int) and rc >= 0 else len(part)
        return done


# ------------------------------------------------------------------ SQLite
class SqliteAdapter(BaseAdapter):
    """本地库/试跑用；也方便在没有数据库的环境里验证映射是否正确。"""
    dialect = "sqlite"
    display = "SQLite"

    def connect(self):
        import os
        import sqlite3
        from .config import base_dir

        p = self.profile
        path = (p.get("sqlite_path") or p.get("database") or "").strip()
        if not path:
            raise DbError("SQLite 需要填写数据库文件路径")
        if path != ":memory:" and not path.startswith("file:"):
            if not os.path.isabs(path):
                path = os.path.join(base_dir(), path)
            parent = os.path.dirname(os.path.abspath(path))
            if parent:
                os.makedirs(parent, exist_ok=True)
        try:
            self.conn = sqlite3.connect(path, timeout=30.0)
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.log(f"SQLite 连接成功（{path}）")
        except Exception as e:
            raise DbError(f"SQLite 打开失败：{e}")

    def execute(self, sql, params=None, fetch=False):
        """sqlite3 不接受 params=None，这里统一给空序列。"""
        if self.conn is None:
            self.connect()
        cur = self.conn.cursor()
        try:
            cur.execute(sql, tuple(params) if params else ())
            if fetch:
                return cur.fetchall()
            try:
                return cur.rowcount
            except Exception:
                return None
        except Exception as e:
            raise DbError(f"{self.display} 执行失败：{e}\nSQL: {sql[:300]}") from e
        finally:
            try:
                cur.close()
            except Exception:
                pass

    def _ping(self):
        cur = self.conn.cursor()
        cur.execute("SELECT 1")
        cur.fetchone()
        cur.close()

    def server_version(self):
        rows = self.execute("SELECT sqlite_version()", fetch=True)
        return f"SQLite {rows[0][0]}" if rows else "SQLite"

    def list_tables(self):
        rows = self.execute("SELECT name FROM sqlite_master WHERE type='table' "
                            "AND name NOT LIKE 'sqlite_%' ORDER BY name", fetch=True)
        return [r[0] for r in rows]

    def list_columns(self, table):
        name = split_ident(table)[-1]
        rows = self.execute(f'PRAGMA table_info("{name}")', fetch=True)
        out = []
        for r in rows:
            out.append({"name": r[1], "type": (r[2] or "text").lower(),
                        "length": None, "nullable": not bool(r[3])})
        return out

    def quote(self, ident):
        return f'"{ident}"'

    def placeholder(self, seq):
        return "?"

    def map_type(self, kind, length=0):
        # SQLite 动态类型，TEXT 不限制长度
        return {"str": "TEXT", "text": "TEXT", "blob": "BLOB", "int": "INTEGER",
                "float": "REAL", "date": "TEXT", "datetime": "TEXT"}.get(kind, "TEXT")

    def coerce(self, value, colmeta):
        """SQLite 是弱类型，日期统一存成文本，便于直接看。"""
        v = super().coerce(value, colmeta)
        if isinstance(v, (datetime.datetime, datetime.date)):
            return v.strftime("%Y-%m-%d %H:%M:%S") if isinstance(v, datetime.datetime) \
                else v.strftime("%Y-%m-%d")
        return v


def make_adapter(db_type: str, profile: dict, logger=None) -> BaseAdapter:
    """按规范化名称精确匹配数据库类型。

    不能用子串判断："mysql" 里也含有 "sql"，会被误判成 SQL Server。
    """
    t = (db_type or "").strip().lower().replace("_", " ").replace("-", " ")
    t = " ".join(t.split())
    exact = {
        "sql server": MssqlAdapter, "sqlserver": MssqlAdapter, "mssql": MssqlAdapter,
        "microsoft sql server": MssqlAdapter, "sqlsrv": MssqlAdapter,
        "mysql": MysqlAdapter, "mariadb": MysqlAdapter, "my sql": MysqlAdapter,
        "oracle": OracleAdapter, "oracle11g": OracleAdapter, "oracle12c": OracleAdapter,
        "oracledb": OracleAdapter,
        "postgresql": PostgresAdapter, "postgres": PostgresAdapter, "pgsql": PostgresAdapter,
        "pg": PostgresAdapter,
        "sqlite": SqliteAdapter, "sqlite3": SqliteAdapter,
    }
    cls = exact.get(t)
    if cls is None:
        if t.startswith("mysql") or t.startswith("maria"):
            cls = MysqlAdapter
        elif t.startswith("oracle"):
            cls = OracleAdapter
        elif t.startswith("postgre") or t.startswith("pgsql"):
            cls = PostgresAdapter
        elif t.startswith("sqlite"):
            cls = SqliteAdapter
        elif t.startswith("sql server") or t.startswith("mssql") or t.startswith("sqlserver"):
            cls = MssqlAdapter
    if cls is None:
        raise DbError(f"不支持的数据库类型：{db_type}")
    return cls(profile, logger)
