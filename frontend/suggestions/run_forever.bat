@echo off
cd /d "%~dp0"
:loop
echo [%date% %time%] sheet script shuru >> log.txt
python -u telegram_to_sheet.py >> log.txt 2>&1
echo [%date% %time%] script ruk gayi, 30 sec mein dobara shuru >> log.txt
timeout /t 30 /nobreak >nul
goto loop
