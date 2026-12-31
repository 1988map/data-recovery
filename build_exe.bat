@echo off
chcp 65001 >nul
REM ============================================================================
REM  data-recovery GUI build script (PyInstaller, onefile + windowed)
REM
REM  Usage: run build_exe.bat from the repository root.
REM  Dependency: PyInstaller is needed at BUILD TIME ONLY (pip install pyinstaller).
REM               The produced exe has zero third-party runtime dependencies.
REM
REM  Icon placeholder:
REM    No .ico is shipped. If packaging\data-recovery-gui.ico exists, it is used
REM    via --icon; otherwise PyInstaller's default icon is used.
REM ============================================================================

setlocal enabledelayedexpansion
cd /d "%~dp0"

echo [1/4] Checking Python ...
python -c "import sys; print(sys.version)" || (
    echo [ERROR] python not found. Install Python 3.10+ and add it to PATH.
    exit /b 1
)

echo [2/4] Checking tkinter ...
python -c "import tkinter; print('tkinter', tkinter.TkVersion)" || (
    echo [ERROR] tkinter ^(tcl/tk^) is missing in this Python. GUI cannot be built.
    exit /b 1
)

echo [3/4] Checking PyInstaller ...
python -m PyInstaller --version >nul 2>&1 || (
    echo [INFO] PyInstaller not installed, installing ^(build-time only^)...
    python -m pip install --upgrade pyinstaller || (
        echo [ERROR] Failed to install PyInstaller.
        exit /b 1
    )
)

echo [4/4] Building ...
set "ICON_ARG="
if exist "packaging\data-recovery-gui.ico" (
    set "ICON_ARG=--icon=packaging\data-recovery-gui.ico"
    echo Using icon: packaging\data-recovery-gui.ico
) else (
    echo No packaging\data-recovery-gui.ico found, using PyInstaller default icon ^(placeholder^).
)

python -m PyInstaller --noconfirm --clean --onefile --windowed ^
    --name data-recovery-gui ^
    --paths src ^
    --hidden-import data_recovery ^
    --hidden-import data_recovery.cli ^
    --hidden-import data_recovery.carve ^
    --hidden-import data_recovery.contacts ^
    --hidden-import data_recovery.record_recovery ^
    --hidden-import data_recovery.sqlite_recovery ^
    --hidden-import data_recovery.wechat_pc ^
    --hidden-import data_recovery.wechat_android ^
    --hidden-import data_recovery.wechat_android_crypto ^
    --hidden-import data_recovery.wechat_android_forensics ^
    --hidden-import data_recovery.backup_extractor ^
    --hidden-import data_recovery.gui ^
    %ICON_ARG% ^
    packaging\gui_entry.py

if errorlevel 1 (
    echo [ERROR] Build failed, exit code %errorlevel%
    exit /b %errorlevel%
)

echo.
echo [DONE] Artifact: dist\data-recovery-gui.exe
echo   selftest : dist\data-recovery-gui.exe --selftest
echo   CLI mode : dist\data-recovery-gui.exe --cli contacts ^<db^> -o ^<outdir^>
echo   GUI      : dist\data-recovery-gui.exe
endlocal
