# -*- coding: utf-8 -*-
"""通用同步引擎：取数 → 映射 → 写库。

写入模式：
    append   仅追加
    upsert   按主键：查到就更新，查不到就新增（默认）
    refresh  先清空目标表再写；中途停止/失败会回滚，原数据不动

默认按页流式写入：先攒一小批样本确定列结构，之后逐批写，内存占用与数据量无关。
少数接口需要「先把全部数据取回来再确定列」（target.buffer_all = true）时才走缓冲模式。
"""
import datetime
import json
import os
import threading
import time
import traceback

from .config import base_dir, validate
from .dbs import DbError, make_adapter
from .jsonx import as_text
from .mapping import Mapper
from .source import AuthError, HttpSource, SourceError


class SyncStopped(Exception):
    pass


def new_stats():
    return {
        "pages": 0, "records": 0, "rows": 0, "inserted": 0, "updated": 0,
        "skipped": 0, "errors": 0, "total": 0, "columns": 0, "elapsed": 0.0,
    }


class SyncEngine:
    def __init__(self, cfg, log=None, on_stats=None, on_state=None):
        self.cfg = cfg or {}
        self._log = log or (lambda m: None)
        self._on_stats = on_stats or (lambda s, phase: None)
        self._on_state = on_state or (lambda s: None)
        self._stop = threading.Event()
        self._pause = threading.Event()
        self.stats = new_stats()
        self.source = None
        self.adapter = None
        self.mapper = None
        self._fh = None
        self._t0 = time.time()
        self._refresh_cleared = False
        self._db_cols = {}
        self._warned_new_cols = set()

    # ------------------------------------------------------------ 控制
    def pause(self):
        self._pause.set()
        self._on_state("paused")

    def resume(self):
        self._pause.clear()
        self._on_state("running")

    def stop(self):
        self._stop.set()
        self._pause.clear()

    @property
    def paused(self):
        return self._pause.is_set()

    def _checkpoint(self):
        while self._pause.is_set() and not self._stop.is_set():
            time.sleep(0.15)
        return not self._stop.is_set()

    def log(self, msg):
        line = f"[{datetime.datetime.now().strftime('%H:%M:%S')}] {msg}"
        self._log(line)
        try:
            if self._fh:
                self._fh.write(line + "\n")
                self._fh.flush()
        except (OSError, ValueError):
            pass

    def _emit(self, phase=""):
        s = dict(self.stats)
        s["elapsed"] = round(time.time() - self._t0, 1)
        self._on_stats(s, phase)

    # ------------------------------------------------------------ 入口
    def run_once(self):
        self.stats = new_stats()
        self._t0 = time.time()
        self._stop.clear()
        self._pause.clear()
        self._refresh_cleared = False
        problems = [m for lv, m in validate(self.cfg) if lv == "error"]
        if problems:
            raise SourceError("配置不完整：" + "；".join(problems))
        for lv, m in validate(self.cfg):
            if lv == "warn":
                self.log(f"提醒：{m}")
        self._open_logfile()
        try:
            self.source = HttpSource(self.cfg.get("source"), self.cfg.get("runtime"), self.log)
            self.mapper = Mapper(self.cfg, self.log)
            db_cfg = self.cfg.get("db") or {}
            self.adapter = make_adapter(db_cfg.get("type"), db_cfg, logger=self.log)
            self.adapter.connect()
            self.log(f"目标库连接成功：{self._db_label()}")
            self._on_state("running")

            target = self.cfg.get("target") or {}
            buffer_all = bool(target.get("buffer_all"))
            if buffer_all:
                self._run_buffered()
            else:
                self._run_stream()

            self.adapter.commit()
            self.log("同步完成：{rows} 行，新增 {inserted}，更新 {updated}，"
                     "跳过 {skipped}，错误 {errors}，用时 {elapsed}s".format(**self.stats))
            self._save_state()
            self._emit("done")
        except SyncStopped:
            if self._refresh_cleared:
                try:
                    self.adapter and self.adapter.rollback()
                except Exception:
                    pass
                self.log("已停止：覆盖写入未完成，已回滚，目标表保持原样")
            else:
                try:
                    self.adapter and self.adapter.commit()
                except Exception:
                    pass
                self.log("已停止：已写入的数据已提交")
            self._emit("stopped")
        except (SourceError, AuthError, DbError) as e:
            self.log(f"同步失败：{e}")
            try:
                self.adapter and self.adapter.rollback()
            except Exception:
                pass
            self._emit("error")
            raise
        except Exception as e:
            self.log(f"同步失败：{type(e).__name__}: {e}")
            self.log(traceback.format_exc(limit=4))
            try:
                self.adapter and self.adapter.rollback()
            except Exception:
                pass
            self._emit("error")
            raise
        finally:
            try:
                self.adapter and self.adapter.close()
            except Exception:
                pass
            try:
                self.source and self.source.close()
            except Exception:
                pass
            self._close_logfile()
            self._on_state("idle")
        self.stats["elapsed"] = round(time.time() - self._t0, 1)
        return self.stats

    def _db_label(self):
        db = self.cfg.get("db") or {}
        if (db.get("type") or "") == "SQLite":
            return f"SQLite {db.get('sqlite_path')}"
        return f"{db.get('type')} {db.get('host')}:{db.get('port')}/{db.get('database')}"

    # ------------------------------------------------------------ 日志文件
    def _open_logfile(self):
        try:
            d = os.path.join(base_dir(), "logs")
            os.makedirs(d, exist_ok=True)
            # 长期定时运行会不断产生日志，只保留最近 300 个，避免占满磁盘
            try:
                olds = sorted(f for f in os.listdir(d)
                              if f.startswith("sync_") and f.endswith(".log"))
                for f in olds[:-299] if len(olds) >= 300 else []:
                    try:
                        os.remove(os.path.join(d, f))
                    except OSError:
                        pass
            except OSError:
                pass
            name = datetime.datetime.now().strftime("sync_%Y%m%d_%H%M%S.log")
            self._fh = open(os.path.join(d, name), "a", encoding="utf-8")
        except OSError:
            self._fh = None

    def _close_logfile(self):
        try:
            if self._fh:
                self._fh.close()
        except (OSError, ValueError):
            pass
        self._fh = None

    # ------------------------------------------------------------ 增量状态
    def _state_path(self):
        inc = (self.cfg.get("source") or {}).get("incremental") or {}
        name = inc.get("state_file") or "state.json"
        if not os.path.isabs(name):
            name = os.path.join(base_dir(), "state", name)
        return name

    def _load_state(self):
        p = self._state_path()
        try:
            with open(p, "r", encoding="utf-8") as f:
                return json.load(f) or {}
        except (OSError, ValueError):
            return {}

    def _save_state(self):
        inc = (self.cfg.get("source") or {}).get("incremental") or {}
        if (inc.get("mode") or "none") == "none":
            return
        p = self._state_path()
        data = self._load_state()
        data["last_run"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if self.stats.get("last_value") not in (None, ""):
            data["last_value"] = self.stats["last_value"]
        data["rows"] = self.stats.get("rows")
        try:
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except OSError as e:
            self.log(f"增量状态写入失败：{e}")

    def _cursor_field(self):
        """增量游标字段：优先 incremental.early_stop_field，其次分页的 cursor_field。"""
        inc = (self.cfg.get("source") or {}).get("incremental") or {}
        field = (inc.get("early_stop_field") or "").strip()
        if not field:
            pag = (self.cfg.get("source") or {}).get("pagination") or {}
            field = (pag.get("cursor_field") or "").strip()
        return field

    def _update_cursor(self, records):
        """从本页记录里取游标字段最大值，推进 stats['last_value']（仅在整轮成功后写盘）。"""
        if (self.cfg.get("runtime") or {}).get("ignore_incremental"):
            return
        inc = (self.cfg.get("source") or {}).get("incremental") or {}
        if (inc.get("mode") or "none").lower() not in ("param", "early_stop"):
            return
        field = self._cursor_field()
        if not field:
            return
        from .jsonx import resolve as jresolve
        vals = []
        for r in records:
            if not isinstance(r, dict):
                continue
            v = jresolve(r, field)
            if v not in (None, ""):
                vals.append(v)
        if not vals:
            return
        best = self.stats.get("last_value")
        for v in vals:
            if best is None:
                best = v
                continue
            try:
                if v > best:
                    best = v
            except TypeError:
                if str(v) > str(best):
                    best = v
        self.stats["last_value"] = best

    def _apply_incremental(self):
        """把上次成功的游标值填进参数；early_stop 只读取游标用于判断新旧。"""
        if (self.cfg.get("runtime") or {}).get("ignore_incremental"):
            self.log("本次按全量拉取（忽略增量游标）")
            return
        inc = (self.cfg.get("source") or {}).get("incremental") or {}
        mode = (inc.get("mode") or "none").lower()
        if mode not in ("param", "early_stop"):
            return
        st = self._load_state()
        last = st.get("last_value")
        if last in (None, ""):
            if mode == "param":
                self.log("增量：还没有历史游标，本次按全量拉取")
            return
        inc["last_value"] = last
        if mode != "param":
            return
        param = (inc.get("param") or "").strip()
        if not param:
            return
        # 回退 overlap_days 天，避免边界数据被漏掉
        try:
            overlap = int(inc.get("overlap_days") or 0)
        except (TypeError, ValueError):
            overlap = 0
        value = last
        if overlap:
            try:
                d = datetime.datetime.strptime(str(last)[:19], "%Y-%m-%d %H:%M:%S")
            except ValueError:
                try:
                    d = datetime.datetime.strptime(str(last)[:10], "%Y-%m-%d")
                except ValueError:
                    d = None
            if d:
                value = (d - datetime.timedelta(days=overlap)).strftime(
                    inc.get("date_format") or "%Y-%m-%d")
        params = (self.cfg.get("source") or {}).get("params")
        found = False
        if isinstance(params, list):
            for item in params:
                if isinstance(item, dict) and (item.get("name") or "") == param:
                    item["value"] = str(value)
                    item["enabled"] = True
                    found = True
                    break
        if not found and isinstance(params, list):
            params.append({"name": param, "value": str(value), "enabled": True})
        self.log(f"增量：参数 {param} = {value}")

    # ------------------------------------------------------------ 取数
    def _iter_records(self):
        self._apply_incremental()
        inc = (self.cfg.get("source") or {}).get("incremental") or {}
        cursor_field = self._cursor_field()
        mode = (inc.get("mode") or "none").lower()
        if (self.cfg.get("runtime") or {}).get("ignore_incremental"):
            mode = "none"
        if mode in ("param", "early_stop") and not cursor_field:
            self.log("提醒：增量模式未配置游标字段（early_stop_field），游标值不会自动推进")
        from .jsonx import resolve as jresolve
        for records, meta in self.source.iter_pages(should_stop=lambda: self._stop.is_set(),
                                                    on_page=self._on_page):
            if not self._checkpoint():
                raise SyncStopped()
            self.stats["records"] += len(records)
            if meta.get("total"):
                self.stats["total"] = meta["total"]
            if mode == "early_stop" and cursor_field:
                last_val = inc.get("last_value")
                if last_val not in (None, ""):
                    vals = [jresolve(r, cursor_field) for r in records if isinstance(r, dict)]
                    vals = [v for v in vals if v not in (None, "")]
                    if vals:
                        try:
                            newest = max(vals)
                        except TypeError:
                            newest = max(vals, key=str)
                        try:
                            is_old = newest <= last_val
                        except TypeError:
                            is_old = str(newest) <= str(last_val)
                        if is_old:
                            self.log(f"增量：本页数据都早于上次游标 {last_val}，停止翻页")
                            return
            # 本页数据已确认要处理，推进本轮游标（整轮成功后才写状态文件）
            self._update_cursor(records)
            for r in records:
                yield r
            self._emit("fetching")

    def _iter_pairs(self):
        """按 transform.expand 把「企业 → 资料」这类嵌套结构摊成一条条待写入记录。"""
        for rec in self._iter_records():
            yield from self.mapper.iter_pairs([rec])

    def _on_page(self, page, count, total=None):
        self.stats["pages"] = max(self.stats.get("pages") or 0, page)
        try:
            if total:
                self.stats["total"] = int(total)
        except (TypeError, ValueError):
            pass

    # ------------------------------------------------------------ 流式写入
    def _run_stream(self):
        """流式写入：先攒一小批样本确定列，之后逐批写，内存占用与数据量无关。"""
        target = self.cfg.get("target") or {}
        batch_size = max(1, int(target.get("batch_size") or
                                (self.cfg.get("runtime") or {}).get("commit_every") or 500))
        sample_limit = min(batch_size, 200)
        prefetch, buf, prepared = [], [], False
        try:
            for kid, parent in self._iter_pairs():
                if not prepared:
                    prefetch.append((kid, parent))
                    if len(prefetch) >= sample_limit:
                        self.mapper.prepare([p for p, _ in prefetch])
                        self._ensure_table()
                        prepared = True
                        self._write_rows([self.mapper.build_row(k, p, index=i + 1)
                                          for i, (k, p) in enumerate(prefetch)])
                        prefetch = []
                        self._emit("writing")
                    continue
                buf.append((kid, parent))
                if len(buf) >= batch_size:
                    self._write_buffer(buf)
                    buf = []
                    self._emit("writing")
        except BaseException:
            # 取数中途报错（strict_total 校验失败、网络错误、人工停止等）：先把已取到的行落库再抛出，
            # 避免已取的数据留在缓冲区里跟着异常丢掉
            try:
                if prepared and buf:
                    self._write_buffer(buf)
                    buf = []
                    self._emit("writing")
                elif not prepared and prefetch:
                    self.log(f"取数提前结束，先写入已取到的 {len(prefetch)} 行")
                    self.mapper.prepare([k for k, _ in prefetch])
                    self._ensure_table()
                    self._write_rows([self.mapper.build_row(k, p, index=i + 1)
                                      for i, (k, p) in enumerate(prefetch)])
                    prefetch = []
            except Exception as e:
                self.log(f"异常收尾时写入失败：{e}")
            raise
        if not prepared:
            if not prefetch:
                self.log("接口没有返回任何记录，未做任何写入")
                self._prepare_empty()
                return
            self.mapper.prepare([k for k, _ in prefetch])
            self._ensure_table()
            self._write_rows([self.mapper.build_row(k, p, index=i + 1)
                              for i, (k, p) in enumerate(prefetch)])
            return
        if buf:
            self._write_buffer(buf)
        self._emit("writing")

    def _write_buffer(self, pairs):
        """流式模式写一批：自动建列时检查本批是否带出新字段，避免后出现的字段被悄悄丢掉。"""
        if not pairs:
            return
        if self.mapper.auto:
            added = self.mapper.prepare([k for k, _ in pairs])
            if added:
                mode = ((self.cfg.get("target") or {}).get("write_mode") or "upsert").lower()
                if mode != "upsert":
                    raise DbError(
                        "本批数据出现自动建列样本里没有的新字段：" + "、".join(added)
                        + "；append/refresh 需要整轮回滚，不能在写入中途改表，本次已中止未写入。"
                        "请把 target.buffer_all 设为 true 后重跑（先取全量再定列），"
                        "或改用 upsert / 静态列映射")
                self.log("本批出现新字段，自动补列后继续：" + "、".join(added))
                self._ensure_table()
        base = self.stats["rows"]
        rows = [self.mapper.build_row(k, p, index=base + i + 1)
                for i, (k, p) in enumerate(pairs)]
        self._widen_for_rows(rows)
        self._write_rows(rows)

    def _widen_for_rows(self, rows):
        """自动列：本批出现比建表列长度更长的值时先把列加宽，别等数据库报 1406/2628/12899 丢行。

        采样只能看到前面几百条，长文本/非空数组常在后面才出现；这里按本批实际值兜底。
        仅在 upsert 流式写入时做（append/refresh 要保证整轮回滚，不能中途 DDL）。
        """
        if not self.mapper.auto or not rows:
            return
        mode = ((self.cfg.get("target") or {}).get("write_mode") or "upsert").lower()
        if mode != "upsert":
            return
        changed = False
        for c in self._columns:
            if (c.get("type") or "") != "str":
                continue
            name = c["name"]
            meta = self._db_cols.get(name.lower()) or {}
            dtype = (meta.get("type") or "").lower()
            if "char" not in dtype or "text" in dtype or "clob" in dtype:
                continue
            try:
                cur = int(meta.get("length") or 0)
            except (TypeError, ValueError):
                cur = 0
            if cur <= 0:
                continue
            need = 0
            for r in rows:
                v = r.get(name)
                if isinstance(v, str) and len(v) > need:
                    need = len(v)
            if need <= cur:
                continue
            self.log(f"自动列 {name} 出现 {need} 字符的长值（建表长度 {cur}），先加宽列再写入")
            try:
                if self.adapter.widen_string_column(self._table, name, cur, need):
                    changed = True
            except DbError as e:
                self.log(f"加宽列 {name} 失败：{e}")
        if changed:
            try:
                self._db_cols = {str(x["name"]).lower(): x
                                 for x in self.adapter.list_columns(self._table)}
            except DbError:
                pass

    # ------------------------------------------------------------ 缓冲写入（先取全量再定列）
    def _run_buffered(self):
        target = self.cfg.get("target") or {}
        batch_size = max(1, int(target.get("batch_size") or 500))
        items = []
        for rec in self._iter_records():
            items.append(rec)
        self.log(f"已取回 {len(items)} 条记录，开始确定列结构")
        self.mapper.prepare(items)
        self._ensure_table()
        if not items:
            self.log("接口没有返回任何记录，未做任何写入")
            return
        buf = []
        for kid, parent in self.mapper.iter_pairs(items):
            if not self._checkpoint():
                raise SyncStopped()
            buf.append(self.mapper.build_row(kid, parent, index=self.stats["rows"] + len(buf) + 1))
            if len(buf) >= batch_size:
                self._widen_for_rows(buf)
                self._write_rows(buf)
                buf = []
                self._emit("writing")
        if buf:
            self._widen_for_rows(buf)
            self._write_rows(buf)
        self._emit("writing")

    # ------------------------------------------------------------ 建表
    def _ensure_table(self):
        target = self.cfg.get("target") or {}
        table = (target.get("table") or "").strip()
        schema = (target.get("schema") or "").strip()
        if schema and "." not in table:
            table = f"{schema}.{table}"
        cols = self.mapper.all_columns()
        self.stats["columns"] = len(cols)
        if not cols:
            raise DbError("没有解析出任何列，无法建表/写库")
        self.log(f"目标列 {len(cols)} 个：" + "、".join(c["name"] for c in cols[:12])
                 + ("…" if len(cols) > 12 else ""))
        if target.get("auto_create", True):
            created = self.adapter.create_standard_table(
                table, [(c["name"], c["name"], c["type"], c.get("length") or 0) for c in cols])
            if created:
                self.log(f"目标表 {table} 已创建")
        elif not self.adapter.table_exists(table):
            raise DbError(f"目标表 {table} 不存在，且没有开启自动建表")
        self._db_cols = {str(c["name"]).lower(): c for c in self.adapter.list_columns(table)}
        self._table = table
        self._columns = cols

    def _prepare_empty(self):
        """空数据也要保证目标表存在（配置了自动建表时）。"""
        target = self.cfg.get("target") or {}
        if not target.get("auto_create", True):
            return
        try:
            self._ensure_table()
        except DbError as e:
            self.log(f"空数据建表跳过：{e}")

    # ------------------------------------------------------------ 写入
    def _write_rows(self, rows):
        if not rows:
            return
        target = self.cfg.get("target") or {}
        mode = (target.get("write_mode") or "upsert").lower()
        cols = [c["name"] for c in self._columns]
        keys = [str(k) for k in (target.get("key_columns") or []) if str(k).strip()]
        # 动态列/自动列都可能与主键列名大小写不一致，统一按实际列名取
        key_map = {}
        lower = {c.lower(): c for c in cols}
        for k in keys:
            real = lower.get(k.lower())
            if real:
                key_map[k] = real
            else:
                self.log(f"主键列 {k} 不在目标列里，已忽略该主键")
        keys = list(key_map.values())

        clean = []
        for row in rows:
            self.stats["rows"] += 1
            vals = []
            for c in cols:
                v = row.get(c)
                meta = self._db_cols.get(c.lower()) or {}
                vals.append(self.adapter.coerce(v, meta))
            clean.append(vals)
        if not clean:
            return

        if mode == "refresh" and not self._refresh_cleared:
            self.adapter.delete_all(self._table, commit=False)
            self._refresh_cleared = True
            self.log(f"覆盖写入：已清空 {self._table}（未提交，失败可回滚）")

        if mode == "upsert" and keys:
            self._upsert(cols, keys, clean)
        else:
            n = self.adapter.insert_many(self._table, cols, clean)
            self.stats["inserted"] += n
            # refresh / append 整轮一个事务：中途失败或停止时统一回滚，
            # 避免 append 只写进前几批、重跑又重复写入。upsert 每批提交（幂等）。
            # 最终由 run_once 末尾统一 commit。

    def _upsert(self, cols, keys, rows):
        key_idx = [cols.index(k) for k in keys]
        set_cols = [c for c in cols if c not in keys]
        set_idx = [cols.index(c) for c in set_cols]
        # 0) 同一批里主键重复的先合并（后者覆盖前者），否则两条都会被判成"新增"而插成重复行
        rows, dropped = self._dedupe(rows, key_idx)
        if dropped:
            self.stats["skipped"] += dropped
            self.log(f"本批有 {dropped} 行主键与同批其它行重复，已合并（如需按其它口径区分，"
                     f"把 target.key_columns 加宽）")
        # 1) 查出候选已存在行（用第一个主键列做 IN，再在内存里比对完整组合）
        values = []
        for r in rows:
            v = r[key_idx[0]]
            if v is None or v == "":
                continue
            values.append(v)
        existing = set()
        if values:
            try:
                if len(keys) == 1:
                    found = self.adapter.select_in(self._table, keys, keys[0], list(dict.fromkeys(values)))
                    for r in found:
                        existing.add(tuple(self._norm(x) for x in r))
                else:
                    found = self.adapter.select_keys(self._table, keys, {keys[0]: list(dict.fromkeys(values))})
                    for r in found:
                        existing.add(tuple(self._norm(x) for x in r))
            except DbError as e:
                # 查询主键失败时如果按“全新增”继续，已有主键会被再插一遍造成重复数据
                self.log(f"查询已存在主键失败，已中止本批 upsert（避免重复写入）：{e}")
                raise
        updates, inserts = [], []
        for r in rows:
            kv = tuple(r[i] for i in key_idx)
            if any(v is None or v == "" for v in kv):
                inserts.append(r)
                continue
            if tuple(self._norm(x) for x in kv) in existing:
                updates.append(r)
            else:
                inserts.append(r)
        # 2) 先更新
        done = 0
        if updates:
            if len(keys) == 1:
                payload = [[r[i] for i in set_idx] + [r[key_idx[0]]] for r in updates]
                done = self.adapter.update_many(self._table, set_cols, keys[0], payload)
            else:
                for r in updates:
                    where = {k: r[cols.index(k)] for k in keys}
                    try:
                        self.adapter.update_where(self._table, set_cols,
                                                  [r[i] for i in set_idx], where)
                        done += 1
                    except DbError as e:
                        self.stats["errors"] += 1
                        self.log(f"更新失败（{where}）：{e}")
        self.stats["updated"] += done
        # 3) 再新增
        if inserts:
            try:
                n = self.adapter.insert_many(self._table, cols, inserts)
                self.stats["inserted"] += n
            except DbError as e:
                self.stats["errors"] += len(inserts)
                self.log(f"批量插入失败，改逐行重试：{e}")
                for r in inserts:
                    try:
                        self.adapter.insert_row(self._table, cols, r)
                        self.stats["inserted"] += 1
                    except DbError as e2:
                        self.stats["errors"] += 1
                        self.log(f"插入失败：{e2}")
        self.adapter.commit()

    @staticmethod
    def _norm(v):
        """比较主键时统一成字符串，避免 1 与 '1'、带空格的值被当成不同行。"""
        s = as_text(v)
        return (s or "").strip()

    def _dedupe(self, rows, key_idx):
        """同一批内按主键去重：位置取首次出现，内容取最后一次（后写覆盖先写）。"""
        seen, out, tail, dropped = {}, [], [], 0
        for r in rows:
            kv = tuple(self._norm(r[i]) for i in key_idx)
            if any(not v for v in kv):
                tail.append(r)      # 主键为空的不参与合并
                continue
            if kv in seen:
                out[seen[kv]] = r
                dropped += 1
                continue
            seen[kv] = len(out)
            out.append(r)
        return out + tail, dropped
