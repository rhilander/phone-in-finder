# Developer notes

Background for anyone changing the code. For user help, see
`TROUBLESHOOTING.txt`.

## Goal
View, copy, edit, rename and delete files on a Pixel directly in macOS
Finder, mounting automatically on plug-in with no Terminal use. It replaces
OpenMTP.

## Design
- **No kernel extension.** macFUSE isn't needed. `pixel_dav.py` is a WebDAV
  server using only the Python standard library. It listens on
  127.0.0.1:8765, and Finder mounts it natively.
- **adb, not MTP.** It reads and writes the phone over USB debugging, so MTP
  apps (Google Drive, Dropbox, Android File Transfer) don't interfere.
- **Only `/sdcard`** is exposed (`--root` changes it). Android blocks
  `Android/data`.
- **Safe writes.** Uploads stream through `adb shell cat >` into a hidden
  `.pixeldav-part-<name>` file next to the target, are checked by size, and
  are only then renamed (`mv -f`) to the real name. A short or cut-off upload
  is deleted, and an existing file with the same name is left untouched.
  The `.pixeldav-part-` files are hidden from Finder. If the server or phone
  dies mid-copy one can be left behind; it's safe to delete.
- **Cut-off uploads are errors.** If the Mac's upload stream ends early
  (connection dropped), the request fails instead of the partial data being
  saved as if it were the whole file.
- **Photos sees new files right away.** adb writes files straight to storage,
  which skips Android's media database (MediaStore), so Google Photos and
  Gallery wouldn't notice them until Android rescanned on its own or Photos
  was force-closed. MTP tools like OpenMTP don't have this problem because MTP
  goes through MediaStore. After every copy, move, rename or delete,
  `MediaScanner` sends the `MEDIA_SCANNER_SCAN_FILE` broadcast for each changed
  path (`am broadcast ... -d file:///storage/emulated/0/...`). It runs on a
  background thread, batches bursts into one `adb shell` call about half a
  second after the last change, and ignores errors, so it never slows or fails
  a copy.
- **Only finished files are scanned.** Finder copies a file in two steps: it
  creates an empty placeholder, then uploads the real data. Scanning too early
  let Google Photos register empty or half-written files, which could leave
  its backup stuck with a few items left. Now a path is scanned only when no
  upload to it is running and it has been left alone for 2 seconds
  (`MediaScanner.QUIET`); empty placeholder uploads aren't scanned at all; and
  hidden names (starting with `.`), Office `~$` lock files and temporary
  names (`.tmp`, `.part`, `.partial`, `.crdownload`, `.download`, `.swp`) are
  never scanned. The broadcast is officially deprecated but still works on Android 16
  (scrcpy uses it too); `cmd media_scanner` and the `scan_file` content call
  don't work across all versions. `--no-media-scan` turns it off.
- **No Mac clutter on the phone.** Finder's `._*` and `.DS_Store` files are
  kept in RAM and never written to the phone.
- **Caching.** Folder listings are cached for 3 seconds, and any change clears
  the cache.
- **Deletes are permanent** because WebDAV has no Trash. A `readonly` flag file
  (or `--readonly`) blocks all changes.
- **Testing without a phone.** `pixel_dav.py --local DIR` serves a local
  folder through `LocalBackend` instead of `AdbBackend`.

## Files
- `pixel_dav.py`: the server (`AdbBackend`, `LocalBackend`).
- `pixel-to-mac-transfer`: the bash CLI:
  `setup | start [--readonly] | stop | status | watch | install | uninstall`.
  `watch` polls `adb get-state` every 4 seconds, mounts on plug-in, unmounts
  on unplug, and sends notifications.
- `Install Auto-Mount.command` and `Uninstall Auto-Mount.command`:
  double-click wrappers for `install` and `uninstall`.
- `vendor/` (not committed): Google's platform-tools, downloaded by `setup`.

## How install works
`install` downloads adb if it's missing. It copies the program into
`~/Library/Application Support/Pixel to Mac Transfer/` and registers the
LaunchAgent `com.pixeltomac.transfer`, which runs `watch`. It runs from that
copy because macOS can block background programs from reading `~/Downloads`.
It also removes the old `com.pixelfinder.watch` agent and the `PixelFinder`
folder from the earlier name. Logs go to `watch.log` and `server.log` in that
folder.

## Decisions and history
- Renamed from "Pixel Finder" to "Pixel to Mac Transfer".
- Mounted as `http://Phone.localhost:8765/`, so Finder shows
  "Phone.localhost". macOS resolves `*.localhost` to this Mac without any
  `/etc/hosts` change, but Finder always labels the volume with the host name.
  A lookup that named the drive after the phone model was added, then removed
  on request.
- It shows under Locations in the Finder sidebar, not in the "Network" list.
- Fixed: a stale server could hold the port. `stop_server` now also runs
  `pkill -f pixel_dav.py`.
- Repo setup: uploaded through the GitHub website, which dropped the
  `.gitignore` and the executable bits. Both were fixed afterwards. Commits use
  the GitHub noreply address. No license for now.

## Testing status
- Tested on a real Pixel: it mounts and browses.
- Tested with curl against `LocalBackend`: GET, PUT, ranges, COPY, MOVE, MKCOL,
  DELETE, LOCK, chunked uploads and junk-file handling.
- Media scan: tested with a fake `adb`/`am` (correct commands, batching,
  junk files skipped, odd characters encoded).
- Finished-files-only scanning and hidden-temp-file uploads: tested with a fake
  `adb` that runs commands on a local folder. Empty placeholder not scanned;
  slow uploads scanned once, about 2 s after they end; a second upload to the
  same file holds the scan; temp and hidden names never scanned; `._*` and
  `.DS_Store` never reach the phone; uploads dropped mid-way (Content-Length
  and chunked) leave the old file intact and no leftovers.
- **Not yet tested:** large copies on a real phone, and a fresh re-install
  after the "Phone" rename. Media scan on a real phone is untested: that
  Google Photos picks up copied photos without a restart, that deleted or
  moved files leave Photos, and how it behaves on the older Pixel XL. Also
  untested on a real phone: whether the "backup stuck with ~12 left" problem
  is gone after the finished-files-only change (2026-12), and whether deleting
  a whole folder clears its photos from Photos (only the folder path is
  scanned, not each file inside it).
