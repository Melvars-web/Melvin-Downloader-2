@echo off
REM Builds MelvinDownloader.exe  (needs Python 3.8+ from python.org)
python -m pip install --upgrade pyinstaller
python -m PyInstaller --onefile --windowed --name MelvinDownloader --icon icon.ico --add-data "icon.ico;." melvin_downloader.py
echo.
echo Done. Your exe is in the "dist" folder.
pause
