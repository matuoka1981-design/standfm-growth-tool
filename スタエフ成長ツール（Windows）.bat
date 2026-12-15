@echo off
chcp 65001 > nul
rem ダブルクリックで「スタエフ成長ツール」の画面を開く（Windows 用）
cd /d "%~dp0"

set PY=
where py > nul 2>&1 && set PY=py -3
if "%PY%"=="" (
  where python > nul 2>&1 && set PY=python
)
if "%PY%"=="" (
  echo.
  echo 【準備がいります】Python が入っていません。
  echo https://www.python.org/downloads/ から Python を入れてください。
  echo 入れるとき、最初の画面の「Add python.exe to PATH」にチェックを入れてください。
  echo 入れ終わったら、もう一度このファイルをダブルクリックしてください。
  echo.
  pause
  exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
  echo はじめての準備をしています（数分かかります）...
  %PY% -m venv .venv
  if errorlevel 1 goto fail
  ".venv\Scripts\python.exe" -m pip install -q --upgrade pip
  ".venv\Scripts\python.exe" -m pip install -q -r requirements.txt
  if errorlevel 1 goto fail
  ".venv\Scripts\python.exe" -m playwright install chromium
  if errorlevel 1 goto fail
)

".venv\Scripts\python.exe" -c "import anthropic" > nul 2>&1
if errorlevel 1 ".venv\Scripts\python.exe" -m pip install -q "anthropic>=0.120,<1"

".venv\Scripts\python.exe" app.py
pause
exit /b 0

:fail
echo.
echo 【失敗】準備がうまくいきませんでした。この画面を写真に撮って、くれた人に見せてください。
pause
exit /b 1
