@echo off
setlocal
pushd "%~dp0" || exit /b 1

set "UV_CACHE_DIR=%CD%\.cache\uv"
uv run --locked --python 3.12 python -X utf8 -m scripts.start_project %*
set "result=%ERRORLEVEL%"

popd
if not "%result%"=="0" if /i not "%~1"=="--check" pause
exit /b %result%
