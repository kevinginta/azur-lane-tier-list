@echo off
rem Stops the overlay from starting with Windows.
del "%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\AL Gear Overlay.lnk" 2>nul
echo Removed from startup. Use the Quit button to close a running overlay.
pause
