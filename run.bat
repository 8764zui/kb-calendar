@echo off
setlocal

rem Some schedulers run with a stripped PATH; prepend everything this script needs.
set "SYS=C:\Windows\System32"
set "DOCKER_BIN=C:\Program Files\Docker\Docker\resources\bin"
set "GIT_HOME=C:\Program Files\Git"
set "PATH=%SYS%;%DOCKER_BIN%;%GIT_HOME%\cmd;%GIT_HOME%\bin;%GIT_HOME%\usr\bin;%PATH%"

chcp 65001 >nul

rem Pick the first Python that has every dependency. The isolated runtime lives
rem outside the Low-IL sandbox folder so it can reach the Docker named pipe;
rem app-bundled runtimes are kept as fallbacks.
set "PY="
for %%P in (
  "C:\Users\Weeee\Documents\.kb-calendar-runtime\Scripts\python.exe"
  "C:\Users\Weeee\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe"
  "python"
) do (
  if not defined PY (
    "%%~P" -c "import requests,socks,PIL,lxml" >nul 2>nul
    if not errorlevel 1 set "PY=%%~P"
  )
)

if not defined PY (
  echo [FAIL] no Python with required dependencies was found
  exit /b 5
)

echo Using Python: %PY%
"%PY%" "%~dp0kb_update.py" --push %*
set ERR=%ERRORLEVEL%

echo.
rem Exit codes: 0=OK 2=missing jw_pass 3=VPN tunnel failed 4=login failed
rem             5=no usable Python 6=target unreachable 7=Docker engine down
if %ERR%==0 (echo [OK] course schedule synced) else (echo [FAIL] exit code %ERR% & echo [INFO] details: "%~dp0last_run.json" and "%~dp0logs")
exit /b %ERR%