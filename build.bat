@echo off
chcp 65001 >nul
setlocal EnableDelayedExpansion
cd /d "%~dp0"

echo ============================================================
echo   文件夹变化对比器 - 单文件 EXE 打包脚本 (v1.8.0)
echo ============================================================
echo.

echo [1/4] 检查可选资源
set "EXTRA="
if exist "app.ico" (
    echo   找到应用图标 app.ico
    set "EXTRA=!EXTRA! --icon app.ico"
) else (
    echo   未找到 app.ico，将使用默认图标（不影响功能）
)
if exist "version_info.txt" (
    echo   找到版本信息 version_info.txt
    set "EXTRA=!EXTRA! --version-file version_info.txt"
) else (
    echo   未找到 version_info.txt，exe 将不含版本信息
)
echo 资源检查完成。

echo.
echo [2/4] 安装依赖（已安装则瞬间跳过）
python -m pip install -r requirements.txt
if errorlevel 1 goto fail

echo.
echo [3/4] 开始使用 PyInstaller 打包
echo   单文件 + 无控制台 + 排除无用模块
python -m PyInstaller ^
    --onefile ^
    --windowed ^
    --clean ^
    --noconfirm ^
    --name "文件夹变化对比器" ^
    !EXTRA! ^
    --exclude-module PyQt5.QtWebEngine ^
    --exclude-module PyQt5.QtWebEngineCore ^
    --exclude-module PyQt5.QtWebEngineWidgets ^
    --exclude-module PyQt5.QtMultimedia ^
    --exclude-module PyQt5.QtMultimediaWidgets ^
    --exclude-module PyQt5.QtQml ^
    --exclude-module PyQt5.QtQuick ^
    --exclude-module PyQt5.QtQuickWidgets ^
    --exclude-module PyQt5.QtTest ^
    --exclude-module PyQt5.QtSql ^
    --exclude-module tkinter ^
    main.py
if errorlevel 1 goto fail

echo.
echo [4/4] 打包完成
echo.
echo 输出文件：%~dp0dist\文件夹变化对比器.exe
echo.
echo 该 exe 为单文件，自带 Python 与 Qt 运行库，
echo 可直接复制到任意 Windows 电脑运行，无需额外安装环境。
echo 历史记录会生成在 exe 同目录的 folder_diff_records.json；
echo 若该目录不可写，则自动回退到 %%LOCALAPPDATA%% 目录。
echo.
pause
exit /b 0

:fail
echo.
echo [错误] 打包失败，请根据上方日志排查。
pause
exit /b 1
