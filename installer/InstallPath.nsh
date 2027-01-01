; Normalize a local absolute path without requiring its directory to exist.
!ifndef SAM_INSTALL_PATH_INCLUDED
!define SAM_INSTALL_PATH_INCLUDED
!include "LogicLib.nsh"
!define /math SAM_INSTALL_PATH_TRUNCATED_LENGTH ${NSIS_MAX_STRLEN} - 1

; Push input; Call [un.]NormalizeInstallPath; Pop output.
; Failure returns an empty string and sets the error flag. The caller keeps the
; original input until success. All temporary registers and the stack are saved.
!macro SAM_DEFINE_NORMALIZE_INSTALL_PATH PREFIX
Function ${PREFIX}NormalizeInstallPath
  Exch $0
  Push $1
  Push $2
  Push $3
  ClearErrors
  StrLen $2 $0
  ${If} $2 < 3
  ${OrIf} $2 >= ${SAM_INSTALL_PATH_TRUNCATED_LENGTH}
    Goto normalize_path_failed
  ${EndIf}
  ; Check before Win32 expands relative paths against the installer's cwd.
  ; The PowerShell safety check still requires the drive character to be a letter.
  StrCpy $1 $0 1 1
  StrCmp $1 ":" 0 normalize_path_failed
  StrCpy $1 $0 1 2
  StrCmp $1 "\" normalize_path_scan_start
  StrCmp $1 "/" 0 normalize_path_failed
  normalize_path_scan_start:
  StrCpy $2 0
  normalize_path_scan:
    StrCpy $1 $0 1 $2
    StrCmp $1 "" normalize_path_call
    StrCmp $1 '$\"' normalize_path_failed
    IntOp $2 $2 + 1
    Goto normalize_path_scan
  normalize_path_call:
  ; NSIS GetFullPathName clears nonexistent paths. The Win32 API does not.
  System::Call 'kernel32::GetFullPathNameW(w r0, i ${NSIS_MAX_STRLEN}, w .r1, p 0) i .r2'
  StrCmp $2 "error" normalize_path_failed
  ${If} $2 == 0
  ${OrIf} $2 >= ${NSIS_MAX_STRLEN}
    Goto normalize_path_failed
  ${EndIf}
  normalize_path_trim:
    StrLen $2 $1
    ${If} $2 <= 3
      Goto normalize_path_succeeded
    ${EndIf}
    StrCpy $3 $1 1 -1
    StrCmp $3 "\" normalize_path_trim_one
    StrCmp $3 "/" 0 normalize_path_succeeded
    normalize_path_trim_one:
      StrCpy $1 $1 -1
      Goto normalize_path_trim
  normalize_path_succeeded:
  StrCpy $0 $1
  ClearErrors
  Goto normalize_path_done
  normalize_path_failed:
  StrCpy $0 ""
  SetErrors
  normalize_path_done:
  Pop $3
  Pop $2
  Pop $1
  Exch $0
FunctionEnd
!macroend

; Used outside page callbacks, where an invalid path must stop initialization.
; VARIABLE must not be $R0; that register is saved while the result is checked.
!macro SAM_NORMALIZE_INSTALL_PATH PREFIX VARIABLE
  Push $R0
  Push "${VARIABLE}"
  Call ${PREFIX}NormalizeInstallPath
  Pop $R0
  ${If} ${Errors}
    Pop $R0
    MessageBox MB_OK|MB_ICONSTOP "路径转换失败，已停止操作。请输入完整的本地绝对路径。$\r$\n路径：${VARIABLE}" /SD IDOK
    SetErrorLevel 23
    Abort
  ${EndIf}
  StrCpy ${VARIABLE} $R0
  Pop $R0
!macroend
!endif
