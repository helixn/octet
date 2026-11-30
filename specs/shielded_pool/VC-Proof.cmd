@echo off
setlocal EnableExtensions DisableDelayedExpansion
chcp 65001 >nul
if /i "%~1"=="--help" goto help

set "winbin=%SystemRoot%\System32"
set "powershellExe=%winbin%\WindowsPowerShell\v1.0\powershell.exe"
"%powershellExe%" -NoProfile -NonInteractive -Command "$ErrorActionPreference='Stop'; $id=[Security.Principal.WindowsIdentity]::GetCurrent(); if ([Security.Principal.WindowsPrincipal]::new($id).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) { exit 0 }; exit 3"
if "%errorlevel%"=="3" goto proof
if errorlevel 1 goto failure

echo Включаю компонент Windows для WSL2...
"%winbin%\dism.exe" /online /enable-feature /featurename:VirtualMachinePlatform /all /norestart
set "result=%errorlevel%"
if "%result%"=="3010" goto boot
if not "%result%"=="0" goto failure
:boot
"%powershellExe%" -NoProfile -NonInteractive -Command "$exe=Join-Path $env:SystemRoot 'System32\bcdedit.exe'; $data = & $exe /enum '{current}'; if ($LASTEXITCODE -ne 0) { Write-Output $data; exit 1 }; if ($data -match '^\s*hypervisorlaunchtype\s+Off\s*$') { & $exe /set '{current}' hypervisorlaunchtype Auto; exit $LASTEXITCODE }; exit 0"
if errorlevel 1 goto failure
echo Сохрани открытые документы и перезагрузи компьютер.
echo После перезагрузки запусти этот же файл обычным двойным щелчком.
pause
exit /b 0

:proof
set "WSL_UTF8=1"
"%winbin%\wsl.exe" -d Ubuntu-24.04 -- uname -m
if errorlevel 1 goto failure
"%winbin%\wsl.exe" -d Ubuntu-24.04 --cd "%~dp0." -- bash ./run_proof.sh
if errorlevel 1 goto failure
echo Проверка тестового доказательства VC завершена.
pause
exit /b 0

:failure
echo Команда завершилась ошибкой. Подробности выше.
pause
exit /b 1

:help
echo Запуск от имени администратора: настройка Windows для WSL2.
echo Обычный запуск: тест доказательства VC в Ubuntu-24.04.
exit /b 0
