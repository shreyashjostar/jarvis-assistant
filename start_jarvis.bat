@echo off
timeout /t 20 /nobreak
cd /d C:\jarvis
call venv\Scripts\activate
python chatbot.py
pause