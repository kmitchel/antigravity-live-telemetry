@echo off
title Antigravity Live Telemetry
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0launch.ps1" %*
