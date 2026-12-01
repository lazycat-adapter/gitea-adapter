"""Test the exact upstream Gitea image plus our migration before staging it."""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
OLD_LPK = "https://dl.lazycatmicroserver.com/appstore/lpks/pkgs/cloud.lazycat.app.gitea/cloud.lazycat.app.gitea-v1.26.2.lpk"
OLD_SHA = "fc69a2aeb0ed7527e02e1b8d39b290a51e3899d74bab2fb97940390937cc1ce3"


def output(*args):
    return subprocess.check_output(args, text=True).strip()


def run(*args):
    subprocess.run(args, check=True)


def write_receipt(staging, image_id, ref, revision, version, app_version):
    # --provenance=false and --load produce one runnable manifest. Refuse any
    # unexpected index and compare the remote object to the tested daemon ID.
    metadata = json.loads(output("docker", "buildx", "imagetools", "inspect",
                                 "--format", "{{json .Manifest}}", staging))
    digest = metadata["digest"]
    if not DIGEST.fullmatch(digest) or "manifests" in metadata:
        raise SystemExit("Expected a single-platform staged image manifest")
    manifest = json.loads(output("docker", "buildx", "imagetools", "inspect", "--raw",
                                 staging + "@" + digest))
    config_id = manifest["config"]["digest"]
    if not DIGEST.fullmatch(config_id) or image_id not in (digest, config_id):
        raise SystemExit("Staged image differs from the tested image")
    # A first GHCR push creates a private package. Use an empty Docker config
    # to verify the exact digest is readable by the store before starting copy.
    with TemporaryDirectory() as anonymous_config:
        print(f"Checking anonymous pull of {staging}@{digest}", flush=True)
        for attempt in range(31):
            try:
                probe = subprocess.run(
                    ["docker", "--config", anonymous_config, "manifest", "inspect", staging + "@" + digest],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=20,
                )
                if probe.returncode == 0 and json.loads(probe.stdout).get("config", {}).get("digest") == config_id:
                    print("Verified anonymous GHCR manifest and tested image config digest", flush=True)
                    break
            except subprocess.TimeoutExpired:
                pass
            if attempt == 30:
                raise SystemExit("GHCR digest is not anonymously readable. Check package visibility and retry.")
            if attempt == 0:
                print("Waiting for public visibility on the gitea-adapter container package", flush=True)
            time.sleep(10)
    receipt = {
        "staging": staging, "digest": digest, "image_id": config_id,
        "source_revision": revision, "source_ref": ref, "source_version": version,
        "application_version": app_version,
    }
    destination = ROOT / ".lazycat-action/gitea-verification.json"
    destination.parent.mkdir(exist_ok=True)
    with NamedTemporaryFile("w", dir=destination.parent, delete=False) as stream:
        json.dump(receipt, stream)
        stream.write("\n")
    os.replace(stream.name, destination)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify-only", action="store_true", help="test the release without staging it")
    args = parser.parse_args()
    os.chdir(ROOT)
    version = os.environ["LAZYCAT_SOURCE_VERSION"]
    ref = os.environ["LAZYCAT_SOURCE_REF"]
    revision = os.environ["LAZYCAT_SOURCE_REVISION"]
    if (not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version) or ref != "refs/tags/v" + version
            or output("git", "-C", os.environ["LAZYCAT_SOURCE_DIR"], "rev-parse", "HEAD") != revision
            or os.environ.get("LAZYCAT_TARGET_PLATFORM", "linux/amd64") != "linux/amd64"):
        raise SystemExit("Invalid stable source tag, checkout, target or staging image")

    if not args.verify_only:
        fingerprint = os.environ["LAZYCAT_BUILD_FINGERPRINT"]
        staging = os.environ["LAZYCAT_OUTPUT_IMAGE"]
        if not DIGEST.fullmatch(fingerprint) or staging != f"ghcr.io/lazycat-adapter/gitea-adapter:build-{fingerprint[7:19]}":
            raise SystemExit("Unexpected staging image for this build fingerprint")

    # The version tag follows the Git release. Pin the retrieved image by digest,
    # and check its executable too, before adding the LazyCat startup code.
    base = "docker.gitea.com/gitea:" + version
    run("docker", "pull", "--platform", "linux/amd64", base)
    digests = json.loads(output("docker", "image", "inspect", "--format", "{{json .RepoDigests}}", base))
    pinned = next(item for item in digests if item.startswith("docker.gitea.com/gitea@"))
    candidate = "gitea-adapter:" + uuid4().hex
    run("docker", "buildx", "build", "--builder", "default", "--load", "--provenance=false",
        "--platform", "linux/amd64", "--build-arg", "SOURCE_IMAGE=" + pinned,
        "--label", "org.opencontainers.image.source=https://github.com/lazycat-adapter/gitea-adapter",
        "--label", "org.opencontainers.image.version=" + version, "-t", candidate, "image")
    image_id = output("docker", "image", "inspect", "--format", "{{.Id}}", candidate)
    actual = output("docker", "run", "--rm", "--network", "none", "--entrypoint",
                    "/usr/local/bin/gitea", image_id, "--version").split()
    if len(actual) < 3 or actual[0].lower() != "gitea" or actual[2] != version:
        raise SystemExit("Gitea executable differs from the selected release")
    run("docker", "run", "--rm", "--network", "none", "--entrypoint", "python3",
        "-v", str(ROOT / "image") + ":/qa:ro", image_id, "-B", "-m", "unittest",
        "discover", "-s", "/qa", "-p", "test_*.py")
    run("bash", "tests/ui/check-templates.sh", image_id)
    run("node", "--test", "tests/ui/injects.test.cjs")
    run("npm", "ci", "--prefix", "tests/ui", "--ignore-scripts", "--no-audit", "--no-fund")
    chrome = shutil.which("google-chrome") or shutil.which("chromium")
    if not chrome:
        raise SystemExit("Browser verification requires Chrome or Chromium")
    subprocess.run(["node", "tests/ui/browser.cjs"], check=True,
                   env={**os.environ, "CHROME": chrome, "GITEA_UI_IMAGE": image_id})
    with TemporaryDirectory() as directory:
        old = Path(directory) / "store.lpk"
        run("curl", "--fail", "--location", "--retry", "3", "--max-time", "180", "-o", old, OLD_LPK)
        if hashlib.sha256(old.read_bytes()).hexdigest() != OLD_SHA:
            raise SystemExit("Store baseline package differs from the audited archive")
        run("python3", "-B", "tests/upgrade/check.py", str(old), image_id)
    if args.verify_only:
        print(f"Verified {ref} on linux/amd64, candidate {candidate}, ID {image_id}", flush=True)
        return
    run("docker", "tag", image_id, staging)
    run("docker", "push", staging)
    write_receipt(staging, image_id, ref, revision, version, os.environ["LAZYCAT_APPLICATION_VERSION"])


if __name__ == "__main__":
    main()
