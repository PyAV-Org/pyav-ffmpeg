# pyav-ffmpeg

This project provides binary builds of FFmpeg and its dependencies for [PyAV](https://github.com/PyAV-Org/PyAV). These builds are used in order to provide binary wheels of PyAV, allowing users to easily install PyAV without perform error-prone compilations.

The builds are provided for several platforms:

- Linux (x86_64, aarch64, armv7l, ppc64le, riscv64)
- macOS (x86_64, arm64)
- Windows (x86_64, aarch64)

Features
--------

Currently FFmpeg 9.1 is built with the following packages enabled for all platforms:

- [flame](https://github.com/marcoarment/flame) 7f495df1fab3872e51bdd28ddcdc6dec3a5777c1
- opus 1.6.1
- dav1d 1.5.5
- libsvtav1 4.3.0
- vpx 1.17.0
- webp 1.6.0
- libvmaf 3.2.1
- x264 0480cb05fa188d37ae87e8f4fd8f1aea3711f7ee (except armv7l)
- x265 4.4
- freetype 2.15.0
- fribidi 1.0.18
- harfbuzz 15.2.0
- libunibreak 8.0.1
- libass 0.17.5

The following additional packages are also enabled on Linux:

- gnutls 3.8.14
- libtasn1 4.21.0
- nettle 4.0
- unistring 1.5
