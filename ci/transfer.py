"""Transfer Win64 build inputs and results with one key pair per job."""

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import stat
import subprocess
import time
from zipfile import ZipFile

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


HEADER = b"BTW-CLIENT-1\0"
KEY_BYTES = 384
NONCE_BYTES = 12
TRANSFER_LIMIT = 256 * 1024 * 1024


def new_key(private_path, public_path):
    private_path.parent.mkdir(parents=True, exist_ok=True)
    public_path.parent.mkdir(parents=True, exist_ok=True)
    key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    raw_private = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    descriptor = os.open(private_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(raw_private)
    with public_path.open("xb") as stream:
        stream.write(key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        ))


def oaep():
    return padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)


def seal(source, public_path, target, context):
    public = serialization.load_pem_public_key(public_path.read_bytes())
    if not isinstance(public, rsa.RSAPublicKey) or public.key_size != KEY_BYTES * 8:
        raise ValueError("Invalid transfer recipient key")
    if source.stat().st_size > TRANSFER_LIMIT - 1024:
        raise ValueError("Build payload exceeds the transfer limit")
    key = AESGCM.generate_key(bit_length=256)
    nonce = os.urandom(NONCE_BYTES)
    wrapped = public.encrypt(key, oaep())
    encrypted = AESGCM(key).encrypt(nonce, source.read_bytes(), HEADER + context.encode("utf-8"))
    with target.open("xb") as stream:
        stream.write(HEADER)
        stream.write(wrapped)
        stream.write(nonce)
        stream.write(encrypted)


def unseal(source, private_path, target, context):
    if not len(HEADER) + KEY_BYTES + NONCE_BYTES + 16 <= source.stat().st_size <= TRANSFER_LIMIT:
        raise ValueError("Invalid transfer packet length")
    encrypted = source.read_bytes()
    if not encrypted.startswith(HEADER):
        raise ValueError("Invalid transfer packet header")
    key_start = len(HEADER)
    nonce_start = key_start + KEY_BYTES
    data_start = nonce_start + NONCE_BYTES
    private = serialization.load_pem_private_key(private_path.read_bytes(), password=None)
    key = private.decrypt(encrypted[key_start:nonce_start], oaep())
    plain = AESGCM(key).decrypt(encrypted[nonce_start:data_start], encrypted[data_start:],
        HEADER + context.encode("utf-8"))
    with target.open("xb") as stream:
        stream.write(plain)


def get_input(repo, target, run, attempt):
    ref = f"refs/heads/client-input-{run}-{attempt}"
    deadline = time.monotonic() + 1200
    while True:
        remote = subprocess.run(["git", "ls-remote", "--exit-code", "origin", ref],
            cwd=repo, capture_output=True, timeout=30)
        if remote.returncode == 0:
            break
        if remote.returncode not in (2, 128) or time.monotonic() >= deadline:
            raise RuntimeError("The encrypted build input did not arrive")
        time.sleep(20)

    def git_bytes(*args):
        return subprocess.run(["git", *args], cwd=repo, capture_output=True, check=True,
            timeout=180).stdout

    git_bytes("fetch", "--depth=1", "--no-tags", "origin", ref)
    meta = json.loads(git_bytes("show", "FETCH_HEAD:transfer/manifest.json"))
    if (meta["run"] != run or meta["attempt"] != attempt or not 1 <= meta["parts"] <= 128
            or not 1 <= meta["length"] <= TRANSFER_LIMIT):
        raise ValueError("Build input manifest does not match this job")
    actual = hashlib.sha256()
    total = 0
    with target.open("xb") as stream:
        for index in range(meta["parts"]):
            part = git_bytes("show", f"FETCH_HEAD:transfer/{index:03d}.part")
            total += len(part)
            if total > meta["length"]:
                raise ValueError("Build input size exceeds the manifest")
            stream.write(part)
            actual.update(part)
    if total != meta["length"] or actual.hexdigest() != meta["sha256"]:
        raise ValueError("Build input digest mismatch")


def unpack_source(archive_path, destination):
    destination.mkdir(parents=True, exist_ok=False)
    seen = set()
    with ZipFile(archive_path) as archive:
        entries = archive.infolist()
        if sum(entry.file_size for entry in entries) > 1024 * 1024 * 1024:
            raise ValueError("Build sources exceed the unpacking limit")
        roots = {PurePosixPath(entry.filename).parts[0] for entry in entries if entry.filename}
        if len(roots) != 1:
            raise ValueError("Expected one directory in the input source ZIP")
        for entry in entries:
            if entry.is_dir():
                continue
            path = PurePosixPath(entry.filename)
            relative = PurePosixPath(*path.parts[1:])
            if (path.is_absolute() or ".." in path.parts or path.as_posix() != entry.filename
                    or not relative.parts or ":" in entry.filename or "\\" in entry.filename
                    or relative.as_posix().casefold() in seen or stat.S_ISLNK(entry.external_attr >> 16)):
                raise ValueError("Unexpected path in the input source ZIP")
            seen.add(relative.as_posix().casefold())
            output = destination / relative
            output.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(entry) as source, output.open("xb") as target:
                shutil.copyfileobj(source, target)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    choices = parser.add_subparsers(dest="action", required=True)
    create = choices.add_parser("keygen")
    create.add_argument("private", type=Path)
    create.add_argument("public", type=Path)
    for action in ("seal", "unseal"):
        command = choices.add_parser(action)
        command.add_argument("source", type=Path)
        command.add_argument("key", type=Path)
        command.add_argument("target", type=Path)
        command.add_argument("context")
    fetch = choices.add_parser("receive")
    fetch.add_argument("repo", type=Path)
    fetch.add_argument("work", type=Path)
    fetch.add_argument("run", type=int)
    fetch.add_argument("attempt", type=int)
    fetch.add_argument("context")
    args = parser.parse_args()
    if args.action == "keygen":
        new_key(args.private, args.public)
    elif args.action == "seal":
        seal(args.source, args.key, args.target, args.context)
    elif args.action == "unseal":
        unseal(args.source, args.key, args.target, args.context)
    else:
        encrypted = args.work / "input.enc"
        plain = args.work / "source.zip"
        get_input(args.repo, encrypted, args.run, args.attempt)
        unseal(encrypted, args.work / "runner-private.pem", plain, args.context)
        unpack_source(plain, args.work / "project")
        plain.unlink()
        encrypted.unlink()
        (args.work / "runner-private.pem").unlink()


if __name__ == "__main__":
    main()
