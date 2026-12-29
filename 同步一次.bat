@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

if not exist "logs" mkdir "logs"

if exist "dist\通用接口同步工具\通用接口同步工具.exe" (
    "dist\通用接口同步工具\通用接口同步工具.exe" --cli --run
    goto :done
)

where python >nul 2>nul
if %errorlevel%==0 (
    python main.py --cli --run
    goto :done
)

echo 没有找到可执行程序：请直接用 dist\通用接口同步工具\通用接口同步工具.exe --cli --run
pause
exit /b 2

:done
if not %errorlevel%==0 (
    echo.
    echo 同步失败，退出码 %errorlevel%，日志见 logs 目录
    pause
)
