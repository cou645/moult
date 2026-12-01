# The moult initrd

The small start-up system the kernel runs first. It finds your layer files,
stacks them with aufs (base layer, kernel modules, extra layers, save layer
on top) and hands over to the system's own `/sbin/init`.

    sudo initrd/build-initrd.sh /boot/initrd-moult

## What it is made of

- `rootfs/usr/bin/system-init`: the boot script. It started as the init of
  James Budiono's Fatdog64 / Bulldog Linux initrd (April 2023, GPL v3 or
  later) and was modified for Chameleon trixie and moult. Every change is in
  `patches/system-init.diff`:
  - merged /usr: `/lib` is `usr/lib`, like Debian today
  - `extrasfs=`, `extrasfs1=`, `extrasfs2=` … stack extra layer files at boot
  - a loud warning when a kernel-modules layer doesn't match the running kernel
  - `kernel-modules=` accepted as another spelling of `kernelmodules=`
  - with no `newinit=`, it hands over to the new system's `/sbin/init`
    (the Bulldog initrd started its own small system instead)
- `rootfs/usr/bin/coldplug.sh`: loads drivers for the hardware it finds
  (James Budiono, GPL v3 or later; unchanged).
- `rootfs/usr/lib/boot`: keyboard layouts and console fonts for `pkeys=`.
- Debian's static busybox (1.37), downloaded by the build script.
- From the build machine, only if a package installed them: blkid (needed),
  and cryptsetup, lvm, dmsetup, mdadm, e2fsck, fsck.fat, ntfs-3g, mount.cifs
  and setfont, each with the libraries it needs.
- Early CPU microcode from `/usr/lib/firmware/{intel,amd}-ucode`, if installed.

None of the Bulldog programs (its busybox, dropbear, VNC, Wi-Fi tools, its
own init and start-up scripts) are included.

## Build settings

| Setting | Effect |
|---|---|
| `BUSYBOX=/path` | use this static busybox instead of downloading Debian's |
| `TOOLS="e2fsck fsck.fat"` | choose the optional tools; `TOOLS=` for the smallest initrd |
| `TOOLS="cryptsetup lvm dmsetup mdadm e2fsck fsck.fat ntfs-3g mount.cifs setfont wpa_supplicant wpa_cli"` | the defaults plus Wi-Fi, for `net=wpa…` network boots (about 15 MB more) |
| `MICROCODE=no` | leave out CPU microcode |

## Boot parameters used most

    basesfs=direct:device:nvme0n1p2:boot/base.sfs
    kernelmodules=direct:device:nvme0n1p2:boot/kernel-modules-6.18.63.sfs
    extrasfs1=device:nvme0n1p2:boot/desktop.sfs
    savefile=direct:device:nvme0n1p2:save
    newinit=/sbin/init

Devices can also be given as `label:NAME` or `uuid:UUID`. The full list
(encrypted saves, network boot, shells for troubleshooting: `earlyshell`,
`lateshell`, `showerr`, `debuginitrd`) is at the top of `system-init`.

## What the kernel needs

squashfs, loop, aufs and the driver for the disk holding the layer files
must be built into the kernel, or be in the initrd. Everything else can come
from the kernel-modules layer.

## Not supported in this build

- `posixovl` (no Debian package)
- old cryptoloop-encrypted files (`crypt`, needed losetup-klibc); LUKS
  (`dmcrypt`) works when cryptsetup is included
- a tool the build machine doesn't have from a package is left out; the
  build prints which ones
