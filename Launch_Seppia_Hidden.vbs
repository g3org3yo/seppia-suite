' Launch_Seppia_Hidden.vbs — double-click this for a zero-window Seppia Suite start.
' Runs Start_Seppia_Launcher.bat fully hidden (window style 0) and does not wait
' for it to finish, so no cmd/PowerShell window ever appears. The bat spawns
' server.py detached via spawn_server.py and exits immediately.
Option Explicit
Dim sh, fso, scriptDir, batPath
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
batPath = scriptDir & "\Start_Seppia_Launcher.bat"
sh.Run """" & batPath & """", 0, False