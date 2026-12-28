@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Carte ESP32
set PYTHONUTF8=1

if not exist carte_esp32.py (
  echo Le fichier carte_esp32.py manque : extraire tout le zip dans un dossier.
  pause
  goto :eof
)

rem --- installe uv s'il manque
where uv >nul 2>nul
if errorlevel 1 (
  if not exist "%USERPROFILE%\.local\bin\uv.exe" (
    echo Installation de uv...
    powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
  )
)
set "PATH=%USERPROFILE%\.local\bin;%PATH%"

:menu
echo.
echo  1 = Identifier la carte (lecture seule)
echo  2 = Sauvegarder l'ancien programme (lecture seule, plusieurs minutes)
echo  3 = Installer le programme Nexergy (efface la carte)
echo  4 = Regler le Wi-Fi et l'adresse de l'onduleur
echo  5 = Etat de la carte
echo  6 = Remettre l'ancien programme
echo  0 = Quitter
set CHOIX=
set /p CHOIX=Votre choix : 
if "%CHOIX%"=="1" uv run carte_esp32.py identifier
if "%CHOIX%"=="2" uv run carte_esp32.py sauvegarder
if "%CHOIX%"=="3" uv run carte_esp32.py installer
if "%CHOIX%"=="4" uv run carte_esp32.py configurer
if "%CHOIX%"=="5" uv run carte_esp32.py etat
if "%CHOIX%"=="6" uv run carte_esp32.py restaurer
if "%CHOIX%"=="0" goto :eof
goto menu
