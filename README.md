# Pixel to Mac Transfer

Mounts an Android phone's storage (built for a Pixel) as a normal Finder drive:
browse, preview, copy both ways, edit, rename, create folders, delete. It
mounts automatically when you plug the phone in and unmounts when you unplug it.

No kernel extension and no macFUSE. A small local WebDAV bridge
(`pixel_dav.py`, Python standard library only, listens on 127.0.0.1 only) is
mounted by Finder itself and reads/writes the phone through `adb`.
Requires macOS and the system `python3`.

## Install
1. On the phone: Settings > About phone > tap **Build number** 7 times, then
   Settings > System > Developer options > **USB debugging** ON.
2. Double-click **Install Auto-Mount.command**. It downloads Google's `adb`
   (platform-tools) if missing, copies the program to
   `~/Library/Application Support/Pixel to Mac Transfer`, and registers a
   background login item. Allow it if macOS asks about background items.
3. Plug in the phone, unlock it, choose **File transfer** in the USB
   notification, and tap **Allow** on the USB-debugging prompt.

The drive appears in Finder's sidebar under Locations as **Phone.localhost**.
(Finder names web-style drives after their address. It won't show in the
"Network" list.)

Remove everything with **Uninstall Auto-Mount.command**.

## Manual use (optional)
    ./pixel-to-mac-transfer start [--readonly]
    ./pixel-to-mac-transfer stop

## Safe mode
Create an empty file named `readonly` in
`~/Library/Application Support/Pixel to Mac Transfer/` and replug the phone.

## Notes
- Deleting from Finder is **permanent** (no Trash on the phone).
- Only shared storage (`/sdcard`) is exposed; Android blocks `Android/data`.
- Copies stream through adb with a size check; a short write is removed.
- Copied photos and videos are indexed on the phone right away, so Google
  Photos and Gallery see them without a restart.
- macOS `._*` / `.DS_Store` files stay in RAM, never written to the phone.
- Any process on your Mac can reach 127.0.0.1:8765 while it runs.
- One phone at a time. Other apps (Drive, Dropbox, Android File Transfer) don't interfere.

See `TROUBLESHOOTING.txt` if it won't connect, and `NOTES.md` for design notes and history.
