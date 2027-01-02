@echo off
rem 一键：自动读本机 WiFi 生成配置（缺配置时）→ 编译固件 → 烧录到板子 → 打开串口日志
rem 用法：flash.bat [COM口，默认 COM5]
rem 需要已安装 ESP-IDF v5.x（安装时会生成「ESP-IDF 命令提示符」，在里面运行本脚本即可）。
setlocal
set PORT=%~1
if "%PORT%"=="" set PORT=COM5
if defined IDF_PATH if exist "%IDF_PATH%\export.bat" call "%IDF_PATH%\export.bat" >nul 2>nul
if not exist "%~dp0main\wifi_config.h" (
  echo [*] 未找到 main\wifi_config.h，自动读取本机当前连接的 WiFi...
  python "%~dp0gen_wifi_config.py"
  if errorlevel 1 (
    echo [x] 自动读取 WiFi 失败：请先把电脑连上家里 2.4GHz WiFi 后重试
    exit /b 1
  )
)
pushd "%~dp0"
idf.py -p %PORT% build flash monitor
popd
endlocal
