# Developer notes

Background for anyone changing the code. For user help, see
`TROUBLESHOOTING.txt`.

## Goal
View, copy, edit, rename and delete files on an Android phone directly in
macOS Finder, mounting automatically on plug-in with no Terminal use. It
replaces OpenMTP. Built and tested on Google Pixels.

## Public release (2026-12)
Shared free on GitHub under the MIT licence, as-is and not actively
maintained. The aim is close to zero maintenance: no per-brand fixes, no
promised support. People with other phones are invited to fork it. Only
general changes that help every phone are made here. On GitHub, Issues are on (problem
reports welcome, no promise of replies) and pull requests are limited to
collaborators.

## Design
- **No kernel extension.** macFUSE isn't needed. `phone_dav.py` is a WebDAV
  server using only the Python standard library. It listens on
  127.0.0.1:8765, and Finder mounts it natively.
- **adb, not MTP.** It reads and writes the phone over USB debugging, so MTP
  apps (Google Drive, Dropbox, Android File Transfer) don't interfere.
- **Only `/sdcard`** is exposed (`--root` changes it). Android blocks
  `Android/data`.
- **Safe writes.** Uploads stream through `adb shell cat >` into a hidden
  `.phonedav-part-<name>` file next to the target, are checked by size, and
  are only then renamed (`mv -f`) to the real name. A short or cut-off upload
  is deleted, and an existing file with the same name is left untouched.
  The `.phonedav-part-` files (and `.pixeldav-part-` from older versions)
  are hidden from Finder. If the server or phone
  dies mid-copy one can be left behind; it's safe to delete.
- **Cut-off uploads are errors.** If the Mac's upload stream ends early
  (connection dropped), the request fails instead of the partial data being
  saved as if it were the whole file.
- **Failed uploads.** The aim is that anything not copied simply stays where
  it was on the Mac, with nothing misleading left on the phone. Finder decides
  whether to delete the original of a *moved* file, and it can only do that
  right if it hears about errors. macOS uploads a file when it is closed, and
  `webdav_vnop_close` in Apple's published webdavfs source ignores the result
  of `webdav_vnop_close_locked`, so errors at that point are lost. So files
  are refused before their data is sent wherever possible:
  - Creating a file is refused when the phone has under 1 GB free
    (`RESERVE`), and Finder is told that much less space is available.
  - Streamed files (`X-Expected-Entity-Length`) of 64 MB or more that won't
    fit are refused before their data is sent.
  - After a failed upload its empty file is deleted and new files are refused
    for 60 s (`PAUSE`), so Finder stops at the next file.
  - Remaining risk, for moves only (Cmd-drag): one file failing at the last
    moment (cable pulled, or a file over about 1 GB that doesn't fit). A plain
    drag is a copy and never deletes the original. For a short time (PR 14)
    the app kept such files in `~/Phone in Finder - not copied`; removed
    on request because it wasn't intuitive.
- **Previews must not be read during a copy** (the "you don't have permission
  to access some of the items" error). On a real Mac (2026-12-29) copies
  stopped after 532, 529 and 460 files; the server had no errors, and the
  system log showed `pwrite` failing with "Operation not permitted" inside
  macOS. What fits the logs and Apple's published webdavfs source:
  - `webdavfs_agent` keeps the last 512 opened files cached for an hour
    (`WEBDAV_MAX_OPEN_FILES`, `FILE_CACHE_TIMEOUT`).
  - Finder reads the start of each copied photo for a preview, then stops.
    macOS marks that cache file append-only (`UF_APPEND`).
  - Once the cache is full, the oldest entries are dropped. When the first
    marked one goes, the next write is refused. In the first run, the 22nd file
    was the first with a cut-off preview, and the 533rd file failed. The last
    step (why the mark carries over) isn't visible in the source.
  So while files are being copied, reads over 16 KB get "423 Locked"
  (`copying`), and nothing gets marked. The server also tracks what macOS has
  cached (`opened`). If files looked at *earlier* would still cause the
  problem, the copy is stopped at the start with a pop-up, and the watcher
  mounts the drive again, which empties the cache (`.refresh`).
  That pop-up came up too often: opening the folder after a copy makes Finder
  load a preview of every photo in it (about 100 cut-off reads a minute in the
  log), which marks them all. So files up to 32 MB (`WHOLE_READ`) are now
  fetched from the phone first and sent in one go, which is usually over before
  Finder closes the file. Bigger ones (videos) can still get marked; if
  so, the drive is refreshed quietly once nobody has touched the Mac for
  5 minutes (`ask_quiet_refresh`), unless a file on it is open.
  Even 3 marked files stopped copies of 1,144 and 1,231 (2026-12-29 and 30),
  and opening the folder was enough to mark them. Serving
  `/.ql_disablethumbnails`, which macOS looks for, didn't stop the previews.
  So the server now repairs marked files (`repair`): it reads each one in full
  through the mounted drive. According to the webdavfs source macOS then asks
  for the missing part and clears the mark (`webdav_requestqueue.c`). This
  runs a few seconds after previews stop and while Finder makes a batch's empty
  files; the copy waits up to 40 s for it (`REPAIR_WAIT`).
  macOS's privacy protection doesn't let the background server read files on a
  network drive ("System Policy: cat deny file-read-data" in the system log),
  and doesn't ask the user either; the same read works from Terminal. So
  `install` builds a small app, "Phone in Finder Helper" (`build_helper`), that
  does the reading, because macOS asks the user about apps. The server lists
  the files in `.repair-list`, and the helper answers in `.repair-done`.
  If two runs in a row repair nothing, for example because the user said no,
  copies are stopped at their first file instead (`_stuck`), with the pop-up.
- **No limit on the number of files per copy.** For a day in 2026-12 batches
  over 512 were refused, before the cause above was known. Removed on request.
  Going past 512 works as long as the oldest files in macOS's cache aren't
  partly read: in the first failed run, files 513 to 532 took the places of
  clean ones without trouble. The Mac is kept awake (`caffeinate`) while files
  are being copied. Copies of 1,144, 1,231, 1,285 and 1,483 files worked on a real Mac.
- **Crashes of macOS's own WebDAV program** (Finder error -8062). On
  2027-01-02 a copy of 3,913 files stopped after 2,448. The server had no
  errors; the system log showed `webdavfs_agent` killed ("pac violation"), and
  macOS dropped the drive. The crash report points at the end of
  `network_seqwrite_manager`, releasing its message port. In Apple's published
  source (`webdav_network.c`) that runs at the same time as
  `cleanup_seq_write` in another thread, which releases the other end of the
  same port, once per uploaded file. So it looks like a rare timing bug in
  macOS (once in about 7,600 files here) that the server can't prevent.
  Instead it recovers: while a copy is unfinished, `check_mount` looks every
  5 s whether the drive is still mounted. If it went away, `recover` removes
  every file of the copy that has no data (also if fewer than 5, or the one
  being sent), has the watcher mount the drive again, and a pop-up says to copy
  again and choose Skip. Empty files must be gone first, or Skip would leave
  them empty. Ejecting the drive when nothing is being copied is left alone.
- **How Finder copies a batch** (seen in the same log): it first makes an empty
  file for *every* item, then for each one deletes it, makes it again and
  sends the data. So a copy that stops leaves empty files for everything it
  didn't reach; this may also be where an earlier report of 77 empty files came
  from. When nothing has happened for 3 minutes (10 s after refusing a
  batch), those are removed from the phone (`clean_leftovers`), only if
  still empty and only if there are 5 or more. The names are also written to
  `.unfinished-<serial>` as they are made (`remember`). If the server is stopped
  first (phone unplugged, app reinstalled), the next start removes the ones
  that are still empty (`finish_last`) before the drive is mounted, and a pop-up
  says how to finish. On 2027-01-02 an install during a copy left 1,465 empty
  files that Skip would have treated as copied.
- **Making empty files is quick.** They go through the open adb shell
  (`create`), not a new `adb` per file, which took about 0.5 s each on a real
  phone, so 700 files took almost 6 minutes before anything was copied.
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
- **Other Android phones.** Nothing is Pixel-specific: it uses `/sdcard`,
  adb, and the phone's built-in `toybox` commands (`stat -c`, `find -exec +`,
  `tail -c`, `head -c`, `df -k`), which have been standard since about
  Android 7. Very old phones may lack some of them. Brand-specific quirks are
  deliberately not handled here (left to forks).
- **No Mac clutter on the phone.** Finder's `._*` and `.DS_Store` files are
  kept in RAM and never written to the phone.
- **Fast small commands.** Starting a new `adb shell` costs about 0.1-0.5 s,
  and Finder sends dozens of small requests when it mounts the phone or opens
  a folder. Running each one as its own `adb shell` made connecting slow and
  could freeze Finder (2026-12). `ShellPool` keeps up to 4 `adb shell`
  sessions open and sends short commands (stat, listings, mv, rm, df) down
  them, each ending with a unique marker line that carries the exit code.
  File reads and writes still use their own `adb exec-out` / `adb shell cat`.
  If a session looks wrong (a phone that gives a terminal with a prompt), it
  falls back to one `adb shell` per command.
- **Time limits on every phone command.** Short commands give up after 15 s
  (listings 45 s, folder delete/copy/move 10 min), and read-only ones get one
  more try on a fresh session. Before this, a command sent just as the USB
  link dropped could hang for about 90 s and hold up the whole mount.
- **Caching.** Folder listings are cached for 15 seconds (was 3, which made
  Finder fall back to asking about files one at a time), and any change made
  through Finder clears the cache. Changes made on the phone itself show up
  within 15 seconds. When Finder asks for the same folder several times at
  once, the phone is only asked once. The top folder is listed as soon as the
  server starts, before Finder asks.
- **Slow requests are logged.** Any request taking 2 seconds or more is noted
  in `server.log` as `slow: <method> <path> took <n>s`. The first 40 requests after
  start-up are also logged with start (`->`) and finish (`<-`) times, so a
  stalled mount shows which request it was waiting on.
- **Listens on ::1 too.** `Phone.localhost` resolves to ::1 and 127.0.0.1,
  and macOS tries ::1 first. On a real Mac (2026-12) every mount took exactly
  90 s: the kernel's WebDAV client was refused on ::1, fell back to
  127.0.0.1, and its first request then got no reply until the kernel's 90 s
  timeout (`webdav_sendmsg: sock_receive() timeout`). The server now also
  listens on ::1 (still this Mac only). Whether this fixes the 90 s is
  untested; the request log above is there to find out.
- **Many files at once.** Two faults were found with a simulated phone
  (2026-12): a failed upload never got its error reply, because the server
  tried to read the upload a second time and hung; and connections left open
  were never closed, so past macOS's limit of 256 open files uploads failed
  with error 500. Now the error is sent at once, connections unused for 60 s
  are closed, and the limit is raised to 1024. Every change and every
  failed request (`failed: ...`) is logged in `server.log`, and the log from before the last reconnect
  is kept as `server.old.log`. Whether either fault caused the error seen on
  a real Mac when copying about 73 files is not yet confirmed.
- **Deletes are permanent** because WebDAV has no Trash. A `readonly` flag file
  (or `--readonly`) blocks all changes.
- **Testing without a phone.** `phone_dav.py --local DIR` serves a local
  folder through `LocalBackend` instead of `AdbBackend`.

## Files
- `phone_dav.py`: the server (`AdbBackend`, `LocalBackend`).
- `phone-in-finder`: the bash CLI:
  `setup | start [--readonly] | stop | status | watch | install | uninstall`.
  `watch` polls `adb devices` every 2 seconds, mounts on plug-in, unmounts
  on unplug, and sends notifications. It mounts as soon as the server
  answers instead of after a fixed pause. The mount runs in the background
  (given up after 60 s) so the watcher keeps checking the phone meanwhile.
  This matters because phones often drop off USB for a few seconds right
  after plug-in while they switch USB mode (seen on a Pixel XL, 2026-12):
  the half-finished mount is abandoned and redone once the phone is back.
  Finder is only asked to mount once the server can list the phone's top
  folder. Asking it while the phone wasn't answering made macOS treat the
  failure as a login problem and show "Unsecured Connection" and
  name/password boxes (seen on a real Mac, 2026-12). It picks the first phone that is ready
  and passes its serial to the server, so a second phone or an emulator
  doesn't make adb fail with "more than one device".
- `install.sh`: the one-line Terminal installer (`curl ... | bash`). It
  downloads the repo ZIP from GitHub with curl, which doesn't set macOS's
  quarantine flag, so Gatekeeper never warns (no Apple Developer account
  needed). It checks for `python3` (Apple's Command Line Tools) first, then
  runs `phone-in-finder install`. `bash -s uninstall` removes it.
  `PHONE_IN_FINDER_REPO` / `PHONE_IN_FINDER_BRANCH` override the source, for
  forks and testing.
- `Install Phone in Finder.command` and `Uninstall Phone in Finder.command`:
  double-click wrappers for `install` and `uninstall`.
- `vendor/` (not committed): Google's platform-tools, downloaded by `setup`.

## How install works
`install` downloads adb if it's missing. It copies the program into
`~/Library/Application Support/Phone in Finder/` and registers the
LaunchAgent `com.phoneinfinder.watch`, which runs `watch`. It runs from that
copy because macOS can block background programs from reading `~/Downloads`.
It also removes everything from the earlier names: the
`com.pixeltomac.transfer` and `com.pixelfinder.watch` agents and the
`Pixel to Mac Transfer` and `PixelFinder` folders. A `readonly` flag in the
old folder is carried over. Logs go to `watch.log` and `server.log` in that
folder.

## Decisions and history
- Renamed from "Pixel Finder" to "Pixel to Mac Transfer", then (2026-12, for
  the public release) to "Phone in Finder", keeping "Mac"/"Finder" in the
  name because it is Mac-only. Files were renamed to `phone-in-finder`,
  `phone_dav.py` and `install.sh`; the GitHub repo is meant to be renamed to
  `phone-in-finder` (GitHub redirects the old address).
- Until 2026-12 it was mounted with `osascript "mount volume"` as
  `http://Phone.localhost:8765/`, so Finder showed "Phone.localhost". A lookup
  that named the drive after the phone model was added, then removed on
  request.
- **Mounted with `mount_webdav` (2026-12).** On a real Mac every mount via
  `mount volume` (NetFS) took exactly 90 s: the volume appeared in the mount
  table at once, but its first statfs timed out in the kernel
  (`webdav_sendmsg: sock_receive() timeout. vnop: 15`) while the server sat
  idle, and Finder hung meanwhile. NetFS could also show "Unsecured
  Connection" and name/password boxes. Calling `/sbin/mount_webdav -s -S -v
  Phone http://localhost:8765/ <dir>` directly mounted in 0.3 s with a fast
  first listing. Normal users can't create folders in `/Volumes`, so the
  mount point is `~/Library/Application Support/Phone in Finder/Phone`
  (removed again on unmount); Finder shows the volume as "Phone". Confirmed on
  the real Mac (Pixel XL, 2026-12-21): the drive appears almost straight
  away after plug-in, instead of after 90 s.
- It shows under Locations in the Finder sidebar, not in the "Network" list.
- Fixed: a stale server could hold the port. `stop_server` now also runs
  `pkill -f phone_dav.py` (and the old `pixel_dav.py`).
- Repo setup: uploaded through the GitHub website, which dropped the
  `.gitignore` and the executable bits. Both were fixed afterwards. Commits use
  the GitHub noreply address. MIT licence added for the public release, so
  forks are allowed.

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
- Previews (2026-12): a model of macOS's cache, run against the real server,
  gave the same failure as the Mac (after 532 of 744 files) with the old
  version and none with the new one. **Not tested** on a real Mac.
- Failed uploads, big batches and leftovers (2026-12): tested with a fake `adb`
  and Finder's order of requests: full before and during a copy, streamed
  files, batches of 530 and 1,200, a batch that stops half-way, a new batch
  right after, long uploads, 150 files 8 at a time. On a real Mac
  (2026-12-31) the helper asked for access a few minutes after the install,
  and then repaired all 67 partly read previews. **Not tested** on a real
  Mac: a big copy straight after such a repair, with the previews still in
  the cache.
- Recovery after a crash of `webdavfs_agent` (2027-01): tested with the fake
  tools: drive gone while a file is being sent, files with data kept, all others
  removed, one pop-up, a new mount asked for. **Not tested** on a real Mac (to
  try it: `killall webdavfs_agent` during a copy).
- Empty files after a restart (2027-01): tested with the fake tools: server
  killed mid-copy, 41 of 62 files empty, a folder gone, a list cut off.
  **Not tested** on a real Mac.
- Speed fix (2026-12): tested with a fake `adb` that adds 0.25 s to every
  start. Listing a folder went from 0.5 s to under 0.02 s, and 40 one-file
  lookups from 10.5 s to 0.2 s. Copy, range read, move, copy, delete,
  mkdir and odd file names still work, and so does the fallback when a
  session prints a prompt.
- Speed fix on a real Pixel XL and Mac (2026-12): once connected, a folder
  listing took 0.13 s. Reconnecting still took 30+ s because the phone
  dropped off USB about 6 s after plug-in and the server waited on the dead
  link. Fixed with time limits and the background mount; tested with a fake
  `adb` and fake macOS tools simulating that drop (mounted about 2 s after
  the phone came back).
- **Not yet tested:** the USB-drop fix on a real phone and Mac;
  large copies on a real phone; the one-line installer
  and the upgrade from "Pixel to Mac Transfer" to "Phone in Finder" on a real
  Mac (both tested only with stand-ins for macOS tools); any non-Pixel phone. Media scan on a real phone is untested: that
  Google Photos picks up copied photos without a restart, that deleted or
  moved files leave Photos, and how it behaves on the older Pixel XL. Also
  untested on a real phone: whether the "backup stuck with ~12 left" problem
  is gone after the finished-files-only change (2026-12), and whether deleting
  a whole folder clears its photos from Photos (only the folder path is
  scanned, not each file inside it).
