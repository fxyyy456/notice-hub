' Silently start noticehub and open the web page. No console window, no popup.
' Errors are written to logs\launcher.log.
Option Explicit
Dim sh, fso, dir, cmd
Set fso = CreateObject("Scripting.FileSystemObject")
dir = fso.GetParentFolderName(WScript.ScriptFullName)
cmd = "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File """ & dir & "\start.ps1"""
Set sh = CreateObject("WScript.Shell")
sh.Run cmd, 0, False
