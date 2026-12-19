<p align="center">
  <img src=".github/assets/banner.png" alt="mesa-big — the BigLinux Mesa" width="100%">
</p>

# mesa-big — the BigLinux Mesa

**mesa-big** is the [BigLinux](https://www.biglinux.com.br) build of
[Mesa](https://www.mesa3d.org), the open source OpenGL and Vulkan drivers.
It is built from the official sources at mesa3d.org, always the latest stable
release (the `.0` of a new series included), with its own copy of LLVM built
in, and it is tested during the build on simulated AMD, Intel and NVIDIA
GPUs. It comes as **mesa-big** (64-bit) and **lib32-mesa-big**, the same Mesa
for 32-bit games (Steam, Wine), each split into the same packages as
Manjaro's mesa.

The BigLinux ISO ships it, so new Mesa releases reach games, recent GPUs and
new Vulkan extensions sooner. Manjaro's `mesa` can take its place at any time
(see [Going back to Manjaro's mesa](#going-back-to-manjaros-mesa)).

---

## Contents

- [What is inside](#what-is-inside)
- [How it differs from Manjaro's mesa](#how-it-differs-from-manjaros-mesa)
- [Installing](#installing)
- [Checking that it works](#checking-that-it-works)
- [Going back to Manjaro's mesa](#going-back-to-manjaros-mesa)
- [Tested during the build](#tested-during-the-build)
- [Updating to a new release](#updating-to-a-new-release)
- [Building it yourself](#building-it-yourself)
- [Roadmap](#roadmap)
- [Credits and licenses](#credits-and-licenses)

---

## What is inside

| | Where it comes from |
|---|---|
| **Mesa** | [archive.mesa3d.org](https://archive.mesa3d.org), latest stable release, pinned by checksum |
| **LLVM** | [llvm-project](https://github.com/llvm/llvm-project/releases) stable release, built here and linked in statically |
| **Shader test set** | [shader-db](https://gitlab.freedesktop.org/mesa/shader-db), real shaders from games and apps |

| Drivers | |
|---|---|
| **OpenGL** | radeonsi, r600 and r300 (AMD, newest to oldest), iris (Intel Gen8+), crocus (Intel Gen4–7), i915 (Intel GMA 900 to 3150), nouveau (NVIDIA before Turing; newer ones run zink on NVK), svga (VMware, VirtualBox), zink (OpenGL on Vulkan), virgl, llvmpipe (software) |
| **Vulkan** | RADV (AMD), ANV (Intel), hasvk (older Intel), NVK (NVIDIA), venus (virtual machines), lavapipe (software) |
| **Video** | VA-API for AMD (radeonsi, r600), all codecs Mesa supports |
| **Virtual machines** | AMD and Intel native contexts (the host's native driver used inside the guest), plus virgl, venus and svga (VMware, VirtualBox) |
| **Vulkan layers** | device-select, overlay, screenshot, vram-report-limit (anti-lag is built into RADV since Mesa 26.3, as VK_AMD_anti_lag) |

A GPU whose driver is missing is drawn by llvmpipe, on the CPU, so every
OpenGL driver Manjaro's mesa has for PCs and virtual machines is built. Left
out: softpipe (llvmpipe replaces it whenever LLVM is present, and here it
always is), d3d12 (only for WSL), the drivers of ARM SoCs, and OpenCL (see the
[roadmap](#roadmap)). The 32-bit package has the same drivers, without Intel
ray tracing (as Arch's `lib32-mesa`).

## How it differs from Manjaro's mesa

- **Newer, sooner.** Each Mesa stable release, as it comes out; Manjaro's mesa
  follows Arch, through its testing and stable branches.
- **Its own LLVM.** Manjaro's mesa links the system LLVM (`llvm-libs`), so it
  has to be rebuilt every time Manjaro moves LLVM, and stable and testing do
  not always agree. mesa-big carries LLVM inside: it does not depend on
  `llvm-libs` and keeps working whatever LLVM the system has. AMD shaders are
  compiled by ACO, Mesa's own compiler (radeonsi's default since Mesa 26.0), so
  LLVM is only used by the software drivers, llvmpipe and lavapipe, and by the
  software vertex processing of older GPUs (Intel GMA, the integrated Radeon
  chipsets of the X1000 era, GeForce FX to 7) and of VMware's (svga).
- **Split as Manjaro's mesa, with `-big` names.** Each package holds the
  files of the Manjaro package it provides and replaces:

  | mesa-big | replaces |
  |---|---|
  | `mesa-big` | `mesa` (OpenGL, EGL, VA-API) |
  | `vulkan-intel-big`, `vulkan-radeon-big`, `vulkan-nouveau-big`, `vulkan-virtio-big`, `vulkan-swrast-big` | the Vulkan driver of the same name |
  | `vulkan-mesa-implicit-layers-big`, `vulkan-mesa-layers-big` | the Vulkan layers of the same name |

  The 32-bit ones are the same names with `lib32-` in front. `mesa-big`
  depends on all of its Vulkan packages, so installing it brings everything,
  except lavapipe: it asks for `vulkan-swrast`, which Manjaro's package or
  `vulkan-swrast-big` satisfies, so a system that already has Manjaro's
  `vulkan-swrast` upgrades without a conflict. Lavapipe stays Manjaro's (with
  `llvm-libs`) unless `vulkan-swrast-big` is installed by name, as the Driver
  Manager does. Once `mesa` is back, each can be swapped for Manjaro's on its
  own: the Vulkan drivers do not use the OpenGL library, so any mix works.
- **Same compiler and flags as Arch.** GCC, `-O2`, the system's
  `makepkg.conf`. Clang was measured and compiled shaders 3–4% slower; Mesa
  refuses LTO. Faster builds (`-O3`, `x86-64-v3`, PGO) will only be used once
  they are measured, see the [roadmap](#roadmap).

The version shown by `glxinfo` and `vulkaninfo` ends in `-big<pkgrel>`, for
example `Mesa 26.2.5-big1`.

## Installing

The BigLinux ISO installs it. On a system that has Manjaro's `mesa` (installed
from an older ISO, or switched back), install it from the **BigLinux Driver
Manager**: *Mesa* page, the **BigLinux** row, *Switch*. It plans the switch
first and refuses it if any installed package would lose a dependency.

Or with pacman, accepting the removal of the packages they replace:

```bash
sudo pacman -S mesa-big lib32-mesa-big vulkan-swrast-big lib32-vulkan-swrast-big
```

Without the multilib repository (no 32-bit programs), `mesa-big vulkan-swrast-big` alone.

Then restart the session (or the computer): programs already running keep the
Mesa they started with.

## Checking that it works

```bash
glxinfo -B | grep "OpenGL version"          # ... Mesa 26.2.5-big1
vulkaninfo --summary | grep driverInfo     # Mesa 26.2.5-big1
```

## Going back to Manjaro's mesa

From the Driver Manager, the **Stable** row: it replaces every mesa-big
package at once.

Or with pacman, accepting the removal of the `-big` packages each one
replaces. OpenGL first; the Vulkan drivers stay mesa-big's and keep working:

```bash
sudo pacman -S mesa lib32-mesa
```

Then, whenever you like, the Vulkan drivers and layers:

```bash
sudo pacman -S vulkan-intel vulkan-radeon vulkan-nouveau vulkan-swrast vulkan-virtio \
  vulkan-mesa-layers vulkan-mesa-implicit-layers \
  lib32-vulkan-intel lib32-vulkan-radeon lib32-vulkan-nouveau lib32-vulkan-swrast \
  lib32-vulkan-virtio lib32-vulkan-mesa-layers lib32-vulkan-mesa-implicit-layers
```

pacman removes only the packages these replace: nothing else on the system
loses a dependency, or it refuses the whole transaction and changes nothing.

If the desktop does not start, do it from a text console (Ctrl+Alt+F3).

## Tested during the build

`check()` runs in the CI on every build, and a package that fails it is not
published:

1. **No LLVM from the system.** No library in the package may link
   `libLLVM`.
2. **The drivers load.** RADV and ANV run on simulated GPUs (Mesa's
   `drm-shim`, no hardware needed), lavapipe on the CPU; each must report
   this exact version. OpenGL on simulated older NVIDIA (GeForce 6, 200, 600,
   10) and AMD (X1000, HD 4000, HD 6000) GPUs must come from their own
   driver, nouveau, r300 or r600, and not fall back to llvmpipe. i915 and svga
   have no simulated GPU: they are built, not run.
3. **They compile real shaders.** shader-db compiles its 8,539 shaders on each
   simulated GPU (13,504 programs on Intel, which compiles some shaders in more
   than one variant); a crash, or fewer than 8,000 shaders, fails the build.
4. **Performance control.** The code generated for those shaders (size,
   registers, instructions, cycles, spills) is compared with
   [`shaderdb-baseline.txt`](mesa-big/shaderdb-baseline.txt), the numbers of
   the last published release. Anything more than 2% worse, or any new spill,
   is reported as a warning in the build log, to be looked at before the
   release goes to stable.

`lib32-mesa-big` runs what a 32-bit game does first, with a small 32-bit
program built in its `check()` ([`test-lib32.c`](lib32-mesa-big/test-lib32.c)):
OpenGL through EGL on llvmpipe and Vulkan on lavapipe, which must report the
static LLVM, OpenGL on the same simulated NVIDIA and AMD GPUs as `mesa-big`,
and Vulkan on simulated AMD and Intel GPUs, which must report this exact
version. It also
fails if any library links `libLLVM`, or if anything outside `/usr/lib32` ends
up in the package.

## Updating to a new release

Nobody updates it by hand. Two workflows keep it in step, as the
[big-kernel](https://github.com/biglinux/big-kernel) watchers do:

- **[Follow Mesa and LLVM](.github/workflows/follow-mesa.yml)**, every six
  hours, in the image the packages are built in. When archive.mesa3d.org has a
  newer stable Mesa (the `.0` of a new series included) or GitHub a newer LLVM
  release of the same major, it moves **both** PKGBUILDs together: downloads
  the tarballs and checks their signatures against the release managers' keys
  in [`mesa-big/keys/pgp`](mesa-big/keys/pgp), and nothing else; regenerates
  the NVK crate list and the venus-protocol version (`_venusver`, a git
  source put where Mesa's `subprojects/venus-protocol.wrap` would clone it)
  from the new Mesa, and the checksums; sets `pkgrel` back
  to 1 and commits. The CI does not import keys, so the PKGBUILDs pin the
  tarballs by checksum: this is where the signatures are checked.
- **[Build what testing lacks](.github/workflows/build-mesa.yml)**, every half
  hour: sends each package to be built for testing while its PKGBUILD is ahead
  of biglinux-testing. A build that does not get published is sent again
  after half an hour, up to three attempts in all; the third failure fails the
  workflow, so GitHub mails it.

The build in testing is the gate: a release that does not build, or fails
`check()`, is never published.

`mesa-big` links `libSPIRV-Tools.so` (and `lib32-mesa-big` its 32-bit twin),
whose file name carries no version. Each PKGBUILD records, in `_spirvtools`,
the version from Manjaro stable it was built against; when Manjaro moves it,
the watcher rebuilds that package (`pkgrel + 1`).

**What is left to a person:**

- **A new LLVM major** (24, 25, ...): the watcher opens an issue instead,
  since a Mesa release may not support it yet. Set `_llvmver` in both
  PKGBUILDs and run `updpkgsums` in each directory.
- **A failed update** (a download, a signature, the checksums) also opens an
  issue. A bad signature means a tarball not signed by a known release
  manager: find out why before adding any key to `keys/pgp`.
- **Moving a release from testing to stable.**
- **The shader-db baseline:** once a release is published, copy its
  `src/shaderdb-summary.metrics` over `shaderdb-baseline.txt`, so the next
  release is compared with it.

To update by hand, change the same values and check the signatures the same
way:

```bash
gpg --import mesa-big/keys/pgp/*.asc
gpg --verify mesa-26.2.6.tar.xz.sig mesa-26.2.6.tar.xz
```

## Building it yourself

```bash
git clone https://github.com/biglinux/big-mesa
cd big-mesa/mesa-big
makepkg -s
cd ../lib32-mesa-big     # needs the multilib repository
makepkg -s
```

LLVM is built first, then Mesa, then the tests run. Each LLVM compile job
needs about 1.5 GB of memory; on a desktop, limit the jobs to keep it usable:

```bash
MESA_BIG_JOBS=4 nice makepkg -s
```

Each needs about 7 GB of free disk space. Then:

```bash
sudo pacman -U mesa-big/*.pkg.tar.zst lib32-mesa-big/*.pkg.tar.zst
```

### How the official packages are built

Official packages are built by the BigLinux CI
([build-package](https://github.com/biglinux/build-package)), which builds
the directory it is asked for (`pkgbuild_dir: mesa-big` or
`pkgbuild_dir: lib32-mesa-big`).

```
big-mesa/
├── .github/
│   ├── workflows/               # follow Mesa and LLVM; build what testing lacks
│   └── scripts/                 # the watcher and its tests
├── mesa-big/
│   ├── PKGBUILD                 # Mesa, LLVM, the build and its tests
│   ├── shaderdb-baseline.txt    # shader-db numbers of the last release
│   └── keys/pgp/                # Mesa and LLVM release managers' keys
└── lib32-mesa-big/
    ├── PKGBUILD                 # the same, for i686
    └── test-lib32.c             # check(): OpenGL and Vulkan from a 32-bit program
```

---

## Roadmap

- [x] mesa-big 26.2.5 — upstream stable, static LLVM 23.1.4, tested on simulated GPUs
- [x] **lib32-mesa-big** — the 32-bit libraries, for Steam and Wine, with their own static LLVM
- [x] Selectable in the BigLinux Driver Manager
- [ ] Validation on Intel (Arrow Lake) and AMD machines
- [ ] **opencl-mesa-big** — Rusticl, with its own Clang built in
- [ ] A `-debug` package, for useful backtraces when a driver crashes
- [ ] gamescope frame limiter patch
- [ ] Faster builds, only if measured: `-O3`, `x86-64-v3`, profile-guided optimisation
- [x] New Mesa and LLVM releases picked up, checked and built for testing automatically
- [ ] Published benchmarks against Manjaro's mesa on the same hardware

Claims about speed will be made here with numbers, once the benchmarks exist.

## Credits and licenses

- **Mesa** — the Mesa developers; MIT and other permissive licenses
  (`/usr/share/licenses/mesa-big/license.rst`).
- **LLVM** — the LLVM project; Apache-2.0 with LLVM exception
  (`/usr/share/licenses/mesa-big/LLVM-LICENSE.TXT`).
- **shader-db** — used only in the build's tests, not shipped.
- The packaging follows Arch Linux's `mesa` PKGBUILD (Jan Alexander Steffens,
  Laurent Carlier and contributors), including the NVK crate list.
- This repository: MIT, see [LICENSE](LICENSE).
