import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import bootstrap


@unittest.skipUnless(os.getuid() == 0, "exercise container ownership as root")
class VolumeOwnershipTests(unittest.TestCase):
    def test_private_and_shared_volume_modes(self):
        for mode, gid, expected in [(0o700, 1234, 0o710), (0o777, 1234, 0o755),
                                    (0o750, 2222, 0o710)]:
            with self.subTest(mode=mode, gid=gid), TemporaryDirectory() as tmp:
                data = Path(tmp)
                os.chown(data, 1234, gid)
                os.chmod(data, mode)
                git = SimpleNamespace(pw_uid=1234, pw_gid=1234)
                with patch.object(bootstrap, "DATA", data), \
                     patch.object(bootstrap, "PRIVATE", data / "lazycat-admin"), \
                     patch.object(bootstrap.pwd, "getpwnam", return_value=git):
                    bootstrap.create_private_dir()
                info = data.stat()
                self.assertEqual((info.st_uid, info.st_gid, info.st_mode & 0o777),
                                 (0, 1234, expected))
                self.assertEqual((data / "lazycat-admin").stat().st_mode & 0o777, 0o700)


class LdapProvisioningTests(unittest.TestCase):
    def test_empty_environment_can_be_configured_on_later_start(self):
        env = dict.fromkeys(("LDAP_HOST", "LDAP_PORT", "LDAP_BASE_DN", "LDAP_BIND_DN", "LDAP_BIND_PASS"), "")
        with TemporaryDirectory() as tmp, patch.object(bootstrap, "PRIVATE", Path(tmp)), \
             patch.dict(os.environ, env, clear=True), patch.object(bootstrap, "as_git") as cli:
            bootstrap.setup_ldap(False)
            cli.assert_not_called()
            marker = Path(tmp) / "ldap-provisioned"
            self.assertFalse(marker.exists())
            os.environ["LDAP_HOST"] = "ldap.test"
            with self.assertRaisesRegex(ValueError, "incomplete LazyCat LDAP"):
                bootstrap.setup_ldap(False)
            self.assertFalse(marker.exists())
            os.environ.update(LDAP_PORT="389", LDAP_BASE_DN="dc=test", LDAP_BIND_DN="cn=reader,dc=test",
                              LDAP_BIND_PASS="fixture")
            bootstrap.setup_ldap(False)
            self.assertTrue(marker.exists())
            bootstrap.setup_ldap(True)
            cli.assert_called_once()


class InitialPasswordPathTests(unittest.TestCase):
    def test_new_filename(self):
        self.assertEqual(str(bootstrap.PASSWORD), "/data/lazycat-admin/gitea-initial-password")
