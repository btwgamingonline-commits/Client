"""Check out the pinned private build inputs using its read-only Actions secret."""

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
from urllib.error import URLError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, url):
        raise URLError("Unexpected redirect from the GitHub contents API")


def install_sdk_header(project, credentials):
    lock = json.loads((project / "ci/win64-sdk-lock.json").read_text(encoding="utf-8"))
    repository, revision, path = (lock[key] for key in ("repository", "revision", "path"))
    relative = PurePosixPath(path)
    if (not re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", repository)
            or not re.fullmatch(r"[a-f0-9]{40}", revision)
            or relative.is_absolute() or ".." in relative.parts or relative.name != "key_fragments.hpp"
            or not 1 <= lock["size"] < 1024 * 1024):
        raise ValueError("Invalid source lock for the container SDK")
    request = Request(f"https://api.github.com/repos/{repository}/contents/{quote(path, safe='/')}?ref={revision}",
        headers={"Authorization": f"Bearer {credentials}", "Accept": "application/vnd.github+json",
            "User-Agent": "BTW-Win64-Client"})
    try:
        with build_opener(NoRedirect()).open(request, timeout=60) as response:
            metadata = json.loads(response.read(2 * 1024 * 1024))
    except URLError:
        raise RuntimeError("The Actions secret cannot read the pinned Android SDK revision") from None
    data = base64.b64decode("".join(metadata["content"].split()), validate=True)
    digest = hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()
    if metadata["sha"] != lock["sha"] or digest != lock["sha"] or len(data) != lock["size"]:
        raise ValueError("The private SDK header does not match the pinned revision")
    target = project / "engine/openmw052/container-sdk/src/key_fragments.hpp"
    with target.open("xb") as stream:
        stream.write(data)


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
    install_sdk_header(project, credentials)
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
