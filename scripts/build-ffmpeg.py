import argparse
import glob
import gzip
import hashlib
import os
import platform
import shutil
import struct
import subprocess
import sys
import tarfile

from cibuildpkg import Builder, Package, fetch, log_group, run
from pkg import *

plat = platform.system()


def pe_imports(path: str) -> list[str]:
    """Return the names of the DLLs that a PE file (a .dll or .exe) imports."""
    with open(path, "rb") as f:
        data = f.read()

    pe = struct.unpack_from("<I", data, 0x3C)[0]
    if data[pe : pe + 4] != b"PE\0\0":
        raise ValueError(f"{path} is not a PE file")
    num_sections, _, _, _, opt_size = struct.unpack_from("<HIIIH", data, pe + 6)
    opt = pe + 24
    # The data directories start at 96 in PE32 and 112 in PE32+. Entry 1 is
    # the import table.
    dirs = opt + (112 if struct.unpack_from("<H", data, opt)[0] == 0x20B else 96)
    import_rva = struct.unpack_from("<I", data, dirs + 8)[0]
    sections = [
        struct.unpack_from("<8xIIII", data, opt + opt_size + 40 * i)
        for i in range(num_sections)
    ]

    def offset(rva: int) -> int:
        for virtual_size, start, raw_size, raw in sections:
            if start <= rva < start + max(virtual_size, raw_size):
                return rva - start + raw
        raise ValueError(f"{path}: RVA {rva:#x} is in no section")

    names = []
    if import_rva == 0:
        return names
    entry = offset(import_rva)
    while True:
        name_rva = struct.unpack_from("<I", data, entry + 12)[0]
        if name_rva == 0:
            break
        start = offset(name_rva)
        names.append(data[start : data.index(b"\0", start)].decode())
        entry += 20
    return names


def make_archive_deterministic(path: str) -> None:
    """Zero mtime/uid/gid in every ar member header to make the archive reproducible.

    Static archives (.a files) embed the file modification time (and uid/gid) of
    each member in a 60-byte header.  Tools like ar(1), libtool -static, and ar -M
    do not always produce deterministic timestamps even when SOURCE_DATE_EPOCH is set
    or the -D flag is requested, especially in custom CMake commands (e.g. x265's
    multi-lib merge).  Zeroing these fields in-place is the safest cross-platform fix.
    """
    MAGIC = b"!<arch>\n"
    HEADER_SIZE = 60
    with open(path, "r+b") as f:
        if f.read(len(MAGIC)) != MAGIC:
            return
        while True:
            pos = f.tell()
            header = f.read(HEADER_SIZE)
            if len(header) < HEADER_SIZE:
                break
            if header[58:60] != b"`\n":
                break  # not a valid ar member header
            try:
                size = int(header[48:58].decode().strip())
            except ValueError:
                break
            # ar member header layout (60 bytes):
            #   [0:16]  name          16 bytes
            #   [16:28] mtime         12 bytes  ← zero this
            #   [28:34] uid            6 bytes  ← zero this
            #   [34:40] gid            6 bytes  ← zero this
            #   [40:48] mode           8 bytes
            #   [48:58] size          10 bytes
            #   [58:60] end magic      2 bytes  (`\n)
            patched = (
                header[:16]
                + b"0           "  # mtime: 12 bytes
                + b"0     "        # uid:    6 bytes
                + b"0     "        # gid:    6 bytes
                + header[40:]      # mode + size + end magic unchanged
            )
            f.seek(pos)
            f.write(patched)
            # advance past member data; ar pads to even offset
            f.seek(size + (size % 2), 1)


def make_tarball_name() -> str:
    machine = platform.machine().lower()
    isArm64 = machine in {"arm64", "aarch64"}

    if sys.platform.startswith("win"):
        return "ffmpeg-windows-aarch64" if isArm64 else "ffmpeg-windows-x86_64"

    elif sys.platform.startswith("darwin"):
        return "ffmpeg-macos-arm64" if isArm64 else "ffmpeg-macos-x86_64"

    elif sys.platform.startswith("linux"):
        prefix = "ffmpeg-musllinux-" if is_musllinux else "ffmpeg-manylinux-"
        # Inside the manylinux/musllinux container AUDITWHEEL_ARCH is the
        # canonical wheel arch. uname (platform.machine) is unreliable when
        # cross-building 32-bit ARM under an aarch64 kernel, where it reports
        # "armv8l" rather than "armv7l".
        return prefix + os.environ.get("AUDITWHEEL_ARCH", machine)

    else:
        return "ffmpeg-unknown"

# Built as part of a dependency, but neither FFmpeg nor any other shipped
# library links against them.
UNUSED_LIBS = ("libatopology", "alsa-topology", "libwebpdecoder", "libwebpdemux")


def is_shipped(arcname: str) -> bool:
    """Whether a file under the install prefix goes into the output tarball.

    Consumers link only against FFmpeg's shared libraries, so the tarball keeps
    FFmpeg's headers and the shared libraries they need at runtime. Static
    archives are dropped: they are either linked into FFmpeg already (bwlame,
    libass) or duplicate a shipped shared library (x265, vmaf).
    """
    parts = arcname.replace(os.sep, "/").split("/")
    name = parts[-1]
    if parts[0] == "include":
        return parts[1].startswith(("libav", "libsw"))
    if name.endswith(".a") and not name.endswith(".dll.a"):
        return False
    return not name.startswith(UNUSED_LIBS)


def nasm_on_path_is_pinned() -> bool:
    """True if a nasm on PATH reports the version pinned in pkg.py.

    CI builds one static nasm for the Linux containers (scripts/build-nasm.py).
    Any other nasm is ignored so builds always use the pinned version.
    """
    nasm = shutil.which("nasm")
    if nasm is None:
        return False
    pinned = nasm_package.source_url.split("/")[-1].removeprefix("nasm-")
    pinned = pinned.split(".tar")[0]
    out = subprocess.run([nasm, "-v"], capture_output=True, text=True).stdout
    found = out.split()[2] if len(out.split()) > 2 else ""
    print(f"nasm on PATH: {nasm} ({found}), pinned: {pinned}")
    return found == pinned


def main():
    parser = argparse.ArgumentParser("build-ffmpeg")
    parser.add_argument("destination")

    args = parser.parse_args()
    dest_dir = os.path.abspath(args.destination)

    machine = platform.machine().lower()
    is_arm32 = machine in {"armv7l", "armv8l", "arm"}
    is_arm = machine in {"arm64", "aarch64"} or is_arm32
    is_riscv = machine in {"riscv64"}
    is_x86 = machine in {"x86_64", "amd64", "i686", "i386"}

    use_alsa = plat == "Linux"
    # AMF and Intel VPL have no ARM hardware.
    use_cuda = plat in {"Linux", "Windows"} and not is_arm32 and not is_riscv
    use_amf = plat in {"Linux", "Windows"} and not is_arm and not is_riscv

    # Use Intel VPL (Video Processing Library) if supported to enable Intel QSV (Quick Sync Video)
    # hardware encoders/decoders on modern integrated and discrete Intel GPUs.
    use_libvpl = plat in {"Linux", "Windows"} and not is_arm

    # Use GnuTLS only on Linux, FFmpeg has native TLS backends for macOS and Windows.
    use_gnutls = plat == "Linux"

    output_dir = os.path.abspath("output")
    if plat == "Linux" and os.environ.get("CIBUILDWHEEL") == "1":
        output_dir = "/output"

    output_tarball = os.path.join(output_dir, make_tarball_name() + ".tar.gz")
    if os.path.exists(output_tarball):
        return

    builder = Builder(dest_dir=dest_dir)
    builder.create_directories()

    # install packages
    available_tools = set()
    if plat == "Windows":
        if not is_arm:
            available_tools.update(["nasm"])

        # print tool locations
        print("PATH", os.environ["PATH"])
        if is_arm:
            tools = ["clang", "clang++", "curl", "ld", "pkg-config"]
        else:
            tools = ["gcc", "g++", "curl", "ld", "nasm", "pkg-config"]
        for tool in tools:
            run(["where", tool])
    elif nasm_on_path_is_pinned():
        available_tools.add("nasm")

    if plat == "Linux" and (is_musllinux or shutil.which("xxd") is None):
        with log_group("install system packages"):
            # libvmaf uses xxd to embed its built-in models. BusyBox xxd,
            # provided by musllinux images, cannot write C output to a file.
            if is_musllinux:
                run(["apk", "add", "--no-cache", "xxd"])
            elif shutil.which("dnf"):
                run(["dnf", "-y", "install", "vim-common"])
            elif shutil.which("yum"):
                run(["yum", "-y", "install", "vim-common"])
            elif shutil.which("apt-get"):
                run(["apt-get", "update"])
                run(["apt-get", "install", "-y", "xxd"])
            else:
                raise RuntimeError("Unable to install xxd")

    with log_group("install python packages"):
        run(["pip", "install", "cmake", "meson", "ninja"])

    ffmpeg_package.build_arguments = [
        "--disable-programs",
        "--disable-doc",
        "--disable-libxml2",
        "--disable-lzma",  # or re-add xz package
        "--disable-libtheora",
        "--disable-libfreetype",
        "--disable-libfontconfig",
        "--disable-libbluray",
        "--disable-libopenjpeg",
        (
            "--enable-mediafoundation"
            if plat == "Windows"
            else "--disable-mediafoundation"
        ),
        "--enable-version3",
        "--enable-alsa" if use_alsa else "--disable-alsa",
        "--enable-gnutls" if use_gnutls else "--disable-gnutls",
        "--enable-libass",
        "--enable-libdav1d",
        "--enable-libmp3lame",
        "--enable-libopus",
        "--enable-libsvtav1",
        "--enable-libvmaf",
        "--enable-libvpx",
        "--enable-libwebp",
        "--enable-libxcb" if plat == "Linux" else "--disable-libxcb",
        "--enable-zlib",
    ]

    # x264 is skipped on 32-bit ARM (armv7)
    ffmpeg_package.build_arguments.append("--enable-libx265")
    if not is_arm32:
        ffmpeg_package.build_arguments.append("--enable-libx264")

    if use_cuda:
        ffmpeg_package.build_arguments.extend(["--enable-nvenc", "--enable-nvdec"])

    if use_amf:
        ffmpeg_package.build_arguments.append("--enable-amf")

    if use_libvpl:
        ffmpeg_package.build_arguments.append("--enable-libvpl")

    if plat == "Darwin":
        ffmpeg_package.build_arguments.extend(
            [
                "--enable-videotoolbox",
                "--enable-audiotoolbox",
                # AppKit is only for the coreimage filters, and loading it
                # adds about 8 MB to every process that loads libavfilter.
                "--disable-appkit",
                "--extra-ldflags=-Wl,-ld_classic",
            ]
        )

    if plat == "Linux" and "RUNNER_ARCH" in os.environ:
        # FFmpeg expects "arm" for 32-bit ARM, not the uname "armv7l".
        ff_arch = "arm" if is_arm32 else machine
        ffmpeg_package.build_arguments.extend(
            [
                "--enable-cross-compile",
                "--target-os=linux",
                "--arch=" + ff_arch,
                "--cc=/opt/clang/bin/clang",
                "--cxx=/opt/clang/bin/clang++",
            ]
        )

    if plat == "Windows" and is_arm:
        ffmpeg_package.build_arguments.extend(
            ["--cc=clang", "--cxx=clang++", "--arch=aarch64"]
        )

    ffmpeg_package.build_arguments.extend(
        [
            "--disable-encoder=avui,dca,mlp,opus,s302m,truehd",
            "--disable-libjack",
            "--disable-indev=jack",
            "--disable-filter=gfxcapture",  # gfxcapture_winrt C++ causes build failure on Win Arm
        ]
    )

    packages = []
    if "nasm" not in available_tools and is_x86:
        packages.append(nasm_package)
    if use_alsa:
        packages += [alsa_package]
    if use_cuda:
        packages += [nvheaders_package]
    if use_amf:
        packages += [amfheaders_package]
    if use_libvpl:
        packages += [libvpl_package]

    if use_gnutls:
        packages += gnutls_group
    if is_arm32:
        # x264 is not built on 32-bit ARM (armv7)
        packages += [p for p in codec_group if p.name != "x264"]
    else:
        packages += codec_group
    packages += ass_group
    packages += [ffmpeg_package]

    # Where libass finds the system's fonts. Linux has no provider without
    # fontconfig. It has x86 (nasm) and aarch64 assembly; elsewhere it's plain C.
    for pkg in packages:
        if pkg.name == "libass":
            pkg.build_arguments += [
                "-Dcoretext=" + ("enabled" if plat == "Darwin" else "disabled"),
                "-Ddirectwrite=" + ("enabled" if plat == "Windows" else "disabled"),
                "-Drequire-system-font-provider="
                + ("false" if plat == "Linux" else "true"),
                "-Dasm=" + ("enabled" if is_x86 or (is_arm and not is_arm32) else "disabled"),
            ]

    # Disable runtime CPU detection for opus on Windows ARM64
    # (no CPU detection method available for this platform)
    if plat == "Windows" and is_arm:
        for pkg in packages:
            if pkg.name == "opus":
                pkg.build_arguments.append("--disable-rtcd")
                break

    # No Intel Mac we target can run AVX-512 (and Rosetta cannot either)
    if plat == "Darwin" and not is_arm:
        no_avx512 = {
            "ffmpeg": "--disable-avx512",
            "vpx": "--disable-avx512",
            "libsvtav1": "-DENABLE_AVX512=OFF",
        }
        for pkg in packages:
            if pkg.name in no_avx512:
                pkg.build_arguments.append(no_avx512[pkg.name])

    for package in packages:
        builder.build(package, for_builder=package.name == "nasm")

    if plat == "Windows":
        # fix .lib files being installed in the wrong directory
        for name in (
            "avcodec",
            "avdevice",
            "avfilter",
            "avformat",
            "avutil",
            "postproc",
            "swresample",
            "swscale",
        ):
            if os.path.exists(os.path.join(dest_dir, "bin", name + ".lib")):
                shutil.move(
                    os.path.join(dest_dir, "bin", name + ".lib"),
                    os.path.join(dest_dir, "lib"),
                )

        # Copy the MinGW DLLs that the built DLLs load, and the ones those load.
        # Reading the imports keeps up with renames like MSYS2's zlib1.dll ->
        # libz-1.dll. An import found in neither directory is a Windows DLL.
        is_arm64 = machine in {"arm64", "aarch64"}
        compiler = "clang" if is_arm64 else "gcc"
        mingw_bindir = os.path.dirname(
            subprocess.run(["where", compiler], check=True, stdout=subprocess.PIPE)
            .stdout.decode()
            .splitlines()[0]
            .strip()
        )
        bin_dir = os.path.join(dest_dir, "bin")
        mingw_dlls = {name.lower(): name for name in os.listdir(mingw_bindir)}
        shipped = {name.lower() for name in os.listdir(bin_dir)}
        todo = [
            os.path.join(bin_dir, name)
            for name in os.listdir(bin_dir)
            if name.lower().endswith(".dll")
        ]
        while todo:
            for name in pe_imports(todo.pop()):
                key = name.lower()
                if key in shipped or key not in mingw_dlls:
                    continue
                shipped.add(key)
                src = os.path.join(mingw_bindir, mingw_dlls[key])
                print(f"Copying {src}")
                todo.append(shutil.copy(src, bin_dir))

    # find libraries. Strip the real files, never the symlinks: llvm-strip
    # (used by the cross builds) replaces a symlink with a stripped copy and
    # leaves the file it points to unstripped.
    if plat == "Darwin":
        pattern = os.path.join(dest_dir, "lib", "*.dylib")
    elif plat == "Linux":
        pattern = os.path.join(dest_dir, "lib", "*.so*")
    elif plat == "Windows":
        pattern = os.path.join(dest_dir, "bin", "*.dll")
    libraries = [p for p in glob.glob(pattern) if not os.path.islink(p)]

    if plat == "Darwin":
        run(["strip", "-x", "-S"] + libraries)
    else:
        run(["strip", "-s"] + libraries)

    for lib in glob.glob(os.path.join(dest_dir, "lib", "*.a")):
        make_archive_deterministic(lib)

    # build output tarball (reproducible: fixed timestamps, sorted entries)
    os.makedirs(output_dir, exist_ok=True)
    subdirs = ["include", "lib"]
    if plat == "Windows":
        subdirs.append("bin")
    with gzip.GzipFile(output_tarball, "wb", mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w|") as tar:
            for subdir in subdirs:
                subdir_path = os.path.join(dest_dir, subdir)
                if not os.path.exists(subdir_path):
                    continue
                for root, dirs, files in os.walk(subdir_path):
                    dirs.sort()
                    for name in sorted(files):
                        if subdir == "bin" and not name.endswith(".dll"):
                            continue
                        filepath = os.path.join(root, name)
                        arcname = os.path.relpath(filepath, dest_dir)
                        if not is_shipped(arcname):
                            continue
                        info = tar.gettarinfo(filepath, arcname=arcname)
                        info.mtime = 0
                        info.uid = 0
                        info.gid = 0
                        info.uname = ""
                        info.gname = ""
                        if info.issym() or info.islnk():
                            tar.addfile(info)
                        else:
                            with open(filepath, "rb") as f:
                                tar.addfile(info, f)


if __name__ == "__main__":
    main()
