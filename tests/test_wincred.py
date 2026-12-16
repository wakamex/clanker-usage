import ctypes
import os
import unittest

from clanker_usage import wincred


class WincredTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "other systems")
    def test_other_systems_have_no_credentials(self):
        self.assertIsNone(wincred.read("gemini:antigravity-unified"))
        with self.assertRaisesRegex(OSError, "only on Windows"):
            wincred.write("gemini:antigravity-unified", "antigravity-unified", b"{}")

    @unittest.skipUnless(os.name == "nt", "Windows Credential Manager")
    def test_a_written_credential_reads_back(self):
        delete = ctypes.WinDLL("advapi32", use_last_error=True).CredDeleteW
        delete.argtypes = [ctypes.c_wchar_p, ctypes.c_ulong, ctypes.c_ulong]
        delete.restype = ctypes.c_int
        target = "clanker-usage-test:round-trip"
        wincred.write(target, "round-trip", b'{"token": {}}')
        try:
            self.assertEqual(wincred.read(target), ("round-trip", b'{"token": {}}'))
            wincred.write(target, "round-trip", b"{}")
            self.assertEqual(wincred.read(target), ("round-trip", b"{}"))
        finally:
            if not delete(target, wincred.GENERIC, 0):
                raise ctypes.WinError(ctypes.get_last_error())
        self.assertIsNone(wincred.read(target))
