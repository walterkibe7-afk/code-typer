@echo off
setlocal
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 (
    where py >nul 2>nul
    if errorlevel 1 (
        echo Python was not found on PATH. Install Python and try again.
        pause
        exit /b 1
    )
    set "PY=py -3"
) else (
    set "PY=python"
)

:loop
%PY% typer.py config.json --random --loop %*
set "CODE=%errorlevel%"
if "%CODE%"=="0" goto :done
if "%CODE%"=="130" goto :done

echo.
echo code-typer exited with code %CODE%. Restarting in 10 seconds...
timeout /t 10 /nobreak >nul
goto :loop

:done
endlocal & exit /b %CODE%
