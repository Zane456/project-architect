"""Imported by every test file; does nothing outside Windows. There a test that
needs a symlink is skipped when the account may not make one."""
import os
import unittest

if os.name == "nt":
    _symlink = os.symlink

    def symlink(*args, **kw):
        try:
            _symlink(*args, **kw)
        except OSError as e:
            if e.winerror == 1314:
                raise unittest.SkipTest("this Windows account may not make symlinks")
            raise
    os.symlink = symlink
    os.getuid = lambda: 501             # for the launchd tests; nothing real is called
