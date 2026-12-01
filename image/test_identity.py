import hashlib
import sqlite3
import unittest

import identity


class IdentityTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE user (id INTEGER PRIMARY KEY, lower_name TEXT, type INTEGER,
                login_source INTEGER, salt TEXT, passwd_hash_algo TEXT, passwd TEXT,
                must_change_password INTEGER DEFAULT 0, name TEXT,
                is_admin INTEGER DEFAULT 0);
            CREATE TABLE auth_token (user_id INTEGER);
        """)

    def add(self, uid, name, password, source=0, kind=0):
        salt = b"0123456789abcdef"
        hashed = hashlib.pbkdf2_hmac("sha256", password, salt, 50000, 50).hex()
        self.db.execute("INSERT INTO user (id,lower_name,type,login_source,salt,passwd_hash_algo,"
                        "passwd,name) VALUES(?,?,?,?,?,?,?,?)",
                        (uid, name, kind, source, salt.hex(), "pbkdf2$50000$50", hashed, name))
        self.db.commit()

    def test_empty_or_root_intentionally_removed(self):
        self.assertEqual(identity.root_action(self.db), "create")
        self.add(3, "other", b"chosen")
        self.assertEqual(identity.root_action(self.db), "preserve")

    def test_changed_and_external_root_preserved(self):
        for kind, source, password in [(0, 0, b"changed"), (0, 2, identity.LEGACY),
                                       (1, 0, identity.LEGACY), (0, 0, b"")]:
            with self.subTest(kind=kind, source=source):
                self.db.execute("DELETE FROM user")
                self.add(8, "root", password, source, kind)
                self.assertEqual(identity.root_action(self.db), "preserve")

    def test_rotation_updates_only_matching_root_and_tokens(self):
        self.add(8, "root", identity.LEGACY)
        self.add(9, "other", b"untouched")
        original = self.db.execute("SELECT * FROM user WHERE id=9").fetchone()
        self.db.executescript("INSERT INTO auth_token VALUES(8),(9)")
        identity.rotate(self.db, b"replacement")
        self.assertEqual(identity.root_action(self.db), "preserve")
        self.assertEqual(identity.root_action(self.db, b"replacement"), "match")
        self.assertEqual(self.db.execute("SELECT must_change_password FROM user WHERE id=8").fetchone(), (1,))
        self.assertEqual(self.db.execute("SELECT * FROM auth_token").fetchall(), [(9,)])
        self.assertEqual(self.db.execute("SELECT * FROM user WHERE id=9").fetchone(), original)
        with self.assertRaises(ValueError):
            identity.rotate(self.db, b"unexpected second reset")

    def test_only_other_local_admin_with_legacy_password_blocks(self):
        self.add(1, "renamed", identity.LEGACY)
        self.add(2, "admin_with_new_password", b"changed")
        self.add(3, "ldap_admin", identity.LEGACY, source=7)
        self.add(4, "ordinary", identity.LEGACY)
        self.db.execute("UPDATE user SET is_admin=1 WHERE id IN (2,3)")
        identity.check_other_admins(self.db)
        self.db.execute("UPDATE user SET is_admin=1 WHERE id=1")
        before = self.db.execute("SELECT * FROM user ORDER BY id").fetchall()
        with self.assertRaisesRegex(ValueError, "renamed"):
            identity.check_other_admins(self.db)
        self.assertEqual(self.db.execute("SELECT * FROM user ORDER BY id").fetchall(), before)

    def test_invalid_credentials_fail_closed(self):
        for algorithm, stored in [("unknown", "ab"), ("pbkdf2$1", "aa"),
                                  ("pbkdf2$100$50", "not-a-hash")]:
            with self.subTest(algorithm=algorithm), self.assertRaises(ValueError):
                identity.matches(b"dummy", algorithm, "11" * 16, stored)

    def test_token_clear_failure_rolls_back_password_change(self):
        self.add(12, "root", identity.LEGACY)
        self.db.execute("DROP TABLE auth_token")
        with self.assertRaises(sqlite3.Error):
            identity.rotate(self.db, b"pending password")
        self.assertEqual(identity.root_action(self.db), "match")

    def test_scrypt(self):
        salt = bytes.fromhex("aa" * 16)
        stored = hashlib.scrypt(b"example", salt=salt, n=1024, r=8, p=1, dklen=32).hex()
        self.assertTrue(identity.matches(b"example", "scrypt$1024$8$1$32", salt.hex(), stored))

    def test_argon2(self):
        try:
            from argon2.low_level import Type, hash_secret_raw
        except ImportError:
            self.skipTest("argon2 is provided by the runtime image")
        salt = bytes.fromhex("aa" * 16)
        stored = hash_secret_raw(b"example", salt, 2, 8192, 1, 32, Type.ID).hex()
        self.assertTrue(identity.matches(b"example", "argon2$2$8192$1$32", salt.hex(), stored))

    def test_bcrypt(self):
        try:
            import bcrypt
        except ImportError:
            self.skipTest("bcrypt is provided by the runtime image")
        stored = bcrypt.hashpw(b"example", bcrypt.gensalt(rounds=4)).decode()
        self.assertTrue(identity.matches(b"example", "bcrypt$4", "", stored))

    def test_original_ten_byte_salt_and_empty_algorithm(self):
        salt = "1234567890"
        hashed = hashlib.pbkdf2_hmac("sha256", b"example", salt.encode(), 10000, 50)
        self.assertTrue(identity.matches(b"example", "", salt, hashed.hex()))


if __name__ == "__main__":
    unittest.main()
