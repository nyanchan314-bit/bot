@echo off
cd /d %~dp0
py -m pip install -r requirements.txt
if not exist .env (
  copy .env.example .env
  echo .env created. Paste your DISCORD_TOKEN into .env, save, then run this file again.
  notepad .env
  pause
  exit /b
)
py bot.py
pause
