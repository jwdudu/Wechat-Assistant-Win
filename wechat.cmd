@echo off
setlocal
if not exist "%~dp0.venv\Scripts\python.exe" (
    echo Python environment missing. See README.md. 1>&2
    exit /b 1
)
"%~dp0.venv\Scripts\python.exe" -B "%~dp0wechat_chat_assistant.py" %*
exit /b %errorlevel%
