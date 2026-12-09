"""Build and validate the Win64 client on a standard Windows Actions runner."""

import argparse
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys
from zipfile import ZIP_DEFLATED, ZipFile

from transfer import seal


CRABNET = "19e66190e83f53bcdcbcd6513238ed2e54878a21"
VCPKG_TAG = "2026-11-05"
PROBES = [
    "btw052_session_probe", "btw052_wire_probe", "btw052_native_pairs231",
    "btw052_remote_motion_probe", "btw052_portable_config_probe", "btw052_morrowind_data_probe",
]


class Build:
    def __init__(self, work):
        self.work = work
        self.project = work / "project"
        self.port = self.project / "engine/openmw052"
        self.source = work / "brutal052"
        self.build = work / "build"
        self.sdk = work / "sdk"
        self.deps = self.sdk / "installed/x64-windows"
        self.crabnet = work / "crabnet"
        self.crab_install = work / "crabnet-install"
        self.python_runtime = work / "dm-python"
        self.staged = work / "staged"
        self.log = work / "build.log"

    def run(self, *args, cwd=None):
        with self.log.open("ab") as output:
            subprocess.run([os.fspath(arg) for arg in args], cwd=cwd or self.work,
                stdout=output, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, check=True)

    def inspect(self, *args):
        return subprocess.run([os.fspath(arg) for arg in args], cwd=self.work,
            capture_output=True, check=True, text=True, encoding="utf-8", errors="replace").stdout.strip()

    def dependencies(self, keep_archive=False):
        manifest = self.work / "openmw-sdk-manifest.txt"
        url = ("https://gitlab.com/OpenMW/openmw-deps/-/raw/main/windows/"
            f"vcpkg-x64-windows-2022-{VCPKG_TAG}-manifest.txt")
        self.run("curl.exe", "--fail", "--retry", "3", "-L", "-o", manifest, url)
        lines = manifest.read_text(encoding="utf-8-sig").splitlines()
        checksum, name = lines[1].split()
        if not re.fullmatch(r"[a-fA-F0-9]{128}", checksum) or Path(name).name != name:
            raise ValueError("Invalid Win64 SDK manifest")
        archive = self.work / name
        self.run("curl.exe", "--fail", "--retry", "3", "-L", "-o", archive, lines[0])
        with archive.open("rb") as stream:
            if hashlib.file_digest(stream, "sha512").hexdigest() != checksum.lower():
                raise ValueError("Win64 SDK checksum mismatch")
        self.run("7z", "x", "-y", f"-o{self.sdk}", archive)
        if not keep_archive:
            archive.unlink()

        self.crabnet.mkdir()
        self.run("git", "init", "-q", self.crabnet)
        self.run("git", "-C", self.crabnet, "fetch", "--depth=1", "--no-tags",
            "https://github.com/TES3MP/CrabNet.git", CRABNET)
        self.run("git", "-C", self.crabnet, "checkout", "-q", "--detach", "FETCH_HEAD")
        if self.inspect("git", "-C", self.crabnet, "rev-parse", "HEAD") != CRABNET:
            raise ValueError("Unexpected CrabNet revision")
        crab_build = self.work / "crabnet-build"
        self.run("cmake", "-S", self.crabnet, "-B", crab_build, "-G", "Ninja", "-DCMAKE_BUILD_TYPE=Release",
            "-DCMAKE_POLICY_VERSION_MINIMUM=3.10", "-DCRABNET_ENABLE_DLL=OFF", "-DCRABNET_ENABLE_STATIC=ON",
            "-DCRABNET_ENABLE_SAMPLES=OFF", f"-DCMAKE_INSTALL_PREFIX={self.crab_install}")
        self.run("cmake", "--build", crab_build, "--parallel", "4")
        self.run("cmake", "--install", crab_build)
        return archive if keep_archive else None

    def core(self):
        client = self.project / "client"
        client.mkdir(exist_ok=True)
        probe = self.work / "core_abi_win64.exe"
        self.run("cl", "/nologo", "/std:c11", "/utf-8", f"/I{self.project / 'source'}",
            f"/Fo{self.work / 'core_abi_win64.obj'}", f"/Fe{probe}", self.port / "tests/core_abi_win64.c")
        self.run(sys.executable, "-m", "pip", "install", "ziglang==0.13.0", "pefile==2024.8.26")
        self.run(sys.executable, "tools/build_zig.py", "--native-host-probe", probe, cwd=self.project)

    def configure(self):
        self.run(sys.executable, self.port / "prepare_brutal052.py", self.source)
        self.run(sys.executable, self.source / "tools/dm-import/package_python.py", self.python_runtime)
        options = [
            f"-DCMAKE_TOOLCHAIN_FILE={self.sdk / 'scripts/buildsystems/vcpkg.cmake'}",
            "-DVCPKG_TARGET_TRIPLET=x64-windows", "-DCMAKE_BUILD_TYPE=Release",
            "-DCMAKE_CXX_FLAGS_RELEASE=/O1 /Ob1 /DNDEBUG", f"-DBTW052_ONLINE_ROOT={self.port}",
            f"-DBTW_CRABNET_ROOT={self.crab_install}", f"-DLuaJit_INCLUDE_DIR={self.deps / 'include/luajit'}",
            f"-DLuaJit_LIBRARY={self.deps / 'lib/lua51.lib'}", "-DBUILD_DM_IMPORT=ON",
            f"-DBRUTAL_PYTHON_RUNTIME={self.python_runtime}", "-DBUILD_TESTING=ON",
            "-DOPENMW_USE_SYSTEM_BULLET=OFF", "-DOPENMW_USE_SYSTEM_SQLITE3=OFF", "-DOPENMW_USE_SYSTEM_YAML_CPP=OFF",
            "-DPRECOMPILE_HEADERS_WITH_MSVC=OFF", "-DOPENMW_LTO_BUILD=OFF",
        ]
        optional_apps = ("LAUNCHER", "OPENCS", "WIZARD", "MWINIIMPORTER", "ESSIMPORTER",
            "BSATOOL", "ESMTOOL", "NIFTEST", "NAVMESHTOOL", "BULLETOBJECTTOOL")
        options += [f"-DBUILD_{app}=OFF" for app in optional_apps]
        container_sdk = self.port / "container-sdk"
        if container_sdk.is_dir():
            options.append(f"-DBTW_CONTAINER_SDK_DIR={container_sdk}")
        self.run("cmake", "-S", self.source, "-B", self.build, "-G", "Ninja", *options)

    def host(self):
        listing = self.inspect("ninja", "-C", self.build, "-t", "targets", "all")
        targets = {line.partition(": ")[0].replace("\\", "/") for line in listing.splitlines()}
        host = []
        for source in sorted((self.port / "host").glob("*.cpp")):
            ending = f"/engine/openmw052/host/{source.name}.obj"
            matched = [name for name in targets if name.endswith(ending)]
            if len(matched) != 1:
                raise ValueError(f"No unique object target for {source.name}")
            host.append(matched[0])
        if not host:
            raise ValueError("Missing BTW host translation units")
        known = [
            "components/CMakeFiles/components.dir/debug/debugging.cpp.obj",
            "components/CMakeFiles/components.dir/files/configurationmanager.cpp.obj",
            "apps/openmw/CMakeFiles/openmw.dir/main.cpp.obj",
        ]
        self.run("cmake", "--build", self.build, "--target", *known, *host, "dm-import-place", "--parallel", "4")
        self.check_importer(self.build / "brutalmorrowind-import.exe")
        if (self.port / "container-sdk").is_dir():
            self.run("cmake", "--build", self.build, "--target", "btw052_container_probe", "--parallel", "4")
            self.run("ctest", "--test-dir", self.build, "--output-on-failure", "-R", "^btw052_container_probe$")

    def protocol(self):
        self.run("cmake", "--build", self.build, "--target", *PROBES, "--parallel", "4")
        self.run("ctest", "--test-dir", self.build / "btw052-online", "--output-on-failure", "--verbose")

    def engine(self):
        self.run("cmake", "--build", self.build, "--target", "openmw", "brutalmorrowind-import", "--parallel", "4")

    def check_importer(self, path):
        if self.inspect(path, "--recipe") != "45":
            raise ValueError("The Dark Messiah importer returned an unexpected recipe")

    def stage(self):
        self.run("pwsh", "-NoProfile", "-File", self.port / "stage_win64.ps1",
            "-Build", self.build, "-Source", self.source, "-Sdk", self.deps,
            "-Core", self.project / "client/BTWCore.dll", "-Output", self.staged)
        self.check_importer(self.staged / "update/brutalmorrowind-import.exe")
        revision = (self.project / "SOURCE-REVISION.txt").read_text(encoding="utf-8-sig").strip()
        if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", revision):
            raise ValueError("Source archive revision marker is invalid")
        (self.staged / "SOURCE-REVISION.txt").write_text(revision + "\n", encoding="utf-8")
        (self.work / "stage-verified").touch()

    def package(self, recipient, context):
        plain = self.work / "result.zip"
        with ZipFile(plain, "x", compression=ZIP_DEFLATED, compresslevel=5) as archive:
            if self.log.is_file():
                archive.write(self.log, "build.log")
            if (self.work / "stage-verified").is_file():
                for entry in sorted(self.staged.rglob("*")):
                    if entry.is_file():
                        archive.write(entry, entry.relative_to(self.staged).as_posix())
        seal(plain, recipient, self.work / "result.enc", context)
        plain.unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    phases = ("dependencies", "core", "configure", "host", "protocol", "engine", "stage", "package")
    parser.add_argument("phase", choices=phases)
    parser.add_argument("work", type=Path)
    parser.add_argument("--recipient", type=Path)
    parser.add_argument("--context")
    args = parser.parse_args()
    build = Build(args.work)
    try:
        if args.phase == "package":
            build.package(args.recipient, args.context)
        else:
            getattr(build, args.phase)()
    except Exception as error:
        with build.log.open("ab") as output:
            output.write((f"\n{args.phase}: {error}\n").encode("utf-8"))
        raise SystemExit(f"The {args.phase} step stopped. See the encrypted build report.") from None


if __name__ == "__main__":
    main()
