@echo off
rem Builds L2Monitor.exe (PyInstaller) and the installer dist\L2Monitor-Setup-*.exe (Inno Setup 6).
setlocal
cd /d "%~dp0"

echo [1/2] PyInstaller...
python -m PyInstaller --noconfirm --clean --windowed --name L2Monitor ^
  --icon "%~dp0installer\app.ico" ^
  --add-data "%~dp0installer\app.ico;." ^
  --hidden-import comtypes.client ^
  --hidden-import pystray._win32 ^
  --distpath build\dist --workpath build\work --specpath build ^
  l2_monitor.py
if errorlevel 1 goto fail

echo [2/2] Inno Setup...
set "ISCC=%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe"
if not exist "%ISCC%" set "ISCC=%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe"
if not exist "%ISCC%" set "ISCC=%ProgramFiles%\Inno Setup 6\ISCC.exe"
if not exist "%ISCC%" goto noiscc
for /f "usebackq delims=" %%v in (`python -c "import l2_monitor as m; print(m.APP_VERSION)"`) do set "VER=%%v"
if not defined VER goto fail
echo Version %VER%
"%ISCC%" /Q "/DAppVersion=%VER%" installer\L2Monitor.iss
if errorlevel 1 goto fail

echo.
echo Done: dist\L2Monitor-Setup-*.exe
exit /b 0

:noiscc
echo Inno Setup 6 not found. Install it: winget install JRSoftware.InnoSetup
:fail
echo BUILD FAILED.
exit /b 1
