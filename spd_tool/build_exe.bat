@echo off
chcp 65001 >nul
echo === בונה SPD_Flash_Tool.exe ===
where python >nul 2>nul
if errorlevel 1 (
  echo Python לא מותקן. הורד מ-python.org וסמן Add to PATH.
  pause
  exit /b 1
)
python -m pip install --upgrade pyinstaller
python -m PyInstaller --onefile --noconsole --name SPD_Flash_Tool spd_flash_tool.py
if exist dist\SPD_Flash_Tool.exe (
  echo.
  echo הצלחה: dist\SPD_Flash_Tool.exe
) else (
  echo הבנייה נכשלה.
)
pause
