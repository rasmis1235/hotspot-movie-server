@echo off
setlocal
title Hotspot Movie Server

REM ================= SETTINGS =================
REM Movie folder. Leave empty to use the folder this .bat file is in.
REM You can also drag and drop a folder onto this .bat file.
set "MOVIE_FOLDER="
set "PORT=8000"
REM Name shown in VLC "Local Network". Leave empty for "Movies on <computer>".
set "SERVER_NAME="
REM Turn on Windows Mobile Hotspot automatically (1 = yes, 0 = no)
set "AUTO_HOTSPOT=1"
REM Hotspot WiFi band: auto (5 GHz when close, 2.4 GHz when far), 2.4, 5, or off
set "BAND=auto"
REM ============================================

if not "%~1"=="" set "MOVIE_FOLDER=%~1"
if "%MOVIE_FOLDER%"=="" set "MOVIE_FOLDER=%~dp0"
if "%MOVIE_FOLDER:~-1%"=="\" set "MOVIE_FOLDER=%MOVIE_FOLDER:~0,-1%"

REM ---- Find Python ----
set "PY="
where python >nul 2>&1 && set "PY=python"
if not defined PY where py >nul 2>&1 && set "PY=py -3"
if not defined PY (
  echo Python 3 is not installed.
  echo Install it from https://www.python.org/downloads/  ^(tick "Add python.exe to PATH"^)
  echo or run:  winget install Python.Python.3.12
  pause
  exit /b 1
)

REM ---- Mobile Hotspot ----
if "%AUTO_HOTSPOT%"=="1" (
  echo Turning on Mobile Hotspot...
  powershell.exe -NoProfile -ExecutionPolicy Bypass -Command ^
   "try {" ^
   " Add-Type -AssemblyName System.Runtime.WindowsRuntime;" ^
   " $m = ([System.WindowsRuntimeSystemExtensions].GetMethods() | ? { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0];" ^
   " $p = [Windows.Networking.Connectivity.NetworkInformation,Windows.Networking.Connectivity,ContentType=WindowsRuntime]::GetInternetConnectionProfile();" ^
   " if (-not $p) { $p = [Windows.Networking.Connectivity.NetworkInformation]::GetConnectionProfiles() | Select-Object -First 1 };" ^
   " $t = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager,Windows.Networking.NetworkOperators,ContentType=WindowsRuntime]::CreateFromConnectionProfile($p);" ^
   " if ($t.TetheringOperationalState -eq 1) { Write-Host '  Hotspot already ON.' }" ^
   " else { $task = $m.MakeGenericMethod([Windows.Networking.NetworkOperators.NetworkOperatorTetheringOperationResult]).Invoke($null, @($t.StartTetheringAsync())); $task.Wait(-1) | Out-Null; Write-Host ('  Hotspot: ' + $task.Result.Status) }" ^
   " $c = $t.GetCurrentAccessPointConfiguration(); Write-Host ('  WiFi name: ' + $c.Ssid); Write-Host ('  Password : ' + $c.Passphrase)" ^
   "} catch { Write-Host '  Could not turn on hotspot automatically. Turn it on in Settings > Network > Mobile hotspot.' }"
)

REM ---- Firewall: allow the web server port and DLNA discovery (asks for admin once) ----
set "NEED_FW=0"
netsh advfirewall firewall show rule name=HotspotMovieServer-TCP%PORT% >nul 2>&1 || set "NEED_FW=1"
netsh advfirewall firewall show rule name=HotspotMovieServer-UDP1900 >nul 2>&1 || set "NEED_FW=1"
if "%NEED_FW%"=="1" (
  echo.
  echo Adding firewall rules - click YES on the admin prompt...
  powershell.exe -NoProfile -Command "Start-Process cmd -Verb RunAs -Wait -WindowStyle Hidden -ArgumentList '/c netsh advfirewall firewall delete rule name=HotspotMovieServer-TCP%PORT% & netsh advfirewall firewall add rule name=HotspotMovieServer-TCP%PORT% dir=in action=allow protocol=TCP localport=%PORT% profile=any & netsh advfirewall firewall delete rule name=HotspotMovieServer-UDP1900 & netsh advfirewall firewall add rule name=HotspotMovieServer-UDP1900 dir=in action=allow protocol=UDP localport=1900 profile=any'"
)

timeout /t 2 /nobreak >nul
echo.
if "%SERVER_NAME%"=="" (
  %PY% "%~dp0movie_server.py" "%MOVIE_FOLDER%" --port %PORT% --band %BAND%
) else (
  %PY% "%~dp0movie_server.py" "%MOVIE_FOLDER%" --port %PORT% --band %BAND% --name "%SERVER_NAME%"
)
pause
