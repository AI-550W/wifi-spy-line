@echo off
cd /d "%~dp0"
:: 默认接 ESP32-S3 板子（--backend udp）；想先看模拟效果：start.bat --backend simulate
python -m spyline --backend udp %*
