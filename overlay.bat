@echo off
chcp 65001 >nul
if "%~1"=="" (
    echo 將 GoPro MP4 拖去呢個 .bat 上面放手，就會生成 telemetry overlay 字幕 ^(.ass^)
    pause
    exit /b
)
where py >nul 2>&1
if %errorlevel%==0 (
    py "%~dp0gopro_telemetry_overlay.py" %*
) else (
    python "%~dp0gopro_telemetry_overlay.py" %*
)
pause
