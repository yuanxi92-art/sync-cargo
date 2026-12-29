# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包脚本。

    python -m PyInstaller 通用接口同步工具.spec --noconfirm

产物：dist/通用接口同步工具/通用接口同步工具.exe（onedir 模式，启动快、便于换配置）
打包完成后务必跑一次 dist\通用接口同步工具\通用接口同步工具.exe --drivercheck
"""

a = Analysis(
    ['main.py'],
    pathex=[],
    binaries=[],
    datas=[('presets', 'presets'), ('docs', 'docs'), ('configs', 'configs')],
    hiddenimports=[
        'pymssql',
        'pymysql',
        'oracledb',
        'cryptography',
        'cryptography.hazmat.bindings._rust',
        'cryptography.hazmat.primitives.kdf.pbkdf2',
        'cryptography.hazmat.primitives.ciphers.aead',
        'PySide6.QtCore',
        'PySide6.QtGui',
        'PySide6.QtWidgets',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['tkinter', 'numpy', 'pandas', 'matplotlib', 'PySide6.QtWebEngineCore',
              'PySide6.QtWebEngineWidgets', 'PySide6.Qt3DCore', 'PySide6.QtMultimedia',
              'PySide6.QtQuick', 'PySide6.QtQml', 'PySide6.QtCharts'],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='通用接口同步工具',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='通用接口同步工具',
)
