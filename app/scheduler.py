# -*- coding: utf-8 -*-
"""内置定时调度：按间隔分钟或每日固定时刻触发同步。"""
import datetime
import threading


class Scheduler(threading.Thread):
    def __init__(self, get_cfg, trigger, log=None):
        super().__init__(daemon=True)
        self._get_cfg = get_cfg
        self._trigger = trigger
        self._log = log or (lambda m: None)
        self._stop = threading.Event()
        self.next_run = None
        self.last_run = None
        self._sig = None
        self._lock = threading.RLock()

    def stop(self):
        self._stop.set()

    def sync_snapshot(self, cfg):
        """主线程计划页变动后立即同步快照并重算下次运行时间。"""
        with self._lock:
            s = (cfg or {}).get("schedule") or {}
            self._sig = self._signature(s)
            self.next_run = self.compute_next(cfg) if s.get("enabled") else None
            return self.next_run

    @staticmethod
    def _signature(s):
        """计划参数签名：页面改了间隔/时刻后，调度线程要重新计算下次运行时间。"""
        return (bool(s.get("enabled")), s.get("mode"), s.get("interval_min"),
                (s.get("daily_time") or "").strip(), bool(s.get("use_incremental")))

    def compute_next(self, cfg=None, now=None):
        s = (cfg or self._get_cfg() or {}).get("schedule") or {}
        if not s.get("enabled"):
            return None
        now = now or datetime.datetime.now()
        if s.get("mode") == "daily":
            t = (s.get("daily_time") or "08:30").strip()
            try:
                parts = t.split(":")
                hh, mm = int(parts[0]), int(parts[1])
                if not (0 <= hh <= 23 and 0 <= mm <= 59):
                    raise ValueError("out of range")
            except Exception:
                hh, mm = 8, 30
            nxt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if nxt <= now:
                nxt += datetime.timedelta(days=1)
            return nxt
        try:
            minutes = max(1, int(s.get("interval_min") or 30))
        except (TypeError, ValueError):
            minutes = 30
        return now + datetime.timedelta(minutes=minutes)

    def refresh(self):
        self.next_run = self.compute_next()

    def tick(self, now=None):
        """单次检查：计划变更时重算下次时间；到点返回 True 并推进到下一次。"""
        cfg = self._get_cfg() or {}
        s = cfg.get("schedule") or {}
        now = now or datetime.datetime.now()
        sig = self._signature(s)
        if not s.get("enabled"):
            self._sig = sig
            self.next_run = None
            return False
        if self._sig != sig:
            self._sig = sig
            self.next_run = self.compute_next(cfg, now)
        if self.next_run is None:
            self.next_run = self.compute_next(cfg, now)
        if self.next_run and now >= self.next_run:
            self.last_run = now
            self._log(f"定时任务触发：{self.last_run.strftime('%Y-%m-%d %H:%M:%S')}")
            self.next_run = self.compute_next(cfg, now)
            return True
        return False

    def run(self):
        self.refresh()
        while not self._stop.wait(20):
            try:
                if self.tick():
                    self._trigger()
            except Exception as e:
                self._log(f"定时调度异常：{e}")
