"""Check out the pinned private build inputs using its read-only Actions secret."""

import argparse
import base64
import json
import os
from pathlib import Path
import re
import subprocess


def fetch(lock, work):
    repository = lock["repository"]
    snapshot = lock["snapshot"]
    revision = lock["revision"]
    if not re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", repository):
        raise ValueError("Invalid source repository")
    if any(not re.fullmatch(r"[a-f0-9]{40}", value) for value in (snapshot, revision)):
        raise ValueError("Invalid source commit in the build lock")
    credentials = os.environ.get("BTW_SOURCE_READ")
    if not credentials:
        raise RuntimeError("The Actions secret BTW_SOURCE_READ is missing")

    project = work / "project"
    project.mkdir()
    credential_env = os.environ.copy()
    credential_env.pop("BTW_SOURCE_READ", None)
    auth_value = base64.b64encode(("x-access-token:" + credentials).encode("utf-8")).decode("ascii")
    credential_env["GIT_CONFIG_COUNT"] = "1"
    credential_env["GIT_CONFIG_KEY_0"] = "http.https://github.com/.extraheader"
    credential_env["GIT_CONFIG_VALUE_0"] = "Authorization: Basic " + auth_value
    credential_env["GIT_TERMINAL_PROMPT"] = "0"

    subprocess.run(["git", "init", "--quiet", "--object-format=sha1", project], check=True)
    address = f"https://github.com/{repository}.git"
    subprocess.run(["git", "-C", project, "remote", "add", "origin", address], check=True)
    subprocess.run(["git", "-C", project, "config", "remote.origin.promisor", "true"], check=True)
    subprocess.run(["git", "-C", project, "config", "remote.origin.partialclonefilter", "blob:none"], check=True)
    result = subprocess.run(["git", "-C", project, "-c", "credential.helper=", "fetch",
        "--depth", "1", "--filter=blob:none", "--no-tags", "origin", snapshot],
        env=credential_env, capture_output=True)
    if result.returncode:
        raise RuntimeError("GitHub denied the pinned source checkout. Check BTW_SOURCE_READ access")
    paths = subprocess.run(["git", "-C", project, "show", "FETCH_HEAD:ci/win64-source-paths.txt"],
        env=credential_env, capture_output=True, check=True).stdout
    subprocess.run(["git", "-C", project, "sparse-checkout", "set", "--no-cone", "--stdin"],
        env=credential_env, input=paths, capture_output=True, check=True)
    subprocess.run(["git", "-C", project, "checkout", "--quiet", "--detach", "FETCH_HEAD"],
        env=credential_env, capture_output=True, check=True)
    observed = subprocess.check_output(["git", "-C", project, "rev-parse", "HEAD"], text=True).strip()
    if observed != snapshot:
        raise ValueError("The source snapshot did not match the build lock")
    locked_revision = (project / "SOURCE-REVISION.txt").read_text(encoding="utf-8-sig").strip()
    if locked_revision != revision:
        raise ValueError("The client source revision did not match the build lock")
    print("Pinned private client sources verified.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lock", type=Path)
    parser.add_argument("work", type=Path)
    args = parser.parse_args()
    try:
        fetch(json.loads(args.lock.read_text(encoding="utf-8")), args.work)
    except (ValueError, RuntimeError) as error:
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    main()
