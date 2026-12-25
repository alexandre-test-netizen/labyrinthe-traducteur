@echo off
chcp 65001 >nul

if not exist "fonts\Trocchi-Regular.ttf" (
    echo ERREUR : fonts\Trocchi-Regular.ttf est manquant.
    pause
    exit /b 1
)

echo === Installation des dependances ===
python -m pip install --upgrade pip
pip install -r requirements.txt pyinstaller

echo === Creation de l'application Windows ===
pyinstaller --noconfirm --clean --onedir --windowed ^
  --name "LabyrintheTraducteur" ^
  --add-data "fonts;fonts" ^
  --collect-all customtkinter ^
  --collect-all argostranslate ^
  --collect-data faster_whisper ^
  --collect-binaries ctranslate2 ^
  --collect-binaries onnxruntime ^
  --collect-binaries av ^
  --collect-all certifi ^
  --hidden-import sentencepiece ^
  --hidden-import PIL.ImageFont ^
  app.py

echo.
echo === Termine ! ===
echo Executable : dist\LabyrintheTraducteur\LabyrintheTraducteur.exe
echo Copiez ffmpeg.exe dans dist\LabyrintheTraducteur\ si non present dans le PATH.
pause
