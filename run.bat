@echo off
cd /d "%~dp0"
.venv\Scripts\streamlit.exe run app/main.py --server.port 8501 --server.headless true --browser.gatherUsageStats false
