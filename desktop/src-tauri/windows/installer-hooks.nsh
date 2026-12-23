!macro NSIS_HOOK_POSTINSTALL
  ; Notify Explorer that the executable and shortcuts now carry a new icon,
  ; then rebuild the per-user icon cache so taskbar and Explorer entries refresh.
  System::Call 'shell32::SHChangeNotify(i 0x08000000, i 0x1000, i 0, i 0)'
  ; The installer is a 32-bit process, so use Sysnative to reach 64-bit
  ; ie4uinit.exe instead of the redirected SysWOW64 directory.
  ${If} ${FileExists} "$WINDIR\Sysnative\ie4uinit.exe"
    nsExec::Exec '"$WINDIR\Sysnative\ie4uinit.exe" -show'
    Pop $0
  ${Else}
    nsExec::Exec '"$SYSDIR\ie4uinit.exe" -show'
    Pop $0
  ${EndIf}
!macroend

!macro NSIS_HOOK_POSTUNINSTALL
  System::Call 'shell32::SHChangeNotify(i 0x08000000, i 0x1000, i 0, i 0)'
!macroend
