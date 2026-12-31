"""Process-owned desktop isolation for legacy DLLs that can show modal errors.

No input desktop is switched, no user window is driven, and no ACL/settings are
changed. The resource exists only while an owned native child uses it.
"""
import ctypes as ct
from ctypes import wintypes as wt
import subprocess
import uuid
import os

from .foundation import BridgeError


class PrivateDesktop:
    def __init__(self,*,mfc_windows:bool=False):
        if os.name != 'nt':
            raise BridgeError('PRIVATE_DESKTOP_FAILED: a Windows private desktop is required')
        self.user=ct.WinDLL('user32',use_last_error=True)
        self.user.CreateDesktopW.argtypes=[wt.LPCWSTR,wt.LPCWSTR,ct.c_void_p,wt.DWORD,wt.DWORD,ct.c_void_p]
        self.user.CreateDesktopW.restype=wt.HANDLE
        self.user.CloseDesktop.argtypes=[wt.HANDLE]
        self.user.CloseDesktop.restype=wt.BOOL
        self.name='MapGISAgent_'+uuid.uuid4().hex
        # MFC's thread-scoped CBT callback needs HOOKCONTROL on this newly
        # created private desktop. Default native operations keep their mask.
        # Neither mask grants desktop switching, journaling or ACL changes.
        self.access=0xC7|(0x08 if mfc_windows else 0)
        self.handle=self.user.CreateDesktopW(self.name,None,None,0,self.access,None)
        if not self.handle:
            raise BridgeError(f'PRIVATE_DESKTOP_FAILED: PRIVATE_DESKTOP_CREATE Windows error {ct.get_last_error()}')
        try:
            self.startupinfo = subprocess.STARTUPINFO()
            self.startupinfo.dwFlags = subprocess.STARTF_USESHOWWINDOW | 0x80  # No startup cursor feedback.
            self.startupinfo.wShowWindow = 0
            # The child opens this desktop by name before loading any DLL. The
            # owning context must span at least its ready/host acknowledgement.
            self.environment = dict(os.environ, MAPGIS_AGENT_DESKTOP=self.name)
        except BaseException:
            self.close()
            raise

    def __enter__(self):return self

    def close(self):
        if self.handle:
            if not self.user.CloseDesktop(self.handle):
                raise BridgeError(f'PRIVATE_DESKTOP_CLOSE: Windows error {ct.get_last_error()}')
            self.handle=None

    def __exit__(self,*exc):self.close()
