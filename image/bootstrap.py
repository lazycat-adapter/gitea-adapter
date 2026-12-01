"""Complete provisioning and credential repair before starting either listener."""
import configparser
import fcntl
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import stat
import subprocess
import sys
import tempfile

LIB = Path(__file__).parent
DATA = Path("/data")
PRIVATE = DATA / "lazycat-admin"
CONFIG = DATA / "gitea/conf/app.ini"
DB = DATA / "gitea/gitea.db"
PASSWORD = PRIVATE / "gitea-initial-password"
PENDING = PRIVATE / "creating-root"


def run(*args, **kwargs):
    # Never include argv in a failure message. The upstream LDAP CLI takes the
    # bind credential as an argument and runs only during offline provisioning.
    result = subprocess.run(args, **kwargs)
    if result.returncode:
        raise RuntimeError(f"{Path(args[0]).name} failed (exit {result.returncode})")
    return result


def as_git(*args, **kwargs):
    return run("su-exec", "git", *args, **kwargs)


def identity(action, password=None):
    return as_git("python3", "-I", str(LIB / "identity.py"), action,
                  stdout=subprocess.PIPE, input=password).stdout.strip()


def check_config():
    # Ask Gitea's own parser to project the effective settings. Other config
    # fields can include credentials and never enter this process or its logs.
    with tempfile.TemporaryDirectory() as tmp:
        git = pwd.getpwnam("git")
        os.chown(tmp, git.pw_uid, git.pw_gid)
        path = Path(tmp) / "db.ini"
        as_git("gitea", "config", "edit-ini", "--config", str(CONFIG),
               "--config-keep-keys", str(LIB / "checked-config.ini"), "--out", str(path))
        conf = configparser.ConfigParser(interpolation=None)
        conf.read(path)
    if (conf.get("database", "DB_TYPE", fallback="") != "sqlite3"
            or conf.get("database", "PATH", fallback="") != str(DB)
            or not conf.getboolean("security", "INSTALL_LOCK", fallback=False)):
        raise ValueError("requires locked installation using SQLite at /data/gitea/gitea.db")


def create_private_dir():
    # A 0700 child can still be renamed by the owner/writers of its parent.
    # Normalize only the mount root. Upstream manages /data/git and /data/gitea.
    info = DATA.stat()
    git = pwd.getpwnam("git")
    if git.pw_uid == 0:
        raise ValueError("git must have a non-root UID")
    mode = stat.S_IMODE(info.st_mode) & ~0o022
    if info.st_gid != git.pw_gid:
        # When assigning a different group, keep at most the read access that
        # other users already had. Traversal is required for git-owned children.
        mode = (mode & ~0o070) | ((mode & 0o004) << 3)
    mode |= 0o010
    if info.st_uid != 0 or info.st_gid != git.pw_gid:
        os.chown(DATA, 0, git.pw_gid)
    if stat.S_IMODE(DATA.stat().st_mode) != mode:
        os.chmod(DATA, mode)
    PRIVATE.mkdir(mode=0o700, exist_ok=True)
    info = PRIVATE.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != 0
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise ValueError("unsafe ownership or permissions on /data/lazycat-admin")


def persist(path, contents):
    with tempfile.NamedTemporaryFile(dir=PRIVATE, delete=False) as tmp:
        tmp.write(contents)
        tmp.flush()
        os.fsync(tmp.fileno())
    os.replace(tmp.name, path)
    sync_directory(PRIVATE)


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def finish_create():
    # Gitea writes the random password before inserting the user. The journal
    # is root-only and opened with O_DSYNC, so a restart can finish publication.
    with PENDING.open("rb") as journal:
        generated = re.search(rb"^generated random password is '(.{40})'\r?$",
                              journal.read(), re.MULTILINE)
    if not generated or identity("verify", generated[1]) != b"match":
        raise RuntimeError("could not verify the newly created root account")
    persist(PASSWORD, generated[1] + b"\n")
    PENDING.unlink()
    sync_directory(PRIVATE)


def prepare_volume():
    initializing = PRIVATE / "initializing"
    for path in (CONFIG.parent.parent, CONFIG.parent, CONFIG, DB, DATA / "git", DATA / "ssh"):
        if path.is_symlink():
            raise ValueError("unsupported symlink in managed Gitea paths")
    if initializing.exists():
        return
    if DB.exists():
        if not CONFIG.is_file() or not DB.is_file() or not DB.stat().st_size:
            raise ValueError("incomplete existing Gitea configuration or database")
        return
    # The upstream entrypoint creates these directories even for an empty mount.
    # A config, repository, key, or legacy marker without its database indicates
    # a partial restore. Do not turn that into a new installation.
    expected = {DATA / name for name in
                ("gitea", "gitea/conf", "gitea/log", "git", "ssh", "lost+found")}
    for directory, subdirs, files in os.walk(DATA):
        if Path(directory) == PRIVATE:
            if subdirs or files:
                raise ValueError("existing bootstrap state without Gitea database")
            continue
        for name in subdirs + files:
            path = Path(directory) / name
            if path != PRIVATE and path not in expected:
                raise ValueError("existing Gitea data without database; restore before startup")
    persist(initializing, b"")


def setup_root(action):
    # Versions through 28.4.1 published the same credential under a shorter name.
    previous = PRIVATE / "initial-password"
    if previous.exists():
        if PASSWORD.exists():
            raise ValueError("both initial password files exist in /data/lazycat-admin")
        previous.rename(PASSWORD)
        sync_directory(PRIVATE)

    if action == "create":
        fd = os.open(PENDING, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW
                     | os.O_DSYNC, 0o600)
        with os.fdopen(fd, "wb") as journal:
            sync_directory(PRIVATE)
            as_git("gitea", "admin", "user", "create", "--username", "root",
                   "--email", f"root@{os.environ['DOMAIN']}", "--admin",
                   "--random-password", "--random-password-length", "40",
                   "--must-change-password=true", stdout=journal)
        finish_create()
    elif PENDING.exists():
        finish_create()
    elif action == "match":
        credential = secrets.token_urlsafe(32).encode()
        persist(PASSWORD, credential + b"\n")
        identity("rotate", credential)
        if identity("verify", credential) != b"match":
            raise RuntimeError("could not verify the rotated root credential")


def setup_ldap(present):
    done = PRIVATE / "ldap-provisioned"
    if done.exists():
        return
    if not present:
        keys = ("LDAP_HOST", "LDAP_PORT", "LDAP_BASE_DN", "LDAP_BIND_DN", "LDAP_BIND_PASS")
        if not any(os.environ.get(key) for key in keys):
            # Leave provisioning pending so later starts can pick up a configured directory.
            print("LazyCat LDAP is not configured; using Gitea local authentication.", flush=True)
            return
        if any(not os.environ.get(key) for key in keys):
            raise ValueError("incomplete LazyCat LDAP environment")
        env = os.environ
        as_git("gitea", "admin", "auth", "add-ldap", "--name", "ldap",
               "--security-protocol", "unencrypted", "--host", env["LDAP_HOST"],
               "--port", env["LDAP_PORT"], "--user-search-base", env["LDAP_BASE_DN"],
               "--bind-dn", env["LDAP_BIND_DN"], "--bind-password", env["LDAP_BIND_PASS"],
               "--user-filter", "(&(objectClass=person)(|(uid=%[1]s)(mail=%[1]s)))",
               "--email-attribute", "mail", "--synchronize-users")
    persist(done, b"")


def main():
    if (os.environ.get("USER") != "git" or os.environ.get("GITEA_CUSTOM") != "/data/gitea"
            or os.environ.get("GITEA_WORK_DIR", "/data/gitea") != "/data/gitea"
            or os.environ.get("CONF_ARG")):
        raise ValueError("unsupported Gitea user or configuration path")
    lock = os.open(DATA, os.O_RDONLY | os.O_DIRECTORY)
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    # Keep the data-volume lock for the lifetime of PID 1.
    os.set_inheritable(lock, True)
    create_private_dir()
    prepare_volume()
    setup_env = os.environ.copy()
    if not CONFIG.exists() and not setup_env.get("SECRET_KEY"):
        # Upstream retains a historical fallback when no key is configured.
        # Only fresh installations can select a new key without losing data.
        setup_env["SECRET_KEY"] = secrets.token_urlsafe(48)
    run("bash", "-e", str(LIB / "upstream-setup"), env=setup_env)
    check_config()
    as_git("gitea", "migrate")
    status = json.loads(identity("status"))
    setup_root(status["root"])
    setup_ldap(status["ldap"])
    (PRIVATE / "initializing").unlink(missing_ok=True)
    sync_directory(PRIVATE)
    os.environ.pop("LDAP_BIND_PASS", None)
    print("Gitea database and authentication setup complete", flush=True)
    os.execvp("/usr/bin/s6-svscan", ["/usr/bin/s6-svscan", "/etc/s6"])


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError, OSError, KeyError, configparser.Error) as error:
        sys.exit(f"Gitea bootstrap stopped: {error}")
