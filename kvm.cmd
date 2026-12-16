@echo off
setlocal
set "ROOT=%~dp0"
if exist "%ROOT%.venv\Scripts\hidkvm.exe" (
    "%ROOT%.venv\Scripts\hidkvm.exe" %*
) else (
    uv run --project "%ROOT%" hidkvm %*
)
exit /b %ERRORLEVEL%
