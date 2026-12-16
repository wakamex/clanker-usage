"""Generic credentials in Windows Credential Manager, stored as Go's go-keyring stores them.

go-keyring names a credential `service:user`, keeps the user name in its UserName field, persists it
for the local machine and holds the secret as raw bytes, so a value written here reads back in the
program that owns it. On other systems there are no credentials to read.
"""

import ctypes
import os

GENERIC = 1
PERSIST_LOCAL_MACHINE = 2
ERROR_NOT_FOUND = 1168
# A logon without a credential store, such as a key-authenticated SSH session, gets this instead.
ERROR_NO_SUCH_LOGON_SESSION = 1312
AVAILABLE = os.name == "nt"

if AVAILABLE:
    from ctypes import wintypes

    class CREDENTIAL(ctypes.Structure):
        _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD), ("TargetName", wintypes.LPWSTR),
                    ("Comment", wintypes.LPWSTR), ("LastWritten", wintypes.FILETIME),
                    ("CredentialBlobSize", wintypes.DWORD), ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
                    ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD), ("Attributes", ctypes.c_void_p),
                    ("TargetAlias", wintypes.LPWSTR), ("UserName", wintypes.LPWSTR)]

    _advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    _advapi.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.POINTER(CREDENTIAL))]
    _advapi.CredReadW.restype = wintypes.BOOL
    _advapi.CredWriteW.argtypes = [ctypes.POINTER(CREDENTIAL), wintypes.DWORD]
    _advapi.CredWriteW.restype = wintypes.BOOL
    _advapi.CredFree.argtypes = [ctypes.c_void_p]
    _advapi.CredFree.restype = None


def read(target):
    """The user name and secret of the generic credential `target`, or None when there is none.

    A logon session with no credential store has no credentials, so it reads as None too.
    """
    if not AVAILABLE:
        return None
    found = ctypes.POINTER(CREDENTIAL)()
    if not _advapi.CredReadW(target, GENERIC, 0, ctypes.byref(found)):
        error = ctypes.get_last_error()
        if error in (ERROR_NOT_FOUND, ERROR_NO_SUCH_LOGON_SESSION):
            return None
        raise OSError(f"Windows could not read the credential {target}: {ctypes.FormatError(error)}")
    try:
        credential = found.contents
        return credential.UserName, bytes(credential.CredentialBlob[:credential.CredentialBlobSize])
    finally:
        _advapi.CredFree(found)


def write(target, user, secret):
    """Create or replace the generic credential `target`."""
    if not AVAILABLE:
        raise OSError("Windows Credential Manager is only on Windows")
    blob = (ctypes.c_ubyte * len(secret)).from_buffer_copy(secret)
    credential = CREDENTIAL(Type=GENERIC, TargetName=target, UserName=user, Persist=PERSIST_LOCAL_MACHINE,
                            CredentialBlobSize=len(secret), CredentialBlob=blob)
    if not _advapi.CredWriteW(ctypes.byref(credential), 0):
        raise OSError(f"Windows could not save the credential {target}: {ctypes.FormatError(ctypes.get_last_error())}")
