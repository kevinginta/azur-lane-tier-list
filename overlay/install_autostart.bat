@echo off
rem Starts the overlay hidden every time you sign in to Windows.
rem After that, just press Ctrl+Shift+G in Azur Lane.
cd /d "%~dp0"
if not exist .venv (
  echo Setting up Python packages, this takes a minute the first time...
  py -3 -m venv .venv || python -m venv .venv
  .venv\Scripts\python -m pip install -r requirements.txt
)
.venv\Scripts\python -c "import tkinter" 2>nul || (
  echo.
  echo Your Python install is missing Tcl/Tk, which the overlay needs for its window.
  echo Install Python 3.11 or newer from python.org with the default options,
  echo then delete the .venv folder here and run this file again.
  pause
  exit /b 1
)
set "LNK=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\AL Gear Overlay.lnk"
powershell -NoProfile -Command "$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:LNK); $s.TargetPath='%~dp0.venv\Scripts\pythonw.exe'; $s.Arguments='\"%~dp0al_overlay.py\" --background'; $s.WorkingDirectory='%~dp0'; $s.Description='Azur Lane gear overlay (Ctrl+Shift+G)'; $s.Save()"
start "" .venv\Scripts\pythonw al_overlay.py --background
echo.
echo Done. The overlay is running in the background and will start with Windows.
echo Press Ctrl+Shift+G on a ship's Details screen to open it.
pause
