# Phone in Finder

Shows an Android phone's storage as a normal drive in the macOS Finder:
browse, preview, copy both ways, edit, rename, create folders, delete. It
mounts by itself when you plug the phone in and unmounts when you unplug it.

> **Tested on Google Pixel phones. Shared as-is and not actively maintained.**
> Other Android phones may well work, since it only uses Android's standard
> USB debugging, but they haven't been tested. Forks are welcome: if it
> doesn't work on your phone, feel free to fork it and build it out for
> your needs.

No kernel extension and no macFUSE. A small local WebDAV bridge
(`phone_dav.py`, Python standard library only, listens on 127.0.0.1 only) is
mounted by Finder itself and reads and writes the phone through Google's `adb`
tool. Mac only.

## 1. Turn on USB debugging on the phone
Menu names vary a little between brands; use the search box in Settings if
you can't find something.

1. Open **Settings > About phone** and tap **Build number** 7 times until it
   says you're a developer. On some phones Build number is inside
   **Software information** or **Version**.
2. Open **Developer options**. It's usually in **Settings > System**, or at
   the bottom of the main Settings list.
3. Turn on **USB debugging**.
4. Still in Developer options, set **Default USB configuration** to
   **File transfer**. Otherwise many phones switch USB mode a few seconds
   after being plugged in, which briefly disconnects them and makes
   connecting slower.

## 2. Install on the Mac
Open **Terminal** (in Applications > Utilities), paste this line and press
Return:

    curl -fsSL https://raw.githubusercontent.com/rhilander/phone-in-finder/main/install.sh | bash

It downloads the app and Google's `adb` (about 15 MB), installs them in
`~/Library/Application Support/Phone in Finder` and adds a background login
item. Allow it if macOS asks about a background item. If macOS asks to
install the "command line developer tools", click Install, then run the line
again (they provide `python3`).

Prefer not to use Terminal? Download the ZIP from the green **Code** button,
unzip it and double-click **Install Phone in Finder.command**. macOS may say
it's from an unidentified developer: right-click it, choose **Open**, then
**Open** again.

## 3. Plug in the phone
Unlock it, and tap **Allow** on the "Allow USB debugging?" prompt (tick
"Always allow from this computer"). If the phone asks what the USB connection
is for, choose **File transfer**.

The phone appears in Finder's sidebar under **Locations** as
**Phone**. (It won't show in the "Network" list.)

## Uninstall

    curl -fsSL https://raw.githubusercontent.com/rhilander/phone-in-finder/main/install.sh | bash -s uninstall

Or double-click **Uninstall Phone in Finder.command** from the ZIP.

## Good to know
- Deleting from Finder is **permanent** (there's no Trash on the phone).
- Only shared storage (`/sdcard`: Photos, Downloads, and so on) is shown.
  Android blocks `Android/data`.
- Copies are checked by size, and a cut-off copy never replaces a file.
- **Copy up to 512 files at a time.** macOS can stop bigger batches part-way
  with a misleading "permission" error, so the app stops them at the start and
  tells you.
- While files are being copied to the phone, files already on it can't be
  opened, previewed or copied to the Mac. Wait for the copy to finish.
- Files that aren't copied stay where they were on your Mac. New files are
  refused when the phone has less than 1 GB free.
- Drag to copy, rather than Cmd-drag to move, for anything irreplaceable:
  copying never deletes the original.
- Copied photos and videos are indexed on the phone right away, so Google
  Photos and Gallery apps see them without a restart.
- macOS `._*` / `.DS_Store` files stay on the Mac and are never written to the
  phone.
- One phone at a time. If several are plugged in, the first one that's ready
  is used.
- Any program on your Mac can reach 127.0.0.1:8765 while the phone is mounted.
- Other apps (Google Drive, Dropbox, Android File Transfer) don't interfere.

## Safe mode (read-only)
Create an empty file named `readonly` in
`~/Library/Application Support/Phone in Finder/` and replug the phone.

## Manual use (optional)
From the downloaded folder:

    ./phone-in-finder start [--readonly]
    ./phone-in-finder stop

See `TROUBLESHOOTING.txt` if it won't connect, and `NOTES.md` for design notes
and history.

## Licence
MIT. See `LICENSE`. Free to use, change and share, with no warranty.
