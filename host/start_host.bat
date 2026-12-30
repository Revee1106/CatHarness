@echo off
setlocal DisableDelayedExpansion
set "HOST_ENV=%~dp0host.env"
if exist "%HOST_ENV%" call :read_host_env "%HOST_ENV%"
if not defined RELAY_URL goto :missing_relay
if not defined HOST_TOKEN goto :missing_token
if /i "%HOST_TOKEN:~0,9%"=="CHANGE_ME" goto :placeholder
if /i "%HOST_TOKEN:~0,5%"=="YOUR_" goto :placeholder
pushd "%~dp0.." || exit /b 1
if not exist ".venv\Scripts\python.exe" (
  echo Missing .venv. See docs\M1_CLOUD_DEPLOY.md 1>&2
  popd
  exit /b 2
)
".venv\Scripts\python.exe" -B -X utf8 -m host.bridge
set "result=%errorlevel%"
popd
exit /b %result%
:missing_relay
echo Missing required host setting: RELAY_URL. Set it in the environment or host\host.env. 1>&2
exit /b 2
:missing_token
echo Missing required host setting: HOST_TOKEN. Set it in the environment or host\host.env. 1>&2
exit /b 2
:placeholder
echo Host startup refused: HOST_TOKEN is still a placeholder. Replace it in the environment or host\host.env. 1>&2
exit /b 2
:read_host_env
for /f "usebackq eol=# tokens=1,* delims==" %%A in ("%~1") do call :maybe_set "%%~A" "%%~B"
exit /b 0
:maybe_set
for /f "tokens=1" %%K in ("%~1") do set "key=%%K"
if /i "%key%"=="RELAY_URL" goto :set_value
if /i "%key%"=="HOST_TOKEN" goto :set_value
if /i "%key%"=="M1_LOOPBACK" goto :set_value
if /i "%key%"=="CATHARNESS_WORKERS_PATH" goto :set_value
exit /b 0
:set_value
if not defined %key% set "%key%=%~2"
exit /b 0
