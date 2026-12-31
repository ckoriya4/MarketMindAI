@echo off
set "STARTUP=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup"
powershell -NoProfile -Command "$s=(New-Object -ComObject WScript.Shell).CreateShortcut('%STARTUP%\TelegramExcel.lnk'); $s.TargetPath='%~dp0run_hidden.vbs'; $s.WorkingDirectory='%~dp0'; $s.Save()"
echo.
echo Ho gaya. Ab laptop on hote hi script apne aap chalu ho jayegi.
echo Abhi chalu karne ke liye run_hidden.vbs pe double click karo.
pause
