"""Encrypt and decrypt Win64 build results."""

import argparse
import os
from pathlib import Path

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
    args = parser.parse_args()
    if args.action == "keygen":
        new_key(args.private, args.public)
    elif args.action == "seal":
        seal(args.source, args.key, args.target, args.context)
    elif args.action == "unseal":
        unseal(args.source, args.key, args.target, args.context)


if __name__ == "__main__":
    main()
