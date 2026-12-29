# -*- coding: utf-8 -*-
"""通用接口同步工具 启动入口。

    python main.py                 打开界面
    python main.py --selftest      按当前 config.json 真跑一轮（结果写 selftest_result.txt）
    python main.py --drivercheck   检查打包后的数据库驱动是否齐全
"""
import os
import sys

if getattr(sys, "frozen", False):
    os.chdir(os.path.dirname(sys.executable))

from app.constants import APP_NAME  # noqa: E402


def _out_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def _selftest():
    import json
    import traceback

    from app.config import config_path, load_config
    from app.sync import SyncEngine

    out = os.path.join(_out_dir(), "selftest_result.txt")
    lines = [f"配置文件：{config_path()}", f"工作目录：{os.getcwd()}"]
    try:
        cfg = load_config()
        rows = []
        eng = SyncEngine(cfg, log=lambda m: rows.append(m))
        st = eng.run_once()
        lines.append("统计：" + json.dumps(st, ensure_ascii=False))
        lines.extend(rows[-8:])
        ok = st.get("errors") == 0 and st.get("rows", 0) > 0
    except Exception as e:
        lines.append("自检失败：" + str(e))
        lines.append(traceback.format_exc(limit=4))
        ok = False
    lines.insert(0, "结果：" + ("通过" if ok else "失败"))
    with open(out, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    print("\n".join(lines))
    return 0 if ok else 1


def _drivercheck():
    out = os.path.join(_out_dir(), "driver_check.txt")
    lines = []
    ok = True
    checks = [
        ("pymssql", "pymssql"),
        ("pymysql", "pymysql"),
        ("oracledb", "oracledb"),
        ("cryptography", "cryptography.hazmat.primitives.kdf.pbkdf2"),
        ("cryptography", "cryptography.hazmat.primitives.ciphers.aead"),
        ("cryptography", "cryptography.hazmat.bindings._rust"),
        ("psycopg2", "psycopg2"),
    ]
    for label, mod in checks:
        try:
            __import__(mod)
            lines.append(f"[OK] {label} -> {mod}")
        except Exception as e:
            if label == "psycopg2":
                lines.append(f"[SKIP] {label}: {e}（不用 PostgreSQL 可忽略）")
            else:
                ok = False
                lines.append(f"[FAIL] {label} -> {mod}: {e}")
    try:
        from app.dbs import make_adapter
        for t in ("SQL Server", "MySQL", "Oracle", "PostgreSQL", "SQLite"):
            lines.append(f"[OK] {t} -> {type(make_adapter(t, {})).__name__}")
    except Exception as e:
        ok = False
        lines.append(f"[FAIL] make_adapter: {e}")
    lines.insert(0, "结果：" + ("驱动齐全" if ok else "驱动缺失"))
    with open(out, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    print("\n".join(lines))
    return 0 if ok else 1


def _uicheck():
    """离屏构建界面，验证打包后的 PySide6 是否完整（不弹窗）。"""
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    out = os.path.join(_out_dir(), "uicheck_result.txt")
    lines = []
    ok = True
    try:
        from PySide6.QtWidgets import QApplication

        from app.ui import MainWindow
        app = QApplication(sys.argv)
        w = MainWindow()
        lines.append(f"页签数：{w.tabs.count()}")
        cfg = w._collect()
        lines.append(f"配置读回：{cfg['name']} / 表 {cfg['target']['table']} / "
                     f"列 {len(cfg['target']['columns'])}")
        w.close()
    except Exception as e:
        import traceback
        lines.append("界面自检失败：" + str(e))
        lines.append(traceback.format_exc(limit=4))
        ok = False
    lines.insert(0, "结果：" + ("通过" if ok else "失败"))
    with open(out, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    print("\n".join(lines))
    return 0 if ok else 1


def _fatal(exc):
    """界面版崩了也留证据：写文件 + 弹系统消息框（不依赖 Qt）。"""
    import traceback

    text = traceback.format_exc()
    path = os.path.join(_out_dir(), "startup_error.txt")
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
    except OSError:
        path = "(无法写入启动错误文件)"
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(
            None, f"启动失败：{exc}\n\n详细信息见：\n{path}", "通用接口同步工具", 0x10)
    except Exception:
        pass
    print(text)


def main():
    try:
        from app.config import ensure_user_files
        ensure_user_files()      # 打包后把 _internal 里的配置/示例复制到 exe 旁边
    except Exception:
        pass
    if "--uicheck" in sys.argv:
        sys.exit(_uicheck())
    if "--drivercheck" in sys.argv:
        sys.exit(_drivercheck())
    if "--selftest" in sys.argv:
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        sys.exit(_selftest())
    if "--cli" in sys.argv:
        from app.cli import main as cli_main
        sys.exit(cli_main([a for a in sys.argv[1:] if a != "--cli"]))

    os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "1")
    try:
        from PySide6.QtGui import QFont
        from PySide6.QtWidgets import QApplication

        from app.ui import MainWindow

        app = QApplication(sys.argv)
        app.setApplicationName(APP_NAME)
        app.setFont(QFont("Microsoft YaHei", 9))
        w = MainWindow()
        w.show()
        sys.exit(app.exec())
    except SystemExit:
        raise
    except BaseException as e:      # noqa: BLE001 窗口版看不到控制台，必须留证据
        _fatal(e)
        sys.exit(1)


if __name__ == "__main__":
    main()
