@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "SZ=%ProgramFiles%\7-Zip"
if not exist "%SZ%\7z.exe" winget install -e --id 7zip.7zip
if not exist "%SZ%\7z.dll" (echo 7-Zip est introuvable : installez-le depuis https://www.7-zip.org & goto erreur)
py -c "import compression.zstd" || goto erreur
py -m pip install pyinstaller pystray pillow || goto erreur
py -m PyInstaller --noconfirm --onedir --windowed --distpath build\sortie --version-file version_info.txt --name SequoiaGuard --icon sequoiaguard.ico --add-data "sequoiaguard.ico;." --add-data "sequoiaguard.png;." --add-data "sequoiaguard_rouge.ico;." --add-data "sequoiaguard_rouge.png;." --add-binary "%SZ%\7z.exe;." --add-binary "%SZ%\7z.dll;." --add-data "%SZ%\License.txt;7zip" --hidden-import pystray._win32 --hidden-import compression.zstd SequoiaGuard.pyw || goto erreur
set "APP=dist\SequoiaGuard"
if exist "%APP%\_internal" rmdir /s /q "%APP%\_internal"
if exist "%APP%\_internal" (echo Fermez SequoiaGuard puis relancez ce script. & goto erreur)
robocopy "build\sortie\SequoiaGuard" "%APP%" /E /R:1 /W:1 >nul
if errorlevel 8 goto erreur
rem dossier des traductions, visible a cote de l'executable
robocopy "Langage" "%APP%\Langage" /E >nul
if errorlevel 8 goto erreur
rem reprend une fois les réglages et les listes de l'ancien fichier unique
if exist "dist\config" if not exist "%APP%\config" robocopy "dist\config" "%APP%\config" /E >nul
if exist "dist\Listes de tâches" if not exist "%APP%\Listes de tâches" robocopy "dist\Listes de tâches" "%APP%\Listes de tâches" /E >nul
echo Terminé : %APP%\SequoiaGuard.exe
pause
exit /b
:erreur
echo ECHEC : voyez le message ci-dessus. Python 3.14 ou plus récent est nécessaire.
pause
