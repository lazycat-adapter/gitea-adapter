"""Inspect the managed SQLite database as the git user, before Gitea starts."""
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import sys

# Public legacy package bootstrap password, used only to recognize its stored hash.
LEGACY = b"temppwd"
DATABASE = "file:/data/gitea/gitea.db?mode=rw"


def matches(password, algorithm, salt, stored):
    """Mirror Gitea modules/auth/password/hash for stored hash specifications."""
    if not stored:
        return False
    name, *parameters = (algorithm or "pbkdf2").split("$")
    defaults = {
        "pbkdf2": (10000, 50),
        "scrypt": (65536, 16, 2, 50),
        "argon2": (2, 65536, 8, 50),
        "bcrypt": (10,),
    }
    if name not in defaults:
        raise ValueError("unsupported root password hash algorithm")
    values = tuple(map(int, parameters)) if parameters else defaults[name]
    if len(values) != len(defaults[name]) or min(values) <= 0:
        raise ValueError("invalid root password hash parameters")
    if name == "bcrypt":
        import bcrypt
        return bcrypt.checkpw(password, stored.encode())

    salt = salt.encode() if len(salt.encode()) == 10 else bytes.fromhex(salt)
    if not re.fullmatch(r"[0-9a-f]+", stored) or len(stored) != 2 * values[-1]:
        raise ValueError("invalid root password hash")
    if name == "pbkdf2":
        digest = hashlib.pbkdf2_hmac("sha256", password, salt, *values)
    elif name == "scrypt":
        n, r, p, length = values
        digest = hashlib.scrypt(password, salt=salt, n=n, r=r, p=p, dklen=length,
                                maxmem=2**31 - 1)
    else:
        from argon2.low_level import Type, hash_secret_raw
        digest = hash_secret_raw(password, salt, *values, Type.ID)
    return hmac.compare_digest(digest.hex(), stored)


def root_action(db, password=LEGACY):
    row = db.execute(
        'SELECT id, type, login_source, passwd_hash_algo, salt, passwd FROM "user" '
        "WHERE lower_name = 'root'"
    ).fetchone()
    if row is None:
        if not db.execute('SELECT 1 FROM "user" WHERE id > 0 LIMIT 1').fetchone():
            return "create"
        return "preserve"
    uid, user_type, source, algorithm, salt, stored = row
    if user_type == 0 and source == 0 and matches(password, algorithm, salt, stored):
        return "match"
    return "preserve"


def check_other_admins(db):
    # The historical root account can be renamed. Do not infer ownership or
    # change any other user. Require an operator to reset any exposed admin.
    for name, algorithm, salt, stored in db.execute(
        'SELECT name, passwd_hash_algo, salt, passwd FROM "user" '
        "WHERE id > 0 AND is_admin = 1 AND type = 0 AND login_source = 0 "
        "AND lower_name != 'root' AND passwd != ''"
    ):
        if matches(LEGACY, algorithm, salt, stored):
            raise ValueError("local administrator " + json.dumps(name) +
                             " still uses the old package password; stop Gitea and "
                             "run gitea admin user change-password for this account")


def rotate(db, password):
    # Match and update under the same write lock. Only this user's remember-me
    # tokens are cleared, as in Gitea services/user.UpdateAuth.
    with db:
        db.execute("BEGIN IMMEDIATE")
        if root_action(db) != "match":
            raise ValueError("root credentials changed during bootstrap")
        salt = secrets.token_bytes(16)
        # Current Gitea readers understand this upstream pbkdf2_hi specification.
        digest = hashlib.pbkdf2_hmac("sha256", password, salt, 320000, 50)
        db.execute('UPDATE "user" SET passwd=?, salt=?, passwd_hash_algo=?, '
                   "must_change_password=1 WHERE lower_name='root'",
                   (digest.hex(), salt.hex(), "pbkdf2$320000$50"))
        db.execute('DELETE FROM auth_token WHERE user_id = '
                   '(SELECT id FROM "user" WHERE lower_name=?)', ("root",))


def main():
    with sqlite3.connect(DATABASE, uri=True) as db:
        if sys.argv[1] == "status":
            check_other_admins(db)
            ldap = db.execute("SELECT 1 FROM login_source WHERE type IN (2, 5) LIMIT 1").fetchone()
            print(json.dumps({"root": root_action(db), "ldap": bool(ldap)}))
        elif sys.argv[1] == "verify":
            print(root_action(db, sys.stdin.buffer.read()))
        elif sys.argv[1] == "rotate":
            rotate(db, sys.stdin.buffer.read())
        else:
            raise ValueError("unknown operation")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, sqlite3.Error) as error:
        sys.exit(f"Gitea identity check stopped: {error}")
