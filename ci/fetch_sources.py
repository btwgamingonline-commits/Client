"""Fetch the pinned client and SDK sources with the read-only Actions secret."""

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zipfile import ZipFile


MAX_ARCHIVE = 64 * 1024 * 1024


class StopRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, url):
        return None


def github_request(repo, endpoint, token):
    if not re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", repo):
        raise ValueError("Invalid locked repository name")
    return Request(f"https://api.github.com/repos/{repo}/{endpoint}", headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "BTW-Win64-Client",
    })


def request_json(repo, endpoint, token, name):
    request = github_request(repo, endpoint, token)
    try:
        with build_opener(StopRedirect()).open(request, timeout=60) as response:
            return json.loads(response.read(2 * 1024 * 1024))
    except HTTPError as error:
        raise RuntimeError(f"GitHub could not read {name} (HTTP {error.code})") from None
    except URLError:
        raise RuntimeError(f"GitHub could not connect to read {name}") from None


def read_sdk_header(lock, token):
    repo, revision, path = (lock[key] for key in ("repository", "revision", "path"))
    relative = PurePosixPath(path)
    if (not re.fullmatch(r"[a-f0-9]{40}", revision)
            or relative.is_absolute() or ".." in relative.parts or relative.name != "key_fragments.hpp"
            or not 1 <= lock["size"] < 1024 * 1024):
        raise ValueError("Invalid source lock for the container SDK")
    metadata = request_json(repo, f"contents/{quote(path, safe='/')}?ref={revision}",
        token, "the private Android container SDK")
    data = base64.b64decode("".join(metadata["content"].split()), validate=True)
    digest = hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()
    if metadata["sha"] != lock["sha"] or digest != lock["sha"] or len(data) != lock["size"]:
        raise ValueError("The Android SDK header does not match the pinned revision")
    return data


def write_archive(response, target):
    size = 0
    with target.open("xb") as stream:
        while block := response.read(1024 * 1024):
            size += len(block)
            if size > MAX_ARCHIVE:
                raise ValueError("The downloaded source archive exceeds the selected input size")
            stream.write(block)


def download_archive(repo, snapshot, token, target):
    opener = build_opener(StopRedirect())
    try:
        with opener.open(github_request(repo, f"zipball/{snapshot}", token), timeout=70) as response:
            write_archive(response, target)
            return
    except HTTPError as error:
        if error.code not in (301, 302, 303, 307, 308):
            raise RuntimeError(f"GitHub denied the locked source archive (HTTP {error.code})") from None
        location = error.headers.get("Location", "")
    except URLError:
        raise RuntimeError("GitHub source archive connection failed") from None
    url = urlsplit(location)
    if url.scheme != "https" or url.netloc != "codeload.github.com":
        raise RuntimeError("Unexpected source archive download host")
    try:
        with opener.open(Request(location, headers={"User-Agent": "BTW-Win64-Client"}), timeout=70) as response:
            write_archive(response, target)
    except URLError:
        raise RuntimeError("The pinned GitHub source archive could not be downloaded") from None


def unpack_source(archive_path, destination):
    destination.mkdir()
    seen = set()
    with ZipFile(archive_path) as archive:
        entries = archive.infolist()
        if sum(entry.file_size for entry in entries) > 512 * 1024 * 1024:
            raise ValueError("The source archive exceeds its unpacking limit")
        roots = {PurePosixPath(entry.filename).parts[0] for entry in entries if entry.filename}
        if len(roots) != 1:
            raise ValueError("Expected one top-level directory in the source archive")
        for entry in entries:
            if entry.is_dir():
                continue
            path = PurePosixPath(entry.filename)
            relative = PurePosixPath(*path.parts[1:])
            if (path.is_absolute() or ".." in path.parts or path.as_posix() != entry.filename
                    or not relative.parts or ":" in entry.filename or "\\" in entry.filename
                    or relative.as_posix().casefold() in seen or stat.S_ISLNK(entry.external_attr >> 16)):
                raise ValueError("Unexpected entry in the source archive")
            seen.add(relative.as_posix().casefold())
            output = destination / relative
            output.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(entry) as source, output.open("xb") as target:
                shutil.copyfileobj(source, target)


def fetch(lock, work):
    repo, snapshot, revision = (lock[key] for key in ("repository", "snapshot", "revision"))
    if any(not re.fullmatch(r"[a-f0-9]{40}", value) for value in (snapshot, revision)):
        raise ValueError("Invalid source revision in the build lock")
    token = os.environ.get("BTW_SOURCE_READ", "").strip()
    if not token:
        raise RuntimeError("The Actions secret BTW_SOURCE_READ is missing")
    metadata = request_json(repo, f"git/commits/{snapshot}", token, "the private Btwcore.dll source commit")
    if metadata["sha"] != snapshot:
        raise ValueError("GitHub returned an unexpected source snapshot")
    print("Private Btwcore.dll revision accessible.")
    sdk = request_json(repo, f"contents/ci/win64-sdk-lock.json?ref={snapshot}",
        token, "the private SDK lock")
    sdk_data = json.loads(base64.b64decode(sdk["content"]))
    sdk_header = read_sdk_header(sdk_data, token)
    print("Private Android SDK revision accessible.")
    file = work / "source.zip"
    download_archive(repo, snapshot, token, file)
    project = work / "project"
    unpack_source(file, project)
    file.unlink()
    if (project / "SOURCE-REVISION.txt").read_text(encoding="utf-8-sig").strip() != revision:
        raise ValueError("The checked-out client source revision did not match the build lock")
    target = project / "engine/openmw052/container-sdk/src/key_fragments.hpp"
    with target.open("xb") as stream:
        stream.write(sdk_header)
    print("Pinned private client sources verified.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lock", type=Path)
    parser.add_argument("work", type=Path)
    args = parser.parse_args()
    try:
        fetch(json.loads(args.lock.read_text(encoding="utf-8")), args.work)
    except (ValueError, KeyError, RuntimeError) as error:
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    main()
