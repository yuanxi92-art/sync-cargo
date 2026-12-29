@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

rem ① 优先用打包版（自带 Python 运行时，不依赖系统里有没有装 Python）
if exist "dist\通用接口同步工具\通用接口同步工具.exe" (
    start "" "dist\通用接口同步工具\通用接口同步工具.exe"
    exit /b 0
)

rem ② 其次找系统里的 Python
set "PYW="
for %%P in (pythonw.exe) do if not defined PYW set "PYW=%%~$PATH:P"
if not defined PYW if exist "%LOCALAPPDATA%\Programs\Python\Python313\pythonw.exe" set "PYW=%LOCALAPPDATA%\Programs\Python\Python313\pythonw.exe"
if not defined PYW if exist "%LOCALAPPDATA%\Programs\Python\Python312\pythonw.exe" set "PYW=%LOCALAPPDATA%\Programs\Python\Python312\pythonw.exe"
if not defined PYW if exist "%LOCALAPPDATA%\Programs\Python\Python311\pythonw.exe" set "PYW=%LOCALAPPDATA%\Programs\Python\Python311\pythonw.exe"
if not defined PYW if exist "C:\Python313\pythonw.exe" set "PYW=C:\Python313\pythonw.exe"
if not defined PYW if exist "C:\Python312\pythonw.exe" set "PYW=C:\Python312\pythonw.exe"

if defined PYW (
    start "" "%PYW%" "%~dp0main.py"
    exit /b 0
)

rem ③ 都没有：给出明确提示，不要静默失败
echo.
echo 没有找到可执行程序，请二选一：
echo   1) 直接用打包版：dist\通用接口同步工具\通用接口同步工具.exe（推荐，自带运行环境）
echo   2) 安装 Python 3.11+ 并执行 pip install -r requirements.txt 后重试
echo.
pause
