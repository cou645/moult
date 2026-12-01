# moult

Build a Linux operating system as a stack of layers.

You describe an image in a short TOML file: a seed (a minimal distro root),
then layers that each add packages, files or commands. moult builds every
layer in a bubblewrap sandbox, keeps only what that layer changed, and packs
it as a squashfs file. A layer whose inputs haven't changed is never rebuilt,
and layers that don't depend on each other build at the same time.

Works with Debian, Ubuntu, Arch Linux, CachyOS and Fedora.

## Why "moult"?

Puppy Linux was built with woof, and the puppy grew into Fatdog. moult is
what the dog does next: dogs moult their coat, and chameleons shed their
skin, a piece at a time, with the new one already there underneath. That is
how moult builds a system: one layer at a time, each replaceable on its own,
instead of rebuilding everything. It replaces woof and remastering for the
Chameleon trixie system. Its images boot with moult's own initrd
(`initrd/`), whose boot script started as Fatdog64's and was modified.

## A desktop, ready to build

`images/desktop.toml` is a light Debian 13 desktop: Openbox with a panel,
login screen, Wi-Fi, Bluetooth, sound and Firefox. Its packages are plain
lists, one per line, in `images/desktop/*.lst`: edit them to make it yours.

    ./moult.py lock desktop
    ./moult.py build desktop
    ./moult.py flatten desktop --top apps    # → base.sfs of the whole desktop

Login: `moult` / `moult` (change it after the first login).

## Quick start (as root)

    ./moult.py plan  images/trixie-mini.toml     # what will be built
    ./moult.py lock  images/trixie-mini.toml     # pin exact package versions
    ./moult.py build images/trixie-mini.toml     # build the layers
    ./moult.py shell images/trixie-mini.toml     # look around inside (changes vanish)
    ./moult.py flatten images/trixie-mini.toml   # one squashfs of the whole image

Needs: Python 3.11+, bubblewrap 0.11+, squashfs-tools, tar, zstd, and
debootstrap for Debian images. Everything is stored in `/var/cache/moult`
(set `MOULT_STORE` to use another drive).

To boot the result, build the initrd once: `initrd/build-initrd.sh OUTPUT`
(see `initrd/README.md`).

The full manual is `docs/moult-manual.html` (or `docs/Moult-User-Manual.pdf`).

Copyright © 2026 Marcos M Contant. CHAMELEON-AI-AGENT LTD.

moult is free software under the GNU General Public License, version 3 or
(at your option) any later version. See `LICENSE`.

If moult is useful to you, you can support its development at
<https://buymeacoffee.com/stemsee>.
