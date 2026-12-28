#!/usr/bin/env python3
"""Exercise a real store 1.26.2 /data upgrade on a private Docker network.

Usage: python3 tests/upgrade/check.py path/to/1.26.2.lpk [candidate-image]
Omit the candidate image to validate just the baseline fixture.
"""
import argparse
import base64
import hashlib
import hmac
import io
import json
from pathlib import Path
import secrets
import subprocess
import tarfile
import tempfile
import time
import zipfile

# The store mirror 95023a10c025d4d1 records this linux/amd64 manifest
# as its origin_hash. All layers and runtime settings match except mirror
# labels. Public runners can pull this digest without store registry access.
BASE = "docker.gitea.com/gitea@sha256:0b35a8706dd0171866ca4b787b53b272a519fff5ba7520ef4bddbe58121411f9"
START_SHA256 = "3db1ede953da6b0e16e7785075476b8e274a45d57937b0b76d17acbf26f84db1"
DB = "/data/gitea/gitea.db"
URL = "http://127.0.0.1:3000"
BOOTSTRAP = "/data/lazycat-admin/gitea-initial-password"
PREVIOUS_BOOTSTRAP = "/data/lazycat-admin/initial-password"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def docker(*args, stdin=None, quiet=False):
    proc = subprocess.run(["docker", *args], input=stdin, capture_output=True, text=True, timeout=120)
    if proc.returncode and not quiet:
        # Docker arguments may include ephemeral fixture credentials.
        raise RuntimeError(f"Docker {args[0]} failed ({proc.returncode}): {proc.stderr.strip()}")
    return proc


class Fixture:
    def __init__(self):
        self.prefix = "gitea-upgrade-" + secrets.token_hex(6)
        self.service = self.prefix + "-app"
        self.volumes = []
        self.env = {
            "INSTALL_LOCK": "true", "LFS_START_SERVER": "true",
            "USER_UID": "1042", "USER_GID": "1043",
            "DOMAIN": "gitea.example.test", "SSH_DOMAIN": "gitea.example.test",
            "LDAP_HOST": "ldap.example.test", "LDAP_PORT": "389",
            "LDAP_BASE_DN": "dc=example,dc=test",
            "LDAP_BIND_DN": "cn=admin,dc=example,dc=test",
            "LDAP_BIND_PASS": secrets.token_urlsafe(24),
        }

    def volume(self, suffix):
        name = self.prefix + "-" + suffix
        docker("volume", "create", name)
        self.volumes.append(name)
        return name

    def start(self, image, volume, extra_env=None):
        opts = []
        env = {**self.env, **(extra_env or {})}
        for key, value in env.items():
            opts.extend(["-e", f"{key}={value}"])
        docker("run", "-d", "--network", self.prefix, "--name", self.service,
               "-v", volume + ":/data", *opts, image)
        self.wait()

    def wait(self):
        for _ in range(120):
            result = self.exec("curl", "-fsS", "--max-time", "2", URL + "/api/healthz", quiet=True)
            if result.returncode == 0:
                return
            if docker("inspect", "-f", "{{.State.Running}}", self.service).stdout.strip() != "true":
                break
            time.sleep(0.5)
        raise RuntimeError("Local Gitea did not become healthy")

    def stop(self):
        docker("stop", "-t", "20", self.service)
        docker("rm", self.service)

    def exec(self, *args, **kwargs):
        return docker("exec", "-i", self.service, *args, **kwargs)

    def cli(self, *args):
        return self.exec("su-exec", "git", "gitea", "admin", "user", *args).stdout.strip()

    def sql(self, query):
        return self.exec("sqlite3", "-json", "-readonly", DB, query).stdout.strip()

    def sources(self):
        return json.loads(self.sql("SELECT id,name,type,is_active,is_sync_enabled,cfg FROM login_source") or "[]")

    def account(self, name):
        accounts = json.loads(self.sql(
            "SELECT id,name,email,is_admin,is_active,must_change_password,passwd_hash_algo,salt,passwd "
            "FROM user WHERE name IN ('root','fixtureowner')") or "[]")
        for account in accounts:
            if account["name"] == name:
                return account
        raise RuntimeError(f"Missing fixture account {name}")

    def api(self, path, token, data, method="POST"):
        return json.loads(self.exec("curl", "-fsS", "-X", method, "-H", "Authorization: token " + token,
                                    "-H", "Content-Type: application/json", "--data-binary", "@-",
                                    URL + "/api/v1" + path, stdin=json.dumps(data)).stdout)

    def check_git(self, commit, content):
        result = self.exec("sh", "-eu", "-c", '''
            dir=$(mktemp -d)
            trap 'rm -rf "$dir"' EXIT
            git clone -q "$1" "$dir"
            git -C "$dir" rev-parse HEAD
            cat "$dir/fixture.txt"
        ''', "git-check", URL + "/fixtureowner/sample.git")
        require(result.stdout == commit + "\n" + content, "Git revision or content changed")

    def check_root_url(self, expected_url, repo=None):
        raw = self.exec("python3", "-c", '''
import configparser, json
from pathlib import Path
c = configparser.ConfigParser(interpolation=None)
c.read_string("[_root]\\n" + Path("/data/gitea/conf/app.ini").read_text())
print(json.dumps({
    "root_url": c.get("server", "ROOT_URL", fallback=""),
    "lfs_start_server": c.get("server", "LFS_START_SERVER", fallback=""),
    "lfs_allow_pure_ssh": c.get("server", "LFS_ALLOW_PURE_SSH", fallback="false"),
}))
''').stdout.strip()
        server = json.loads(raw)
        require(server["root_url"] == expected_url, f"Unexpected ROOT_URL: {server['root_url']!r}")
        require(server["lfs_start_server"].lower() == "true", f"Unexpected LFS_START_SERVER: {server['lfs_start_server']!r}")
        require(server["lfs_allow_pure_ssh"].lower() != "true", "LFS_ALLOW_PURE_SSH should not be forced to true")
        if repo:
            # Gitea derives HTTP API clone_url from request Host/X-Forwarded-Proto when set;
            # simulate LazyCat's reverse proxy headers and verify the public HTTPS URL.
            host = expected_url.split("://", 1)[1].rstrip("/")
            info = json.loads(self.exec(
                "curl", "-fsS", "-H", "Host: " + host, "-H", "X-Forwarded-Proto: https",
                URL + "/api/v1/repos/" + repo,
            ).stdout)
            expected_clone = expected_url + repo + ".git"
            require(info.get("clone_url") == expected_clone, f"Unexpected clone_url: {info.get('clone_url')!r}")

    def bootstrap(self):
        for path, mode in [(BOOTSTRAP.rsplit("/", 1)[0], "700"), (BOOTSTRAP, "600")]:
            actual = self.exec("stat", "-c", "%u:%g:%a", path).stdout.strip()
            require(actual == "0:0:" + mode, f"Unexpected owner or mode for {path}")
        secret = self.exec("cat", BOOTSTRAP).stdout.strip()
        require(len(secret) >= 20, "Expected a generated bootstrap secret")
        root = self.account("root")
        require(root["is_admin"] and root["is_active"], "Bootstrap account is not an active administrator")
        require(root["must_change_password"] == 1, "Bootstrap credential does not require a password change")
        check_password(root, secret)
        logs = docker("logs", self.service)
        require(secret not in logs.stderr + logs.stdout, "Generated credential appeared in container logs")
        return secret


def check_password(user, plaintext):
    name, iterations, length = user["passwd_hash_algo"].split("$")
    require(name == "pbkdf2", "Unexpected password algorithm in store fixture")
    digest = hashlib.pbkdf2_hmac("sha256", plaintext.encode(), bytes.fromhex(user["salt"]),
                                 int(iterations), int(length)).hex()
    require(hmac.compare_digest(digest, user["passwd"]), "Offline credential verification failed")


def seed(f, old_package, old_volume, tmp):
    with zipfile.ZipFile(old_package) as package:
        with tarfile.open(fileobj=io.BytesIO(package.read("content.tar"))) as content:
            script = content.extractfile("start.sh").read()
    require(hashlib.sha256(script).hexdigest() == START_SHA256, "Unexpected store setup script")
    f.start(BASE, old_volume)
    version = json.loads(f.exec("curl", "-fsS", URL + "/api/v1/version").stdout)["version"]
    require(version == "1.26.2", "Store baseline version mismatch")
    start = Path(tmp) / "start.sh"
    start.write_bytes(script)
    start.chmod(0o755)
    docker("cp", str(start), f.service + ":/start.sh")
    f.exec("/usr/bin/entrypoint", "/start.sh")
    root = f.account("root")
    require(root["is_active"] and root["is_admin"], "Missing old bootstrap account")
    sources = f.sources()
    require(len(sources) == 1 and sources[0]["name"] == "ldap", "Missing old LDAP source")
    password = secrets.token_urlsafe(32)
    f.cli("create", "--username", "fixtureowner", "--password", password, "--must-change-password=false",
          "--email", "fixtureowner@example.test")
    owner = f.account("fixtureowner")
    check_password(owner, password)
    token = f.cli("generate-access-token", "--username", "fixtureowner", "--raw", "--scopes", "write:repository,write:user")
    repo = f.api("/user/repos", token, {"name": "sample", "private": False, "auto_init": True})
    content = "persistent fixture " + secrets.token_hex(16) + "\n"
    added = f.api("/repos/fixtureowner/sample/contents/fixture.txt", token, {
        "content": base64.b64encode(content.encode()).decode(), "message": "Upgrade fixture",
    })
    commit = added["commit"]["sha"]
    f.check_git(commit, content)
    require(repo["owner"]["id"] == owner["id"], "Unexpected repository owner")
    print("PASS 1.26.2 store baseline, admin, LDAP source, synthetic account, HTTP clone and content", flush=True)
    return root, owner, sources, commit, content


def run(old_package, candidate):
    f = Fixture()
    if candidate:
        candidate = docker("image", "inspect", "--format", "{{.Id}}", candidate).stdout.strip()
        print(f"Candidate image {candidate}", flush=True)
    docker("network", "create", "--internal", f.prefix)
    try:
        base_volume = f.volume("store")
        with tempfile.TemporaryDirectory() as tmp:
            root, owner, sources, commit, content = seed(f, old_package, base_volume, tmp)
        f.stop()
        if not candidate:
            return

        changed_volume = f.volume("changed")
        # Snapshot the complete data directory only after a graceful server shutdown.
        docker("run", "--rm", "--network", "none", "--entrypoint", "cp", "-v", base_volume + ":/old:ro",
               "-v", changed_volume + ":/data", BASE, "-a", "/old/.", "/data/")
        f.start(BASE, changed_volume)
        changed_password = secrets.token_urlsafe(32)
        f.cli("change-password", "--username", "root", "--password", changed_password, "--must-change-password=false")
        changed = f.account("root")
        check_password(changed, changed_password)
        f.stop()

        generated = []
        for kind, volume in [("operator-changed", changed_volume), ("legacy", base_volume), ("fresh", f.volume("fresh")),
                             ("fresh-local", f.volume("fresh-local"))]:
            if kind == "fresh-local":
                f.env.update({key: "" for key in f.env if key.startswith("LDAP_")})
            expected_root_url = "https://gitea.example.test/"
            f.start(candidate, volume, extra_env={"GITEA__server__ROOT_URL": expected_root_url})
            if kind == "operator-changed":
                version = json.loads(f.exec("curl", "-fsS", URL + "/api/v1/version").stdout)["version"]
                print(f"Upgraded Gitea reports {version}", flush=True)
            for startup in ("start", "restart"):
                if startup == "restart":
                    if kind == "fresh-local":
                        # Reproduce the credential filename left by adapter 28.4.1.
                        f.exec("mv", BOOTSTRAP, PREVIOUS_BOOTSTRAP)
                    docker("restart", f.service)
                    f.wait()
                now = f.account("root")
                current_sources = f.sources()
                expected_sources = [] if kind == "fresh-local" else ["ldap"]
                require([src["name"] for src in current_sources] == expected_sources,
                        "Unexpected LDAP authentication sources")
                f.check_root_url(expected_root_url, repo="fixtureowner/sample" if kind in ("operator-changed", "legacy") else None)
                if kind in ("operator-changed", "legacy"):
                    require(now["id"] == root["id"] and now["email"] == root["email"], "Admin identity changed")
                    require(f.account("fixtureowner") == owner, "Synthetic user or credential changed")
                    require(current_sources == sources, "Existing LDAP source identity or configuration changed")
                    f.check_git(commit, content)
                if kind == "operator-changed":
                    require(now == changed, "Existing user-managed credential changed")
                    check_password(now, changed_password)
                    require(f.exec("test", "!", "-e", BOOTSTRAP).returncode == 0,
                            "Unexpected generated bootstrap credential")
                else:
                    if kind == "legacy":
                        require(now["passwd"] != root["passwd"], "Legacy password hash was retained")
                    secret = f.bootstrap()
                    if startup == "start":
                        require(secret not in generated, "Credential reused between installations")
                        generated.append(secret)
                        initial = now
                    else:
                        require(secret == generated[-1] and now == initial, "Restart replaced bootstrap credentials")
                f.exec("test", "!", "-e", PREVIOUS_BOOTSTRAP)
                print(f"PASS {kind} {startup}", flush=True)
            if kind == "fresh-local":
                new_password = secrets.token_urlsafe(32)
                f.cli("change-password", "--username", "root", "--password", new_password, "--must-change-password=false")
                check_password(f.account("root"), new_password)
                f.exec("rm", BOOTSTRAP)
                docker("restart", f.service)
                f.wait()
                f.exec("test", "!", "-e", BOOTSTRAP)
                f.exec("test", "!", "-e", PREVIOUS_BOOTSTRAP)
                check_password(f.account("root"), new_password)
                print("PASS changed admin password and removed bootstrap file survive restart", flush=True)
            f.stop()
    finally:
        docker("rm", "-f", f.service, quiet=True)
        for name in f.volumes:
            docker("volume", "rm", name)
        docker("network", "rm", f.prefix)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("old_package", type=Path)
    parser.add_argument("candidate", nargs="?")
    args = parser.parse_args()
    run(args.old_package, args.candidate)
