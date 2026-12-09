"""Prepare reusable build inputs for an offline Windows x64 cross-build."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from build_windows import Build
from transfer import seal


HERE = Path(__file__).resolve().parent
BRUTAL_REPOSITORY = "https://github.com/incident201/brutal-morrowind.git"
BRUTAL_COMMIT = "344b50bcc63e32793aedf57af326fb068791ee66"
LLVM_URL = "https://github.com/mstorsjo/llvm-mingw/releases/download/20261202/llvm-mingw-20261202-ucrt-ubuntu-22.04-x86_64.tar.xz"
WINE_URL = "https://github.com/Kron4ek/Wine-Builds/releases/download/11.0/wine-11.0-amd64.tar.xz"
FETCH_CONTENT = {
    "bullet.tar.gz": (
        "https://github.com/bulletphysics/bullet3/archive/refs/tags/3.25.tar.gz",
        "7086e5fcf69635801bb311261173cb8d173b712ca1bd78be03df48fad884674e85512861190e45a1a62d5627aaad65cde08c175c44a3be9afa410d3dfd5358d4",
    ),
    "recastnavigation.zip": (
        "https://github.com/OpenMW/recastnavigation/archive/03259f3287ff8330f0d66fcd98d022edddffaa97.zip",
        "63db2ac90904764d7f1466d3c95994ec51d777cddd870b70f8ef674c09ed166b3d16ffc4ac1d18d0eab865fda4bf51b6ea17049025b66a338d3cadd0f48dc712",
    ),
    "sqlite3.zip": (
        "https://www.sqlite.org/2023/sqlite-amalgamation-3410100.zip",
        "7de291709e88fffc693cf24ac675950cfc35c1bf7631cfea95167105720a05cf37fb943c57c5c985db2eeaa57b31894b3c0df98a7bd2939b5746fc5a24b5ae87",
    ),
    "yaml-cpp.zip": (
        "https://github.com/jbeder/yaml-cpp/archive/c2680200486572baf8221ba052ef50b58ecd816e.zip",
        "9eb328e37ff547e7f681d64e3a8f268a8a5645cb1c258106d1d9f959eec498dfc7c466690c56f210ad7d5fb95b806a30c87ccbb019cccf5c3c6135cfc3c13fe1",
    ),
}


def run(*args, cwd=None):
    subprocess.run(args, cwd=cwd, check=True)


def fetch(url, target, digest=None, algorithm="sha256"):
    run("curl", "--fail", "--location", "--retry", "3", "--silent", "--show-error", "-o", target, url)
    if digest:
        with target.open("rb") as stream:
            if hashlib.file_digest(stream, algorithm).hexdigest() != digest:
                raise ValueError(f"{target.name} checksum mismatch")


class Bundle:
    def __init__(self, work, context):
        self.work = work
        self.context = context
        self.output = work / "out"
        self.output.mkdir()

    def export(self, name, files, compression=ZIP_DEFLATED):
        payload = self.work / f"{name}.zip"
        with ZipFile(payload, "x", compression, compresslevel=4) as archive:
            for path, destination in files:
                if path.is_file():
                    archive.write(path, destination)
                    continue
                if not path.is_dir():
                    raise FileNotFoundError(path)
                for entry in sorted(path.rglob("*")):
                    if entry.is_file():
                        archive.write(entry, (Path(destination) / entry.relative_to(path)).as_posix())
        self.seal(name, payload)

    def seal(self, name, payload):
        seal(payload, HERE / "delivery-recipient.pem", self.output / f"{name}.enc",
             f"{self.context}/cross/{name}")
        print(f"{name}: {payload.stat().st_size} bytes", flush=True)
        payload.unlink()

    def windows(self):
        vc = Path(os.environ["VCToolsInstallDir"])
        windows = Path(os.environ["WindowsSdkDir"])
        version = os.environ["WindowsSDKVersion"].strip("\\/")
        redistributable = Path(os.environ.get("VCToolsRedistDir") or (
            Path(os.environ["VSINSTALLDIR"]) / "VC/Redist/MSVC"
        ))
        redist = sorted(redistributable.glob("x64/Microsoft.VC*.CRT"))
        if not redist:
            redist = sorted(redistributable.glob("*/x64/Microsoft.VC*.CRT"))
        crt_files = [(vc / "include", "crt/include"), (vc / "lib/x64", "crt/lib")]
        if redist:
            crt_files.extend((entry, f"redist/{entry.name}") for entry in redist[-1].glob("*.dll"))
        self.export("windows-crt", crt_files)
        self.export("windows-sdk", [
            *((windows / "Include" / version / directory, f"sdk/include/{directory}")
              for directory in ("shared", "ucrt", "um", "winrt")),
            *((windows / "Lib" / version / directory / "x64", f"sdk/lib/{directory}")
              for directory in ("ucrt", "um")),
        ])

        build = Build(self.work)
        try:
            archive = build.dependencies(keep_archive=True)
        except subprocess.CalledProcessError:
            print(build.log.read_text(encoding="utf-8", errors="replace"))
            raise
        self.seal("windows-deps", archive)
        self.export("windows-transport", [(build.crab_install, "crabnet-install")])

        upstream = self.work / "brutal-release"
        run("git", "init", "-q", upstream)
        run("git", "-C", upstream, "fetch", "--depth=1", "--no-tags", BRUTAL_REPOSITORY, BRUTAL_COMMIT)
        run("git", "-C", upstream, "checkout", "--detach", BRUTAL_COMMIT)
        importer = upstream / "tools/dm-import"
        third_party = self.work / "importer-dependencies"
        run(sys.executable, importer / "package_python.py", build.python_runtime)
        run(sys.executable, importer / "fetch_dependencies.py", third_party)
        self.export("windows-importer", [
            (build.python_runtime, "dm-python"), (third_party, "third_party"),
        ])

    def linux(self):
        fetch(LLVM_URL, self.work / "llvm.tar.xz",
              "a6e2251b0e80035795726afe6b8f5be7c095826ff28434188ce18c4b82f0802b")
        fetch(WINE_URL, self.work / "wine.tar.xz",
              "632f2c8e9150841c26d277000e76b82c425cd4564bfb050780705b9d37b2567f")
        index = self.work / "zig-index.json"
        fetch("https://ziglang.org/download/index.json", index)
        zig = json.loads(index.read_text(encoding="utf-8"))["0.13.0"]["x86_64-linux"]
        fetch(zig["tarball"], self.work / "zig.tar.xz", zig["shasum"])
        run("apt-get", "download", "7zip", cwd=self.work)
        apt_unpack = self.work / "7zip"
        run("dpkg-deb", "-x", next(self.work.glob("7zip_*.deb")), apt_unpack)
        p7zip = None
        for candidate in sorted(apt_unpack.rglob("7z*")):
            if candidate.name in ("7z", "7zz") and candidate.is_file():
                with candidate.open("rb") as stream:
                    if stream.read(4) == b"\x7fELF":
                        p7zip = candidate
                        break
        if p7zip is None:
            raise FileNotFoundError("The installed 7zip package has no standalone extractor")
        run(sys.executable, "-m", "pip", "download", "--no-deps", "--only-binary=:all:",
            "-d", self.work, "pefile==2024.8.26")
        wheel = next(self.work.glob("pefile-*.whl"))
        tool_files = [(self.work / name, name) for name in ("llvm.tar.xz", "wine.tar.xz", "zig.tar.xz")]
        tool_files.extend([(p7zip, "7zz"), (wheel, wheel.name)])
        self.export("linux-tools", tool_files, ZIP_STORED)

        for name, (url, digest) in FETCH_CONTENT.items():
            fetch(url, self.work / name, digest, algorithm="sha512")
        self.export("upstream-sources", [(self.work / name, name) for name in FETCH_CONTENT], ZIP_STORED)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("platform", choices=("linux", "windows"))
    parser.add_argument("work", type=Path)
    args = parser.parse_args()
    args.work.mkdir()
    context = "/".join(os.environ[var] for var in ("GITHUB_REPOSITORY", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"))
    getattr(Bundle(args.work.absolute(), context), args.platform)()


if __name__ == "__main__":
    main()
