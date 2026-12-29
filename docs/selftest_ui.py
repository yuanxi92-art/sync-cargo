# -*- coding: utf-8 -*-
"""界面自检（不弹窗）：构建主窗口、切遍所有页签、逐个载入内置模板、读回配置并校验。

    python docs/selftest_ui.py
"""
import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from PySide6.QtWidgets import QApplication  # noqa: E402

from app import config as cfgmod  # noqa: E402
from app.config import validate  # noqa: E402
from app.ui import MainWindow  # noqa: E402


def main():
    app = QApplication(sys.argv)
    w = MainWindow()
    tabs = w.tabs.count()
    for i in range(tabs):
        w.tabs.setCurrentIndex(i)
        app.processEvents()
        print(f"  页签 {i + 1}/{tabs}：{w.tabs.tabText(i)} 正常")

    ok = True
    names = cfgmod.list_presets()
    print(f"  内置模板 {len(names)} 份：" + "、".join(names))
    if not names:
        ok = False
    for name in names:
        w.cfg = cfgmod.load_preset(name)
        w._load_to_ui()
        app.processEvents()
        for i in range(tabs):
            w.tabs.setCurrentIndex(i)
            app.processEvents()
        back = w._collect()
        errs = [m for lv, m in validate(back) if lv == "error"]
        src = back["source"]
        print(f"  · {name}: {src['method']} {src['path']} / 鉴权 {src['auth']['type']}"
              f" / 分页 {src['pagination']['style']} / 展开 {back['transform']['expand']['enabled']}"
              f" / 列 {len(back['target']['columns'])} / 校验错误 {errs}")
        if errs:
            ok = False
        # 界面 ↔ 配置 往返：关键字段不能被改写
        if back["source"]["auth"]["sign_template"] != src["auth"]["sign_template"]:
            ok = False
            print("    [失败] 签名模板往返不一致")
        if int(back["source"]["pagination"]["page_size"]) != int(src["pagination"]["page_size"]):
            ok = False
            print("    [失败] page_size 往返不一致")
        if "dynamic" in back["transform"]:
            ok = False
            print("    [失败] 配置里不应再出现 dynamic")

    # 定时触发失败/配置不完整时不能弹模态框，否则无人值守会卡住后续定时轮次
    import app.ui as uimod
    calls = []

    class FakeMB:
        @classmethod
        def critical(cls, *a):
            calls.append(("critical", a[1] if len(a) > 1 else ""))

        @classmethod
        def warning(cls, *a):
            calls.append(("warning", a[1] if len(a) > 1 else ""))

        @classmethod
        def information(cls, *a):
            calls.append(("information", a[1] if len(a) > 1 else ""))

    old_mb = uimod.QMessageBox
    uimod.QMessageBox = FakeMB
    try:
        w._scheduled_run = True
        w._on_fail("模拟定时失败")
        if any(c[0] == "critical" for c in calls):
            ok = False
            print("    [失败] 定时失败不应弹模态框")
        else:
            print("  · 定时失败只记日志不弹框：正常")

        calls.clear()
        w._scheduled_run = False
        w._on_fail("模拟手动失败")
        if not any(c[0] == "critical" for c in calls):
            ok = False
            print("    [失败] 手动失败应弹框提示")
        else:
            print("  · 手动失败弹框提示：正常")

        calls.clear()
        saved_base, saved_path = w.e_base.text(), w.e_path.text()
        w.e_base.setText("")
        w.e_path.setText("")
        w._start(True)
        w.e_base.setText(saved_base)
        w.e_path.setText(saved_path)
        if any(c[0] in ("warning", "critical") for c in calls):
            ok = False
            print("    [失败] 定时触发遇配置不完整不应弹模态框")
        elif "定时任务配置不完整" not in w.txt_log.toPlainText():
            ok = False
            print("    [失败] 定时配置不完整应写入运行日志")
        else:
            print("  · 定时触发配置不完整只记日志：正常")

        w.chk_sched.setChecked(True)
        w.c_schedmode.setCurrentIndex(0)
        w.s_interval.setValue(7)
        w._refresh_next_run()
        snap = w._cfg_for_sched()
        sch = (snap or {}).get("schedule") or {}
        if not isinstance(snap, dict) or sch.get("enabled") is not True \
                or int(sch.get("interval_min") or 0) != 7:
            ok = False
            print("    [失败] 调度线程读取的配置快照未同步计划页设置")
        else:
            print("  · 调度线程只读主线程快照（不碰 Qt 控件）：正常")
    finally:
        uimod.QMessageBox = old_mb
        w._scheduled_run = False

    w.close()
    print("\n结果：" + ("界面自检通过" if ok else "界面自检失败"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())