@echo off
title Build DriveSift.exe
cd /d "%~dp0"
echo Installing build tools...
py -3 -m pip install pyinstaller==6.11.1 -r requirements.txt || python -m pip install pyinstaller==6.11.1 -r requirements.txt
echo Building DriveSift.exe ...
set ARGS=--noconfirm --onefile --windowed --name DriveSift --icon assets\drivesift.ico --add-data "assets;assets" drivesift.py
py -3 -m PyInstaller %ARGS% || python -m PyInstaller %ARGS%
echo.
echo Done! Your app is in the "dist" folder: dist\DriveSift.exe
pause
