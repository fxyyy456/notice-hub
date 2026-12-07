' Silently stop only the noticehub service belonging to this installation directory.
Option Explicit
Dim sh, fso, dir, cmd
Set fso = CreateObject("Scripting.FileSystemObject")
dir = fso.GetParentFolderName(WScript.ScriptFullName)
cmd = "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File """ & dir & "\stop.ps1"""
Set sh = CreateObject("WScript.Shell")
sh.Run cmd, 0, False
