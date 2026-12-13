@echo off
rem Compile le gestionnaire de miniatures .dstl (DistillatThumbs.dll, x64).
rem Necessite Visual Studio Build Tools avec le composant C++ (MSVC x64).
rem La DLL produite (bin\) est conservee dans le depot : ce script n'est a
rem relancer que si DistillatThumbs.cpp change. Rien d'autre a modifier :
rem Distillat detecte au lancement que la DLL livree differe de celle
rem installee et la remplace (voir ARCHITECTURE.md).

setlocal
set DLL_NAME=DistillatThumbs
set SCRIPT_DIR=%~dp0
set OBJ_DIR=%TEMP%\distillat_thumbs_build

set VSWHERE=%ProgramFiles(x86)%\Microsoft Visual Studio\Installer\vswhere.exe
if not exist "%VSWHERE%" (
    echo vswhere.exe introuvable : Visual Studio Build Tools n'est pas installe.
    exit /b 1
)
for /f "usebackq tokens=*" %%i in (`"%VSWHERE%" -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath`) do set VS_PATH=%%i
if not defined VS_PATH (
    echo Composant C++ MSVC x64 introuvable dans Visual Studio Build Tools.
    exit /b 1
)

call "%VS_PATH%\VC\Auxiliary\Build\vcvars64.bat" >nul 2>&1 || exit /b 1

if not exist "%OBJ_DIR%" mkdir "%OBJ_DIR%"
if not exist "%SCRIPT_DIR%bin" mkdir "%SCRIPT_DIR%bin"

cl /nologo /O2 /MT /W4 /EHsc /DUNICODE /D_UNICODE /LD ^
    "%SCRIPT_DIR%DistillatThumbs.cpp" ^
    /Fo"%OBJ_DIR%\\" ^
    /link /DEF:"%SCRIPT_DIR%DistillatThumbs.def" ^
    /OUT:"%SCRIPT_DIR%bin\%DLL_NAME%.dll" ^
    /IMPLIB:"%OBJ_DIR%\%DLL_NAME%.lib" ^
    ole32.lib windowscodecs.lib crypt32.lib gdi32.lib uuid.lib || exit /b 1

echo.
echo DLL compilee : %SCRIPT_DIR%bin\%DLL_NAME%.dll
endlocal
