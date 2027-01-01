; -*- coding: utf-8 -*-
Unicode true
!include "MUI2.nsh"
!include "LogicLib.nsh"
!include "nsDialogs.nsh"
!include "x64.nsh"
!include "InstallPath.nsh"
!ifndef PAYLOAD
  !error "PAYLOAD is required"
!endif
!ifndef VERSION
  !define VERSION "1.0.0"
!endif
!ifndef OUTPUT
  !error "OUTPUT is required"
!endif
!define MUI_ICON "${PAYLOAD}\_internal\assets\icons\speaking-audio-maker.ico"
!define MUI_UNICON "${PAYLOAD}\_internal\assets\icons\speaking-audio-maker.ico"
!define APP_EXE "SpeakingAudioMakerApp.exe"
!define UNINSTALL_EXE "UninstallSpeakingAudioMaker.exe"
!define APP_ICON "$INSTDIR\_internal\assets\icons\speaking-audio-maker.ico"
Name "口语随身听制作器"
OutFile "${OUTPUT}"
InstallDir "$LOCALAPPDATA\Programs\SpeakingAudioMaker"
RequestExecutionLevel user
SetCompressor /SOLID lzma
ShowInstDetails show
ShowUninstDetails show
!define UNINSTALL_KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\SpeakingAudioMaker"
!define MUI_ABORTWARNING
!define MUI_CUSTOMFUNCTION_ABORT RollbackUpdate
!define MUI_FINISHPAGE_RUN "$INSTDIR\${APP_EXE}"
!define MUI_FINISHPAGE_RUN_TEXT "打开口语随身听制作器"
!define MUI_FINISHPAGE_RUN_FUNCTION LaunchApplication
!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_LICENSE "..\LICENSE"
!define MUI_DIRECTORYPAGE_TEXT_TOP "选择一个空文件夹安装程序。项目、缓存和录音单独保存在本机用户数据目录。覆盖更新沿用已安装的位置；更换位置请先卸载并保留数据，再重新安装。"
!define MUI_PAGE_CUSTOMFUNCTION_LEAVE ValidateInstallDirectory
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
UninstPage custom un.DataOptions un.DataOptionsLeave
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "SimpChinese"
Var DeleteDataCheckbox
Var DeleteData
Var Dialog
Var InstallerMutex
Var UpdateStaged
Var RegisteredInstallDir
Var InstalledExecutable

!insertmacro SAM_DEFINE_NORMALIZE_INSTALL_PATH ""
!insertmacro SAM_DEFINE_NORMALIZE_INSTALL_PATH "un."

Function .onInit
  StrCpy $UpdateStaged 0
  System::Call 'kernel32::CreateMutexW(p 0, i 0, w "Local\SpeakingAudioMaker-Installer") p .r0 ?e'
  Pop $1
  StrCpy $InstallerMutex $0
  ${If} $1 == 183
    MessageBox MB_OK|MB_ICONSTOP "另一个安装或卸载过程正在运行，请完成后再继续。" /SD IDOK
    SetErrorLevel 23
    Abort
  ${EndIf}
  SetShellVarContext current
  SetRegView 64
  ReadRegStr $RegisteredInstallDir HKCU "${UNINSTALL_KEY}" "InstallLocation"
  ${If} $RegisteredInstallDir != ""
    !insertmacro SAM_NORMALIZE_INSTALL_PATH "" $RegisteredInstallDir
    IfFileExists "$RegisteredInstallDir\install-files.json" existing_install 0
    IfFileExists "$RegisteredInstallDir\.sam-update-backup\state.json" existing_install 0
    IfFileExists "$RegisteredInstallDir\${APP_EXE}" existing_install 0
    IfFileExists "$RegisteredInstallDir\SpeakingAudioMaker.exe" existing_install no_existing_install
    existing_install:
      StrCpy $INSTDIR $RegisteredInstallDir
      Goto install_location_ready
    no_existing_install:
      StrCpy $RegisteredInstallDir ""
    install_location_ready:
  ${EndIf}
  ${IfNot} ${RunningX64}
    MessageBox MB_OK|MB_ICONSTOP "本软件需要 64 位 Windows（Windows 10 / 11）。" /SD IDOK
    SetErrorLevel 23
    Abort
  ${EndIf}
  InitPluginsDir
  SetOutPath "$PLUGINSDIR"
  File "EnsureWebView2.ps1"
  File "RemoveOwnedFiles.ps1"
  File /oname=next-install-files.json "${PAYLOAD}\install-files.json"
FunctionEnd

Function ValidateInstallDirectory
  Push $0
  Push $1
  Push $2
  Push $3
  Push "$INSTDIR"
  Call NormalizeInstallPath
  Pop $2
  IfErrors validate_path_failed
  StrCpy $INSTDIR $2
  ${If} $RegisteredInstallDir != ""
  ${AndIf} $INSTDIR != $RegisteredInstallDir
    MessageBox MB_OK|MB_ICONSTOP "检测到已安装的版本位于：$RegisteredInstallDir。覆盖更新请使用原位置。若需要更换安装位置，请先卸载并保留用户数据，再选择新目录安装。" /SD IDOK
    SetErrorLevel 23
    Goto validate_failed
  ${EndIf}
  nsExec::ExecToStack '"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "$PLUGINSDIR\RemoveOwnedFiles.ps1" -InstallDirectory "$INSTDIR" -Action Validate -NewManifest "$PLUGINSDIR\next-install-files.json"'
  Pop $0
  Pop $1
  ${If} $0 != 0
    ${If} $1 == ""
      StrCpy $1 "无法启动检查程序，或检查程序未提供失败原因。"
    ${EndIf}
    ClearErrors
    GetTempFileName $2 "$TEMP"
    IfErrors validate_log_unavailable
    FileOpen $3 "$2" w
    IfErrors validate_log_unavailable
    FileWriteUTF16LE /BOM $3 "SpeakingAudioMaker installation precheck$\r$\nTarget: "
    FileWriteUTF16LE $3 "$INSTDIR"
    FileWriteUTF16LE $3 "$\r$\nReturn code: $0$\r$\nReason: "
    FileWriteUTF16LE $3 "$1"
    FileWriteUTF16LE $3 "$\r$\nCheck script: $PLUGINSDIR\RemoveOwnedFiles.ps1$\r$\nManifest: $PLUGINSDIR\next-install-files.json$\r$\n"
    FileClose $3
    IfErrors validate_log_unavailable
    Goto validate_log_ready
    validate_log_unavailable:
      StrCpy $2 "无法写入临时日志"
    validate_log_ready:
    StrCpy $3 $1 400
    MessageBox MB_OK|MB_ICONSTOP "安装前检查失败。$\r$\n返回码：$0$\r$\n日志：$2$\r$\n目标：$INSTDIR$\r$\n原因：$3$\r$\n请根据原因处理后重试，检查详情见日志。" /SD IDOK
    SetErrorLevel 23
    Goto validate_failed
  ${EndIf}
  Pop $3
  Pop $2
  Pop $1
  Pop $0
  Return
  validate_path_failed:
  MessageBox MB_OK|MB_ICONSTOP "路径转换失败，已停止安装。请输入完整的本地绝对路径。$\r$\n目标：$INSTDIR" /SD IDOK
  SetErrorLevel 23
  validate_failed:
  Pop $3
  Pop $2
  Pop $1
  Pop $0
  Abort
FunctionEnd

Function RollbackUpdate
  ${If} $UpdateStaged == 1
    nsExec::ExecToStack '"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "$PLUGINSDIR\RemoveOwnedFiles.ps1" -InstallDirectory "$INSTDIR" -Action Rollback'
    Pop $0
    Pop $1
    ${If} $0 == 0
      StrCpy $UpdateStaged 0
    ${Else}
      MessageBox MB_OK|MB_ICONSTOP "恢复旧程序时文件仍被占用。备份保留在安装目录 .sam-update-backup 中，请先关闭占用程序；个人项目未被删除。" /SD IDOK
      SetErrorLevel 23
    ${EndIf}
  ${EndIf}
FunctionEnd

Function .onInstFailed
  Call RollbackUpdate
FunctionEnd

Function LaunchApplication
  ; Installation has finished. Let the newly installed app pass its guard.
  System::Call 'kernel32::CloseHandle(p $InstallerMutex)'
  StrCpy $InstallerMutex 0
  Exec '"$INSTDIR\${APP_EXE}"'
FunctionEnd

Function FindInstalledExecutable
  ; Keep one stable current filename while upgrading older portable/install
  ; versions through their original maintenance entry point.
  StrCpy $InstalledExecutable "$INSTDIR\${APP_EXE}"
  IfFileExists "$InstalledExecutable" executable_found 0
  StrCpy $InstalledExecutable "$INSTDIR\SpeakingAudioMaker.exe"
  IfFileExists "$InstalledExecutable" executable_found 0
  StrCpy $InstalledExecutable ""
  executable_found:
FunctionEnd

Section "安装"
  ; Validate again for silent installs and before executing an existing EXE.
  Call ValidateInstallDirectory
  ; A partial replacement may not be runnable until its old baseline is restored.
  ; Recover checks locks and only rolls back staging/staged transactions.
  nsExec::ExecToStack '"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "$PLUGINSDIR\RemoveOwnedFiles.ps1" -InstallDirectory "$INSTDIR" -Action Recover'
  Pop $0
  Pop $1
  ${If} $0 != 0
    MessageBox MB_OK|MB_ICONSTOP "上次安装的恢复文件仍被占用或无法验证。已停止安装，请关闭占用程序后重试；旧程序备份和个人数据均保留。" /SD IDOK
    SetErrorLevel 23
    Abort
  ${EndIf}
  Call ValidateInstallDirectory
  Call FindInstalledExecutable
  ${If} $InstalledExecutable != ""
    ExecWait '"$InstalledExecutable" --prepare-maintenance' $0
    ${If} $0 != 0
      MessageBox MB_OK|MB_ICONSTOP "软件仍在生成、存在未保存修改或尚未完全退出。请保存修改并完成或取消任务后重新安装；已有录音不会被删除。" /SD IDOK
      SetErrorLevel 23
      Abort
    ${EndIf}
  ${EndIf}
  DetailPrint "检查并准备 Microsoft WebView2 运行组件…"
  nsExec::ExecToStack '"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "$PLUGINSDIR\EnsureWebView2.ps1" -WorkingDirectory "$PLUGINSDIR"'
  Pop $0
  Pop $1
  ${If} $0 != 0
    MessageBox MB_OK|MB_ICONSTOP "无法准备 WebView2 组件。请检查网络后重试安装。未删除个人项目，也不会卸载系统共享组件。" /SD IDOK
    SetErrorLevel 23
    Abort
  ${EndIf}
  nsExec::ExecToStack '"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "$PLUGINSDIR\RemoveOwnedFiles.ps1" -InstallDirectory "$INSTDIR" -Action Stage -NewManifest "$PLUGINSDIR\next-install-files.json" -IncludeUninstaller'
  Pop $0
  Pop $1
  ${If} $0 != 0
    MessageBox MB_OK|MB_ICONSTOP "安装目录被占用或含无法确认的文件，已停止更新。请退出软件后重试。" /SD IDOK
    SetErrorLevel 23
    Abort
  ${EndIf}
  StrCpy $UpdateStaged 1
  SetOutPath "$INSTDIR"
  ClearErrors
  File /r "${PAYLOAD}\*"
  IfErrors install_failed
  WriteUninstaller "$INSTDIR\${UNINSTALL_EXE}"
  IfErrors install_failed
  nsExec::ExecToStack '"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "$PLUGINSDIR\RemoveOwnedFiles.ps1" -InstallDirectory "$INSTDIR" -Action Commit'
  Pop $0
  Pop $1
  ${If} $0 != 0
    Goto install_failed
  ${EndIf}
  StrCpy $UpdateStaged 0
  CreateDirectory "$SMPROGRAMS\口语随身听制作器"
  CreateShortcut "$DESKTOP\口语随身听制作器.lnk" "$INSTDIR\${APP_EXE}" "" "${APP_ICON}" 0
  CreateShortcut "$SMPROGRAMS\口语随身听制作器\口语随身听制作器.lnk" "$INSTDIR\${APP_EXE}" "" "${APP_ICON}" 0
  CreateShortcut "$SMPROGRAMS\口语随身听制作器\卸载.lnk" "$INSTDIR\${UNINSTALL_EXE}" "" "${APP_ICON}" 0
  WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayName" "口语随身听制作器"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayVersion" "${VERSION}"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "Publisher" "口语随身听制作器"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayIcon" "${APP_ICON}"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "UninstallString" '$\"$INSTDIR\${UNINSTALL_EXE}$\"'
  WriteRegDWORD HKCU "${UNINSTALL_KEY}" "NoModify" 1
  WriteRegDWORD HKCU "${UNINSTALL_KEY}" "NoRepair" 1
  ; This only sets our two own shortcut IDs and sends targeted notifications.
  ; The program is already committed; an optional Shell refresh must not roll
  ; back a working installation or clear any user/system icon caches.
  ExecWait '"$INSTDIR\${APP_EXE}" --install-shell-identity' $0
  ${If} $0 != 0
    DetailPrint "软件已安装，图标关联更新未完成（返回码 $0）；程序和用户数据均已保留。"
  ${EndIf}
  Goto install_done
  install_failed:
    Call RollbackUpdate
    MessageBox MB_OK|MB_ICONSTOP "安装未完成，已尝试恢复旧程序。请检查磁盘空间并关闭占用文件的程序后重试。个人项目和外部作品保持原样。" /SD IDOK
    SetErrorLevel 23
    Abort
  install_done:
  SetErrorLevel 0
SectionEnd

Function un.onInit
  System::Call 'kernel32::CreateMutexW(p 0, i 0, w "Local\SpeakingAudioMaker-Installer") p .r0 ?e'
  Pop $1
  StrCpy $InstallerMutex $0
  ${If} $1 == 183
    MessageBox MB_OK|MB_ICONSTOP "另一个安装或卸载过程正在运行，请完成后再继续。" /SD IDOK
    SetErrorLevel 23
    Abort
  ${EndIf}
  SetShellVarContext current
  SetRegView 64
  StrCpy $DeleteData 0
  ReadRegStr $0 HKCU "${UNINSTALL_KEY}" "InstallLocation"
  ${If} $0 == ""
    MessageBox MB_OK|MB_ICONSTOP "找不到本软件的安装记录，未删除任何文件。请先在原目录修复安装后再卸载。" /SD IDOK
    SetErrorLevel 23
    Abort
  ${EndIf}
  !insertmacro SAM_NORMALIZE_INSTALL_PATH "un." $0
  !insertmacro SAM_NORMALIZE_INSTALL_PATH "un." $INSTDIR
  ${If} $INSTDIR != $0
    MessageBox MB_OK|MB_ICONSTOP "卸载程序位置不正确，未删除任何文件。" /SD IDOK
    SetErrorLevel 23
    Abort
  ${EndIf}
FunctionEnd

Function un.DataOptions
  nsDialogs::Create 1018
  Pop $Dialog
  ${NSD_CreateLabel} 0 0 100% 35u "默认仅删除软件，保留项目、缓存和录音，重新安装后可继续使用。下载到其他文件夹的作品始终保留。"
  Pop $0
  ${NSD_CreateCheckbox} 0 42u 100% 30u "同时永久删除本机项目、缓存和录音"
  Pop $DeleteDataCheckbox
  ${NSD_CreateLabel} 0 78u 100% 30u "$LOCALAPPDATA\SpeakingAudioMaker"
  Pop $0
  nsDialogs::Show
FunctionEnd

Function un.DataOptionsLeave
  ${NSD_GetState} $DeleteDataCheckbox $DeleteData
  ${If} $DeleteData == ${BST_CHECKED}
    MessageBox MB_YESNO|MB_ICONEXCLAMATION|MB_DEFBUTTON2 "确定永久删除上述应用数据目录里的全部项目、缓存和录音吗？此操作无法撤销。旧便携版和外部作品不会删除。" /SD IDNO IDYES confirmed
    Abort
    confirmed:
  ${EndIf}
FunctionEnd

Section "Uninstall"
  IfFileExists "$INSTDIR\${APP_EXE}" 0 uninstall_exe_missing
    ExecWait '"$INSTDIR\${APP_EXE}" --prepare-maintenance' $0
    ${If} $0 != 0
      MessageBox MB_OK|MB_ICONSTOP "软件仍在运行或生成中，请先完成或取消任务后再卸载。" /SD IDOK
      SetErrorLevel 23
      Abort
    ${EndIf}
    ${If} $DeleteData == ${BST_CHECKED}
      ExecWait '"$INSTDIR\${APP_EXE}" --cleanup-data --confirm-delete-user-data' $0
      ${If} $0 != 0
        MessageBox MB_OK|MB_ICONSTOP "数据目录仍被占用或包含外部链接。为保护文件，已停止卸载。" /SD IDOK
        SetErrorLevel 23
        Abort
      ${EndIf}
    ${EndIf}
    Goto uninstall_remove_files
  uninstall_exe_missing:
    DetailPrint "未检测到主程序文件，跳过运行检查并继续清理其余程序文件。"
    ${If} $DeleteData == ${BST_CHECKED}
      DetailPrint "未检测到主程序文件，用户数据目录已安全保留在 $LOCALAPPDATA\SpeakingAudioMaker，可手动删除。"
    ${EndIf}
  uninstall_remove_files:
  InitPluginsDir
  SetOutPath "$PLUGINSDIR"
  File "RemoveOwnedFiles.ps1"
  nsExec::ExecToStack '"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "$PLUGINSDIR\RemoveOwnedFiles.ps1" -InstallDirectory "$INSTDIR"'
  Pop $0
  Pop $1
  ${If} $0 != 0
    MessageBox MB_OK|MB_ICONSTOP "无法完整移除程序文件，个人数据未自动删除。请关闭占用程序后重试。" /SD IDOK
    SetErrorLevel 23
    Abort
  ${EndIf}
  Delete "$DESKTOP\口语随身听制作器.lnk"
  Delete "$SMPROGRAMS\口语随身听制作器\口语随身听制作器.lnk"
  Delete "$SMPROGRAMS\口语随身听制作器\卸载.lnk"
  RMDir "$SMPROGRAMS\口语随身听制作器"
  DeleteRegKey HKCU "${UNINSTALL_KEY}"
  Delete "$INSTDIR\${UNINSTALL_EXE}"
  RMDir "$INSTDIR"
  SetErrorLevel 0
SectionEnd
