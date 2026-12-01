#!/bin/bash
# Build the initrd that boots moult/Chameleon images: aufs stack of basesfs,
# kernel-modules sfs, extra sfs and a save layer, then switch_root into it.
#
#   initrd/build-initrd.sh [OUTPUT]          (as root; default ./initrd-moult)
#
# Made from: rootfs/ (the boot script system-init, derived from James
# Budiono's Fatdog/Bulldog init, GPL v3+), Debian's static busybox, and
# optional disk tools copied from this machine with their libraries.
# Settings (environment):
#   BUSYBOX=/path      a static busybox to use (default: Debian's busybox-static,
#                      downloaded with apt-get, not installed)
#   TOOLS="..."        extra tools to copy in if this machine has them
#                      (add "wpa_supplicant wpa_cli" for net=wpa boots: +15 MB)
#                      (default below; TOOLS= for the smallest initrd)
#   MICROCODE=no       leave out early CPU microcode (default: include
#                      /usr/lib/firmware/{intel,amd}-ucode if installed)
set -euo pipefail
HERE=$(dirname "$(readlink -f "$0")")
OUT=$(readlink -f "${1:-initrd-moult}")
TOOLS=${TOOLS-"cryptsetup lvm dmsetup mdadm e2fsck fsck.fat ntfs-3g mount.cifs setfont"}
[ "$(id -u)" = 0 ] || { echo "run as root (device nodes, file owners)" >&2; exit 1; }
for c in cpio mksquashfs ldd; do command -v $c >/dev/null || { echo "needs $c" >&2; exit 1; }; done

W=$(mktemp -d); trap 'rm -rf "$W"' EXIT
T=$W/root
mkdir -p "$T"/{dev,proc,sys,tmp,run,mnt,root,etc,usr/bin,usr/lib,usr/lib64,usr/share,var/log}
ln -s usr/bin "$T/bin"; ln -s bin "$T/sbin"; ln -s bin "$T/usr/sbin"
ln -s usr/lib "$T/lib"; ln -s usr/lib64 "$T/lib64"
ln -s sbin/system-init "$T/init"
mknod -m 600 "$T/dev/console" c 5 1; mknod -m 666 "$T/dev/null" c 1 3
cp -a "$HERE/rootfs/." "$T/"

# busybox: every applet as a link
if [ -z "${BUSYBOX:-}" ]; then
	(cd "$W" && apt-get download -q busybox-static >/dev/null 2>&1) \
		|| { echo "no busybox-static package here: set BUSYBOX=/path/to/static/busybox" >&2; exit 1; }
	dpkg-deb -x "$W"/busybox-static_*.deb "$W/bb"
	BUSYBOX=$(find "$W/bb" -type f -path "*bin/busybox" | head -1)   # bin/ or usr/bin/, by release
fi
file -L "$BUSYBOX" | grep -q 'statically linked' || { echo "$BUSYBOX is not static" >&2; exit 1; }
install -m 755 "$BUSYBOX" "$T/usr/bin/busybox"
applets=$("$T/usr/bin/busybox" --list)
for a in ash mount losetup switch_root mdev modprobe setsid cttyhack loadkmap; do
	grep -qx "$a" <<<"$applets" || { echo "busybox lacks the $a applet" >&2; exit 1; }
done
for a in $applets; do [ -e "$T/usr/bin/$a" ] || ln -s busybox "$T/usr/bin/$a"; done

# optional tools, replacing busybox's version where both exist
copy_bin() {   # $1 = path on this machine; copies it and every library it needs
	local f lib
	f=$(readlink -f "$1")
	rm -f "$T/usr/bin/$(basename "$1")"
	install -m 755 "$f" "$T/usr/bin/$(basename "$1")"
	for lib in $(ldd "$f" 2>/dev/null | grep -o '/[^ ]*'); do
		[ -e "$T$lib" ] && continue
		mkdir -p "$T$(dirname "$lib")"
		cp -L "$lib" "$T$lib"
	done
}
pick() {   # the tool's real program: never a busybox link; on dpkg systems, only
	# files a package owns (stray static copies from older initrds are skipped)
	local d p
	for d in /usr/sbin /usr/bin /sbin /bin; do
		p=$d/$1
		[ -x "$p" ] || continue
		[ "$(basename "$(readlink -f "$p")")" = busybox ] && continue
		command -v dpkg >/dev/null && ! dpkg -S "$p" >/dev/null 2>&1 && continue
		echo "$p"; return
	done
}
# blkid (util-linux): finds devices by LABEL/UUID; Debian's busybox has none
p=$(pick blkid); [ -n "$p" ] || { echo "needs blkid (util-linux)" >&2; exit 1; }
copy_bin "$p"
# guess_fstype was a Bulldog busybox patch; blkid gives the same answer
printf '#!/bin/sh\nblkid -o value -s TYPE "$1" 2>/dev/null\n' > "$T/usr/bin/guess_fstype"
chmod 755 "$T/usr/bin/guess_fstype"
for t in $TOOLS; do
	p=$(pick "$t")
	[ -n "$p" ] || { echo "  (no packaged $t on this machine: left out)"; continue; }
	copy_bin "$p"; echo "  + $t"
done
[ -e "$T/usr/bin/fsck.fat" ] && ln -sf fsck.fat "$T/usr/bin/dosfsck"
[ -e "$T/usr/bin/lvm" ] && [ -f /etc/lvm/lvm.conf ] && mkdir -p "$T/etc/lvm" && cp /etc/lvm/lvm.conf "$T/etc/lvm/"

# empty sfs that stands in when there is no kernel-modules sfs
mkdir "$W/empty"; mksquashfs "$W/empty" "$T/usr/share/blank.sfs" -quiet -no-progress -noappend >/dev/null

# early microcode: the kernel reads it from this uncompressed cpio
if [ "${MICROCODE:-yes}" != no ]; then
	mkdir -p "$T/kernel/x86/microcode"
	[ -d /usr/lib/firmware/intel-ucode ] && cat /usr/lib/firmware/intel-ucode/* > "$T/kernel/x86/microcode/GenuineIntel.bin"
	ls /usr/lib/firmware/amd-ucode/*.bin >/dev/null 2>&1 && cat /usr/lib/firmware/amd-ucode/*.bin > "$T/kernel/x86/microcode/AuthenticAMD.bin"
	rmdir "$T/kernel/x86/microcode" 2>/dev/null && rmdir -p "$T/kernel/x86" 2>/dev/null || true
fi

# self-check: the boot script parses with this busybox
"$T/usr/bin/busybox" ash -n "$T/usr/bin/system-init"
"$T/usr/bin/busybox" ash -n "$T/usr/bin/coldplug.sh"

(cd "$T" && find . | LC_ALL=C sort | cpio -o -H newc --owner=0:0 --quiet) > "$OUT"
echo "$OUT  $(du -h "$OUT" | cut -f1)"
