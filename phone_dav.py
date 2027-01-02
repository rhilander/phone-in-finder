#!/usr/bin/env python3
"""
phone_dav.py - expose an Android phone's storage to macOS Finder.

A tiny WebDAV server (stdlib only) bound to 127.0.0.1. Finder mounts it as a
normal volume ("Connect to Server"), giving browse / copy / edit / rename /
delete on the phone. File access goes through `adb`.

Backends:
  AdbBackend   - the real phone (default root /sdcard)
  LocalBackend - a plain folder, used for testing without a phone
"""
import argparse
import json
import mimetypes
import os
import posixpath
import re
import select
import shlex
import shutil
import socket
import signal
import subprocess
import sys
import threading
import time
import uuid
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, unquote, urlsplit
from xml.sax.saxutils import escape

CHUNK = 1024 * 1024


class Entry(object):
    __slots__ = ("is_dir", "size", "mtime")

    def __init__(self, is_dir, size, mtime):
        self.is_dir, self.size, self.mtime = is_dir, size, mtime


class FsError(Exception):
    def __init__(self, status, msg=""):
        Exception.__init__(self, msg)
        self.status = status


# --------------------------------------------------------------------------
# Backends
# --------------------------------------------------------------------------
class LocalBackend(object):
    """Serves a local folder. For tests."""

    def __init__(self, root):
        self.root = os.path.realpath(root)

    def _p(self, p):
        return os.path.join(self.root, p.lstrip("/"))

    def stat(self, p):
        try:
            st = os.stat(self._p(p))
        except OSError:
            return None
        return Entry(os.path.isdir(self._p(p)), st.st_size, int(st.st_mtime))

    def listdir(self, p):
        out = []
        for n in os.listdir(self._p(p)):
            e = self.stat(posixpath.join(p, n))
            if e:
                out.append((n, e))
        return out

    def read(self, p, start, length):
        with open(self._p(p), "rb") as f:
            f.seek(start)
            left = length
            while left is None or left > 0:
                b = f.read(CHUNK if left is None else min(CHUNK, left))
                if not b:
                    break
                if left is not None:
                    left -= len(b)
                yield b

    def write(self, p, chunks, total):
        tmp = part_path(self._p(p))  # a cut-off upload leaves nothing, as with adb
        try:
            with open(tmp, "wb") as f:
                for c in chunks:
                    f.write(c)
            os.replace(tmp, self._p(p))
        except BaseException:
            os.unlink(tmp)
            raise

    def create(self, p):
        open(self._p(p), "wb").close()

    def mkdir(self, p):
        os.mkdir(self._p(p))

    def remove_if_empty(self, paths):
        done = []
        for p in paths:
            t = self._p(p)
            if os.path.isfile(t) and os.path.getsize(t) == 0:
                os.remove(t)
                done.append(p)
        return done

    def remove(self, p):
        t = self._p(p)
        shutil.rmtree(t) if os.path.isdir(t) else os.remove(t)

    def move(self, a, b):
        shutil.move(self._p(a), self._p(b))

    def copy(self, a, b):
        s, d = self._p(a), self._p(b)
        shutil.copytree(s, d) if os.path.isdir(s) else shutil.copy2(s, d)

    def disk(self):
        u = shutil.disk_usage(self.root)
        return u.total, u.free


# Name used while an upload is still arriving. It starts with "." so Android
# treats it as hidden, and the server hides it from Finder too.
PART_PREFIX = ".phonedav-part-"
# Older versions used this name; still hidden from Finder.
OLD_PART_PREFIX = ".pixeldav-part-"
# Names other programs use for half-finished downloads and safe-saves.
TEMP_SUFFIXES = (".tmp", ".part", ".partial", ".crdownload", ".download", ".swp")


def is_partial(path):
    return posixpath.basename(path).startswith((PART_PREFIX, OLD_PART_PREFIX))


def part_path(path):
    d, n = posixpath.split(path)
    return posixpath.join(d, PART_PREFIX + n)


def scan_worthy(path):
    """Only real, visible files are worth telling the phone about."""
    n = posixpath.basename(path)
    if not n or n.startswith(".") or n.startswith("~$"):
        return False
    return not n.lower().endswith(TEMP_SUFFIXES)


class MediaScanner(object):
    """Tells Android's media database about files we changed, in the background.

    Files written with adb bypass MediaStore, so Google Photos and Gallery
    don't see them until Android rescans on its own. After each write, move or
    delete we ask the phone to scan that path with the MEDIA_SCANNER_SCAN_FILE
    broadcast (works from old phones up to at least Android 16; scanning a
    deleted path drops it from the database). Paths are batched into one
    `adb shell` call and errors are ignored, so copies are never slowed or
    failed by this.

    A path is only scanned once it is finished: no upload to it may still be
    running (see begin/end), and it must have been left alone for QUIET
    seconds. Finder first creates an empty placeholder and then uploads the
    real data, so without this Photos could pick up an empty or half-written
    file and get stuck trying to back it up. Hidden and temporary names are
    never scanned.
    """

    QUIET = 2.0  # seconds a path must be left alone before it is scanned
    BATCH = 25

    def __init__(self, base):
        self.base = base  # callable -> adb command prefix
        self.pending = {}  # device path -> time of its last change
        self.busy = {}     # device path -> number of uploads still running
        self.cond = threading.Condition()
        t = threading.Thread(target=self._run, name="media-scan")
        t.daemon = True
        t.start()

    @staticmethod
    def device_path(p):
        # MediaStore stores real paths; /sdcard is a symlink to this.
        if p == "/sdcard" or p.startswith("/sdcard/"):
            p = "/storage/emulated/0" + p[len("/sdcard"):]
        return p

    @classmethod
    def command(cls, paths):
        parts = []
        for p in paths:
            uri = "file://" + quote(cls.device_path(p), safe="/")
            parts.append("am broadcast -a android.intent.action.MEDIA_SCANNER_SCAN_FILE -d %s"
                         " >/dev/null 2>&1" % shlex.quote(uri))
        return "; ".join(parts)

    def begin(self, path):
        """An upload to `path` has started: hold any scan of it."""
        with self.cond:
            self.busy[path] = self.busy.get(path, 0) + 1

    def end(self, path):
        with self.cond:
            n = self.busy.get(path, 1) - 1
            if n > 0:
                self.busy[path] = n
            else:
                self.busy.pop(path, None)
            self.cond.notify()

    def add(self, *paths):
        now = time.time()
        with self.cond:
            for p in paths:
                if scan_worthy(p):
                    self.pending[p] = now
            self.cond.notify()

    def _take_ready(self):
        """Called with the lock held. Returns (paths to scan now, seconds to wait)."""
        now = time.time()
        ready, wait = [], None
        for p, t in self.pending.items():
            if p in self.busy:
                continue  # woken again by end()
            left = self.QUIET - (now - t)
            if left <= 0:
                ready.append(p)
            elif wait is None or left < wait:
                wait = left
        ready = ready[:self.BATCH]
        for p in ready:
            del self.pending[p]
        return ready, wait

    def _run(self):
        while True:
            with self.cond:
                while True:
                    batch, wait = self._take_ready()
                    if batch:
                        break
                    self.cond.wait(wait)
            try:
                subprocess.run(self.base() + ["shell", self.command(batch)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=60)
            except Exception:
                pass


class ShellPool(object):
    """A few long-lived `adb shell` sessions for short commands.

    Starting a fresh `adb shell` costs roughly 0.1-0.5 s, and Finder sends
    dozens of small requests when it mounts the phone or opens a folder, so
    starting one per request made connecting slow and could freeze Finder.
    Commands go down an already-open shell instead, ending with a unique
    marker line that carries the exit code. Up to SIZE shells run at once, so
    Finder's parallel requests don't queue behind each other. If a shell
    can't be started, or looks wrong (very old phones give a terminal with
    echo), callers fall back to one `adb shell` per command.
    """

    SIZE = 4

    def __init__(self, base):
        self.base = base
        self.idle = []
        self.count = 0
        self.broken = False
        self.all = set()
        self.cond = threading.Condition()

    def _start(self):
        p = subprocess.Popen(self.base() + ["shell"], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
        try:
            rc, out = self._exec(p, "echo phonedav-ok", 5)
        except Exception:
            # No answer: most likely the USB link dropped (phones often
            # reconnect a few seconds after being plugged in). Try again later.
            self._kill(p)
            return None
        if rc != 0 or out != "phonedav-ok\n":
            # The shell answered but looks wrong (very old phones give a
            # terminal with a prompt and echo): never use shells here.
            self._kill(p)
            with self.cond:
                self.broken = True
            return None
        with self.cond:
            self.all.add(p)
        return p

    @staticmethod
    def _kill(p):
        try:
            p.kill()
            p.wait(timeout=5)
        except Exception:
            pass

    @staticmethod
    def _exec(p, cmd, timeout):
        mark = "__phonedav_%s__" % uuid.uuid4().hex
        # Subshell so `cd` doesn't stick; stdin closed so nothing eats our
        # input; stderr folded in so error messages reach the caller.
        line = "( %s ) </dev/null 2>&1; printf '\\n%s %%d\\n' $?\n" % (cmd, mark)
        p.stdin.write(line.encode("utf-8"))
        p.stdin.flush()
        end = ("\n" + mark + " ").encode()
        buf = bytearray()
        fd = p.stdout.fileno()
        deadline = time.time() + timeout
        while True:
            i = buf.find(end)
            if i >= 0:
                j = buf.find(b"\n", i + len(end))
                if j >= 0:
                    rc = int(buf[i + len(end):j])
                    return rc, buf[:i].decode("utf-8", "replace")
            left = deadline - time.time()
            if left <= 0:
                raise subprocess.TimeoutExpired(cmd, timeout)
            if select.select([fd], [], [], left)[0]:
                b = os.read(fd, 65536)
                if not b:
                    raise EOFError("adb shell closed")
                buf += b

    def _get(self):
        with self.cond:
            while True:
                if self.broken:
                    return None
                if self.idle:
                    return self.idle.pop()
                if self.count < self.SIZE:
                    self.count += 1
                    break
                self.cond.wait()
        p = None
        try:
            p = self._start()
        finally:
            if p is None:
                with self.cond:
                    self.count -= 1
                    self.cond.notify_all()
        return p

    def _put(self, p, ok):
        with self.cond:
            if ok:
                self.idle.append(p)
            else:
                self.count -= 1
                self.all.discard(p)
            self.cond.notify_all()
        if not ok:
            self._kill(p)

    def close(self):
        """Stops every shell (when the server is told to quit)."""
        with self.cond:
            shells, self.all, self.idle = list(self.all), set(), []
            self.count = 0
            self.broken = True
        for p in shells:
            self._kill(p)

    def run(self, cmd, timeout=15):
        """Returns (rc, output) or None if no shell is available."""
        p = self._get()
        if p is None:
            return None
        try:
            rc, out = self._exec(p, cmd, timeout)
        except subprocess.TimeoutExpired:
            self._put(p, False)
            raise
        except Exception:
            self._put(p, False)
            return None
        self._put(p, True)
        return rc, out


class AdbBackend(object):
    """Talks to the phone with `adb`. Every path is shell-quoted for the device."""

    def __init__(self, adb, root="/sdcard", serial=None, media_scan=True):
        self.adb, self.root, self.serial = adb, root.rstrip("/"), serial
        self.scanner = MediaScanner(self._base) if media_scan else None
        self.shells = ShellPool(self._base)

    def _scan(self, *paths):
        if self.scanner:
            self.scanner.add(*[self._dev(p) for p in paths])

    def _base(self):
        return [self.adb] + (["-s", self.serial] if self.serial else [])

    def _dev(self, p):
        return self.root + p if p != "/" else self.root + "/"

    def sh(self, cmd, timeout=15, retry=False):
        """Runs a short command on the phone. Every call has a time limit, so
        a USB link that drops mid-command can't hang Finder. Read-only
        commands (retry=True) get one more try on a fresh connection."""
        try:
            return self._sh(cmd, timeout)
        except subprocess.TimeoutExpired:
            if not retry:
                raise
            return self._sh(cmd, timeout)

    def _sh(self, cmd, timeout):
        r = self.shells.run(cmd, timeout)
        if r is not None:
            return r[0], r[1], ""
        r = subprocess.run(self._base() + ["shell", cmd], stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, timeout=timeout)
        return r.returncode, r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")

    def _ok(self, cmd, what, timeout=15):
        rc, out, err = self.sh(cmd, timeout)
        if rc != 0:
            raise FsError(500, "%s failed: %s" % (what, (err or out).strip()))

    @staticmethod
    def _parse(line):
        # "%F|%s|%Y|%n"  e.g. "regular file|1234|1700000000|./name"
        parts = line.rstrip("\n").split("|", 3)
        if len(parts) != 4:
            return None
        kind, size, mtime, name = parts
        try:
            return name, Entry(kind.startswith("directory"), int(size), int(mtime))
        except ValueError:
            return None

    def stat(self, p):
        rc, out, _ = self.sh("stat -L -c '%F|%s|%Y|%n' " + shlex.quote(self._dev(p)), retry=True)
        if rc != 0 or not out.strip():
            return None
        r = self._parse(out.splitlines()[0])
        return r[1] if r else None

    def listdir(self, p):
        cmd = ("cd %s && find . -mindepth 1 -maxdepth 1 -exec stat -L -c '%%F|%%s|%%Y|%%n' {} +"
               % shlex.quote(self._dev(p)))
        rc, out, err = self.sh(cmd, timeout=45, retry=True)
        if rc != 0 and not out:
            raise FsError(500, (err or out).strip())
        res = []
        for line in out.splitlines():
            r = self._parse(line)
            if r:
                name = r[0][2:] if r[0].startswith("./") else r[0]
                res.append((name, r[1]))
        return res

    def read(self, p, start, length):
        f = shlex.quote(self._dev(p))
        # Without 2>/dev/null, an error message would arrive as file data.
        cmd = "tail -c +%d %s 2>/dev/null" % (start + 1, f)
        if length is not None:
            cmd += " | head -c %d" % length
        proc = subprocess.Popen(self._base() + ["exec-out", cmd], stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL)
        try:
            while True:
                b = proc.stdout.read(CHUNK)
                if not b:
                    break
                yield b
        finally:
            proc.stdout.close()
            if proc.poll() is None:
                proc.kill()
            proc.wait()

    def _size(self, dev):
        rc, out, _ = self.sh("stat -c %s " + shlex.quote(dev), retry=True)
        try:
            return int(out.strip()) if rc == 0 else None
        except ValueError:
            return None

    def write(self, p, chunks, total):
        # Upload to a hidden ".phonedav-part-" name first and only rename it to
        # the real name once every byte has arrived and the size checks out.
        # Photos never sees a half-written file, and if a copy fails or is
        # cancelled, an older file with the same name is left untouched.
        dev = self._dev(p)
        tmp = part_path(dev)
        if self.scanner:
            self.scanner.begin(dev)
        try:
            proc = subprocess.Popen(self._base() + ["shell", "cat > " + shlex.quote(tmp)],
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE)
            sent = 0
            stopped = False
            try:
                for c in chunks:
                    proc.stdin.write(c)
                    sent += len(c)
                proc.stdin.close()
            except BrokenPipeError:
                stopped = True  # the phone stopped accepting data
            except BaseException:
                # The upload from the Mac stopped early: throw the piece away.
                proc.kill()
                proc.wait()
                self.sh("rm -f " + shlex.quote(tmp))
                raise
            proc.wait()
            # Integrity check: never leave a silently truncated file on the phone.
            size = self._size(tmp)
            if stopped or proc.returncode != 0 or size != sent:
                self.sh("rm -f " + shlex.quote(tmp))
                raise FsError(507, "write incomplete (%s of %s bytes)" % (size or 0, sent))
            self._ok("mv -f %s %s" % (shlex.quote(tmp), shlex.quote(dev)), "save")
        finally:
            if self.scanner:
                self.scanner.end(dev)
        # Finder creates an empty placeholder before sending the real data;
        # that one isn't worth indexing. The real upload that follows is.
        if sent > 0:
            self._scan(p)

    def create(self, p):
        """Makes an empty file. Uses an open shell, so it is much quicker than
        write(); Finder does this for every file before it copies any."""
        self._ok(": > " + shlex.quote(self._dev(p)), "create")

    def mkdir(self, p):
        self._ok("mkdir " + shlex.quote(self._dev(p)), "mkdir")

    def remove_if_empty(self, paths):
        """Deletes those paths that are files and still have no data.
        Returns the ones it deleted."""
        cmd = "; ".join("[ -f %s ] && [ ! -s %s ] && rm -f %s && echo %d"
                        % ((shlex.quote(self._dev(p)),) * 3 + (i,))
                        for i, p in enumerate(paths))
        _, out, _ = self.sh(cmd)
        done = [paths[int(x)] for x in out.split() if x.isdigit()]
        self._scan(*done)
        return done

    def remove(self, p):
        # Deleting or copying a big folder can take a while on the phone.
        self._ok("rm -rf " + shlex.quote(self._dev(p)), "delete", 600)
        self._scan(p)

    def move(self, a, b):
        self._ok("mv -f %s %s" % (shlex.quote(self._dev(a)), shlex.quote(self._dev(b))), "move", 600)
        self._scan(a, b)

    def copy(self, a, b):
        self._ok("cp -r %s %s" % (shlex.quote(self._dev(a)), shlex.quote(self._dev(b))), "copy", 600)
        self._scan(b)

    def disk(self):
        rc, out, _ = self.sh("df -k " + shlex.quote(self.root + "/"), retry=True)
        try:
            f = out.strip().splitlines()[-1].split()
            return int(f[1]) * 1024, int(f[3]) * 1024
        except (IndexError, ValueError):
            return None


# --------------------------------------------------------------------------
# Filesystem layer: caching + macOS junk files kept in RAM (never hit the phone)
# --------------------------------------------------------------------------
JUNK_NAMES = {".DS_Store", ".Spotlight-V100", ".Trashes", ".fseventsd", ".hidden",
              ".metadata_never_index", "Icon\r", ".localized", ".TemporaryItems"}


def is_junk(path):
    n = posixpath.basename(path)
    return n.startswith("._") or n in JUNK_NAMES or "/.Trashes" in path or "/.Spotlight-V100" in path


# The Mac's WebDAV driver sends a file's data when the file is closed, and
# throws away any error it gets at that point (webdav_vnop_close in Apple's
# webdavfs source). So a file must be refused *before* its data is sent
# whenever possible: that error does reach Finder, which stops and leaves the
# originals where they are. See "Failed uploads" in NOTES.md.
MB = 1024 * 1024
RESERVE = 1024 * MB     # refuse new files when the phone has less than this free
MARGIN = 10 * MB        # room to leave on the phone after a file of known size
EARLY = 64 * MB         # files this big are refused before their data is sent
PAUSE = 60.0            # seconds new files are refused after a failed upload
STOPPED_IDLE = 10.0     # the same as LEFTOVER_IDLE, after refusing a batch
LEFTOVER_IDLE = 180.0   # seconds without activity before leftovers are removed
# macOS keeps the last 512 opened files in a cache for an hour. A file that was
# only partly read (Finder does that for previews) stays there marked
# "append only", and once the cache is full and reaches that entry, the next
# write fails with "Operation not permitted". See "Previews" in NOTES.md.
HERE = os.path.dirname(os.path.abspath(__file__))
REFRESH_FLAG = os.path.join(HERE, ".refresh")
HELPER = os.path.join(HERE, "Phone in Finder Helper.app")
CACHE_SLOTS = 500       # a little under 512, for folders and other extras
CACHE_AGE = 3960.0      # seconds an entry can stay: an hour plus a clean-up round
SMALL_READ = 16 * 1024  # macOS reads this much at once, so it can't be cut off
WHOLE_READ = 32 * MB    # files up to this size are fetched before they are sent
REPAIR_WAIT = 40        # seconds a copy may wait for a repair (see "Previews")
KEEP_FREE = 10 * 1024 * MB  # Mac disk space a repair must leave free
AWAY = 300              # seconds nobody touched the Mac before a quiet refresh
LEFTOVER_MIN = 5        # fewer empty files than this may be meant to be there


def notify(text):
    """Shows a Mac notification. Only pass fixed text and numbers."""
    if shutil.which("osascript"):
        subprocess.Popen(["osascript", "-e", "on run a", "-e",
                          'display notification (item 1 of a) with title "Phone in Finder"',
                          "-e", "end run", text],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def away():
    """Seconds since the keyboard, trackpad or mouse was used (0: unknown)."""
    try:
        out = subprocess.run(["ioreg", "-c", "IOHIDSystem", "-d", "4", "-r"], timeout=10,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout
        return min(int(n) for n in re.findall(rb'"HIDIdleTime" = (\d+)', out)) / 1e9
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0


def keep_awake():
    """Stops the Mac from going to sleep by itself for the next 3 minutes."""
    if shutil.which("caffeinate"):
        p = subprocess.Popen(["caffeinate", "-i", "-t", "180"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        threading.Thread(target=p.wait, daemon=True).start()


def alert(title, text):
    """Shows a pop-up box that stays until it is dismissed."""
    if shutil.which("osascript"):
        subprocess.Popen(["osascript", "-e", "on run a", "-e", "activate", "-e",
                          'display alert (item 1 of a) message (item 2 of a) as critical '
                          'buttons {"OK"} default button "OK"',
                          "-e", "end run", title, text],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class Fs(object):
    # Folder listings are reused for this long. Every change made through
    # Finder clears the cache at once, so this only delays changes made on the
    # phone itself (a new photo shows up within TTL seconds). Short TTLs made
    # Finder fall back to asking the phone about files one by one.
    TTL = 15.0

    def __init__(self, backend, readonly=False, mount=None, device=""):
        self.b, self.readonly = backend, readonly
        # The empty files of the copy under way, in case this server is stopped
        # (phone unplugged, app reinstalled) before the copy is complete.
        self.journal = os.path.join(HERE, ".unfinished-" + re.sub(r"\W", "_", device))
        self.keep_journal = False
        self.ready = threading.Event()  # set once those have been dealt with
        self.mount = mount         # where the Mac has this drive mounted
        self.repairing = set()     # files being read in full to repair them
        self.bad_repairs = 0       # runs in a row that repaired nothing
        self.cant_repair = False   # for example: the user said no to macOS
        self.tries = {}            # path -> failed repairs
        self.uploading = 0         # uploads with data running now
        # Empty files Finder made that have no data yet. Finder makes one for
        # every file in a batch first, then for each file deletes it, makes
        # it again and sends the data. True: not reached yet.
        self.placeholders = {}
        self.reached = set()       # placeholders deleted, about to be filled
        self.cleaned = set()       # leftovers we removed from the phone
        self.active = 0            # uploads running now
        self.last_change = time.time()
        self.last_upload = 0       # when file data last arrived
        self.refused = False       # this batch was refused at the start
        self.last_read = 0         # when file data was last sent to the Mac
        self.quiet_asked = 0       # when a quiet refresh was last asked for
        self.want_refresh = False  # mount the drive again to empty the cache
        self.filled = 0            # files of this copy that got their data
        self.was_mounted = False   # the drive was there when last checked
        self.lost = False          # the drive went away during a copy
        self.batch = 0             # empty files made in a row, before any data
        self.batch_lock = threading.Lock()
        # Our picture of macOS's cache, oldest first: path -> [time, partly read]
        self.opened = {}
        self.paused_until = 0      # new files are refused until then
        self.junk = {}
        self.cache = {}
        self.loading = {}  # folder -> Event, while one request lists it
        self.gen = 0       # bumped by invalidate(), so stale listings aren't stored
        self.lock = threading.Lock()
        self._disk = (0, None)

    def _dirlist(self, p):
        # Finder often asks for the same folder several times at once. Only
        # the first request lists it on the phone; the others wait for it.
        while True:
            with self.lock:
                hit = self.cache.get(p)
                if hit and time.time() - hit[0] < self.TTL:
                    return hit[1]
                ev = self.loading.get(p)
                if ev is None:
                    ev = self.loading[p] = threading.Event()
                    gen = self.gen
                    break
            ev.wait(130)
        try:
            data = dict(self.b.listdir(p))
            with self.lock:
                if gen == self.gen:
                    self.cache[p] = (time.time(), data)
            return data
        finally:
            with self.lock:
                self.loading.pop(p, None)
            ev.set()

    def invalidate(self):
        with self.lock:
            self.cache.clear()
            self.gen += 1

    def stat(self, p):
        if p == "/":
            return Entry(True, 0, int(time.time()))
        if is_junk(p):
            d = self.junk.get(p)
            return None if d is None else Entry(False, len(d), int(time.time()))
        if is_partial(p):
            return None
        parent = posixpath.dirname(p) or "/"
        with self.lock:
            hit = self.cache.get(parent)
            if hit and time.time() - hit[0] < self.TTL:
                return hit[1].get(posixpath.basename(p))
        return self.b.stat(p)

    def listdir(self, p):
        return [(n, e) for n, e in self._dirlist(p).items()
                if not is_junk(n) and not is_partial(n)]

    def free(self):
        """Free bytes on the phone right now, or None if it can't tell."""
        try:
            d = self.b.disk()
        except Exception:
            d = None
        self._disk = (time.time(), d)
        return d[1] if d else None

    def disk(self):
        if time.time() - self._disk[0] > 30:
            self.free()
        d = self._disk[1]
        # Show the space we'd actually accept files into, so Finder can say
        # "not enough space" before it starts.
        return (d[0], max(0, d[1] - RESERVE)) if d else None

    def _w(self):
        if self.readonly:
            raise FsError(403, "read-only mode")

    def write(self, p, chunks, total, is_new=False, refuse=None):
        """Saves an upload. total is its size, or -1 if unknown. refuse, if
        given, sends the error to the Mac before the data has been read."""
        if is_junk(p):
            self.junk[p] = b"".join(chunks)
            return
        self._w()
        with self.batch_lock:
            self.active += 1
        try:
            if total == 0:
                self._create(p, chunks, is_new)
            else:
                self._upload(p, chunks, total, refuse)
        finally:
            with self.batch_lock:
                self.active -= 1
                self.last_change = time.time()
                if total != 0:
                    self.last_upload = self.last_change
            self.invalidate()

    def copying(self):
        """True while Finder is copying files to the phone."""
        with self.batch_lock:
            return bool(self.active or any(self.placeholders.values())
                        or (self.last_upload and time.time() - self.last_upload < 5))

    def note_open(self, p, partly):
        """Remembers that macOS has p in its cache."""
        if is_junk(p):
            return
        with self.batch_lock:
            old = self.opened.get(p)
            if old:  # keeps its place in the queue
                old[0], old[1] = time.time(), partly
            else:
                self.opened[p] = [time.time(), partly]

    def _cache_trouble(self, count):
        """Would copying `count` more files push a partly read one out of
        macOS's cache? Called with batch_lock held."""
        now = time.time()
        for q in [q for q, (t, _) in self.opened.items() if now - t > CACHE_AGE]:
            del self.opened[q]
        out = len(self.opened) + count - CACHE_SLOTS
        return out > 0 and any(e[1] for e in list(self.opened.values())[:out])

    def _create(self, p, chunks, is_new):
        # Finder first makes an empty file. An error here is always shown and
        # stops the copy, so this is the place to say no.
        if time.time() < self.paused_until:
            raise FsError(507, "an upload just failed; new files are refused for a minute")
        with self.batch_lock:
            new = is_new and p not in self.reached
            if time.time() - self.last_change > 20:
                self.batch = 0     # a new copy, even if the last one left files
            if new and not self.placeholders:
                self.filled = 0
            # If it can't be repaired, say so at the first file, while the user
            # is still there, and not after hundreds of empty files.
            full = new and not self.refused and (self._cache_trouble(self.batch + 1)
                                                 or self._stuck())
        end = time.time() + REPAIR_WAIT
        while full and self.to_repair() and time.time() < end:
            time.sleep(0.5)
            with self.batch_lock:
                full = not self.refused and (self._cache_trouble(self.batch + 1)
                                             or self._stuck())
        with self.batch_lock:
            refuse = new and (self.refused or full)
            first = refuse and not self.refused
            self.refused = self.refused or refuse
        if first:
            note("stopped: %d of the %d files in macOS's cache were partly read"
                 % (sum(e[1] for e in list(self.opened.values())), len(self.opened)))
            self.want_refresh = True
            alert("Please copy again in a moment",
                  "The phone drive needs a quick refresh, or macOS would stop this copy "
                  "part-way. Nothing was copied, and your files are still where they were.\n\n"
                  "Phone will disappear from Finder and come back in about 20 seconds. Then "
                  "copy again. If it doesn't come back, unplug the phone and plug it in again.")
        if refuse:
            raise FsError(413, "this batch was stopped before it started")
        # A batch makes hundreds of these in a row, so with plenty of room
        # don't ask the phone every time.
        t, d = self._disk
        free = d[1] if d and time.time() - t < 5 and d[1] > 2 * RESERVE else self.free()
        if free is not None and free < RESERVE:
            raise FsError(507, "the phone is full (%d MB free)" % (free // MB))
        for _ in chunks:
            pass
        if is_new:
            self.remember(p)
        self.b.create(p)
        with self.batch_lock:
            self.cleaned.discard(p)
            if is_new:
                self.placeholders[p] = new
                self.batch += new
            self.reached.discard(p)

    def to_repair(self):
        """Files macOS has only partly read, that are worth repairing."""
        if not self.mount or self.cant_repair or not os.path.isdir(HELPER):
            return []
        now = time.time()
        with self.batch_lock:
            return [p for p, (t, partly) in self.opened.items() if partly
                    and now - t < CACHE_AGE and self.tries.get(p, 0) < 3 and "\n" not in p]

    def repair(self):
        """Has partly read files read in full through the mounted drive. macOS
        then fetches the rest and takes the "append only" mark off its copy,
        so the file can't break a later copy. Runs while Finder makes the
        empty files for a batch too, but not once data is being sent.

        The helper app does the reading: macOS only lets a program read files
        on the drive if the user has allowed it, and asks that for an app."""
        todo = self.to_repair()
        now = time.time()
        if not todo or self.uploading or now - self.last_upload < 5:
            return
        if now - self.last_read < 3 and not self.placeholders:
            return  # Finder is still loading previews
        room = shutil.disk_usage(HERE).free - KEEP_FREE
        paths, size = [], 0
        for p in todo:
            e = self.b.stat(p)
            if e is None:  # deleted: macOS has dropped it too
                with self.batch_lock:
                    self.opened.pop(p, None)
            elif size + e.size < room:
                paths.append(p)
                size += e.size
        if not paths:
            return
        done_file = os.path.join(HERE, ".repair-done")
        with open(os.path.join(HERE, ".repair-list"), "w") as f:
            f.writelines(self.mount + p + "\n" for p in paths)
        open(done_file, "w").close()
        self.repairing = set(paths)
        try:
            # The time limit leaves room to answer macOS's question.
            subprocess.run(["open", "-g", "-W", HELPER], timeout=300 + size / (5 * MB),
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            pass
        finally:
            self.repairing = set()
        with open(done_file, errors="replace") as f:
            result = {r[1]: r for r in (line.rstrip("\n").split("\t") for line in f)
                      if len(r) == 3}
        good = 0
        for p in paths:
            r = result.get(self.mount + p, ["no", "", "no answer from the helper"])
            if r[0] == "ok":
                good += 1
                self.tries.pop(p, None)
                self.note_open(p, False)
            else:
                self.tries[p] = self.tries.get(p, 0) + 1
                note("failed: repairing %s (try %d): %s" % (p, self.tries[p], r[2]))
        note("repaired: %d of %d partly read files" % (good, len(paths)))
        self.bad_repairs = 0 if good else self.bad_repairs + 1
        if self.bad_repairs >= 2:
            self.cant_repair = True
            note("repairs don't work, so copies are stopped early instead")

    def _stuck(self):
        """Repairs don't work and there is something to repair. Called with
        batch_lock held."""
        now = time.time()
        return self.cant_repair and any(partly and now - t < CACHE_AGE
                                        for t, partly in self.opened.values())

    def watch_repairs(self):
        while True:
            time.sleep(2)
            try:
                self.repair()
            except Exception as e:
                note("failed: repairing: %s" % e)

    def _upload(self, p, chunks, total, refuse):
        with self.batch_lock:
            self.uploading += 1
        try:
            self._send(p, chunks, total, refuse)
        finally:
            with self.batch_lock:
                self.uploading -= 1

    def _send(self, p, chunks, total, refuse):
        self.batch = 0  # done making empty files: this batch is under way
        self.note_open(p, False)
        try:
            free = self.free() if total > 0 else None
            if free is not None and total > free - MARGIN:
                if refuse and total >= EARLY:
                    refuse()
                raise FsError(507, "the phone is full (%d MB free, file is %d MB)"
                              % (free // MB, total // MB))
            self.b.write(p, chunks, total)
        except ConnectionError:
            raise  # the Mac stopped sending, for example a cancelled copy
        except Exception:
            # Stop Finder at the next file, instead of letting it send
            # everything else to a phone that isn't taking files.
            first = time.time() >= self.paused_until
            self.paused_until = time.time() + PAUSE
            # An empty file would look as if the copy had worked.
            if p in self.placeholders:
                try:
                    self.b.remove(p)
                    with self.batch_lock:
                        self.placeholders.pop(p, None)
                except Exception:
                    pass
            if first:
                notify("The phone didn't take a file, so the copy was stopped. "
                       "Don't delete the originals of anything that isn't on the phone.")
            raise
        with self.batch_lock:
            if p in self.placeholders:
                del self.placeholders[p]
                self.filled += 1

    def remember(self, p):
        try:
            with open(self.journal, "a") as f:
                f.write(json.dumps(p) + "\n")
        except OSError as e:
            note("failed: writing %s: %s" % (self.journal, e))

    def forget(self):
        """The copy is over and nothing empty is left of it."""
        if not self.keep_journal and os.path.exists(self.journal):
            os.remove(self.journal)

    def remove_empty(self, paths):
        """Removes those paths that have no data, and makes sure of it. Raises
        an error if the phone doesn't answer."""
        gone = []
        for i in range(0, len(paths), 25):
            gone += self.b.remove_if_empty(paths[i:i + 25])
        self.invalidate()
        wanted = set(paths)
        for d in {posixpath.dirname(p) or "/" for p in paths}:
            if d != "/" and self.b.stat(d) is None:
                if self.b.stat("/") is None:
                    raise FsError(500, "the phone doesn't answer")
                continue  # the folder was deleted
            for n, e in self._dirlist(d).items():
                if posixpath.join(d, n) in wanted and not e.is_dir and e.size == 0:
                    raise FsError(500, "an empty file is still there")
        return gone

    def finish_last(self):
        """Removes the empty files of a copy that was under way when the server
        was last stopped. Otherwise, copying again and choosing Skip would
        leave them empty. The drive is mounted once this is done."""
        try:
            with open(self.journal) as f:
                # A line can be cut off if the Mac lost power.
                paths = list(dict.fromkeys(json.loads(x) for x in f if x.endswith('"\n')))
        except (OSError, ValueError):
            paths = []
        end = time.time() + 50
        while paths and not self.readonly:
            try:
                gone = self.remove_empty(paths)
            except Exception as e:
                note("failed: removing empty files: %s" % e)
                if time.time() > end:
                    self.keep_journal = True
                    break  # the list is kept for the next start
                time.sleep(2)
                continue
            os.remove(self.journal)
            if gone:
                note("removed %d empty files of the last copy" % len(gone))
                alert("The last copy was interrupted",
                      "%d files were not copied, because the phone was unplugged or the app "
                      "restarted. Your files are still where they were.\n\n"
                      "To finish, copy the same files again. When Finder says that files "
                      "already exist, tick \"Apply to All\" and click Skip, so only the "
                      "missing files are copied." % len(gone))
            break
        self.ready.set()

    def check_mount(self):
        """Notices that the drive went away in the middle of a copy. macOS's own
        WebDAV program crashes now and then (see "Crashes" in NOTES.md), and
        macOS then drops the drive without mounting it again."""
        if not self.mount or self.lost:
            return
        with self.batch_lock:
            busy = bool(self.placeholders) and (
                self.active or time.time() - self.last_change < 60)
        if not busy:  # the user may have ejected it
            self.was_mounted = False
            return
        r = subprocess.run(["mount"], timeout=10, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL)
        if r.returncode != 0:
            return
        there = re.search(rb"^http://\S*localhost:\d+/ on ", r.stdout, re.M) is not None
        if self.was_mounted and not there:
            self.lost = True
            note("the drive went away during a copy")
        self.was_mounted = there

    def recover(self):
        """After check_mount found the drive gone: removes every file of the
        copy that has no data, so that copying again and skipping the files
        that exist really completes it. Then has the drive mounted again."""
        with self.batch_lock:
            if self.active or time.time() - self.last_change < STOPPED_IDLE:
                return
            left = list(self.placeholders)
        # If the phone doesn't answer, this fails and is tried again later.
        gone = self.remove_empty(left)
        with self.batch_lock:
            self.placeholders.clear()
            self.reached.clear()
            self.batch = 0
            self.want_refresh = True
            self.lost = False
        self.was_mounted = False
        self.forget()
        note("removed %d empty files; %d files had been copied" % (len(gone), self.filled))
        alert("The copy was interrupted",
              "macOS lost its connection to the phone drive. %d files were copied and %d "
              "were not. Your files are still where they were.\n\n"
              "Phone will come back in Finder in about 20 seconds. Then copy the same files "
              "again. When Finder says that files already exist, tick \"Apply to All\" and "
              "click Skip, so only the missing files are copied." % (self.filled, len(left)))

    def clean_leftovers(self):
        """When a copy stops half-way, removes the empty files Finder made for
        the files it never got to, so the phone only shows what was copied."""
        with self.batch_lock:
            stopped = self.refused
            idle = STOPPED_IDLE if stopped else LEFTOVER_IDLE
            if self.active or time.time() - self.last_change < idle:
                return 0
            left = [p for p, waiting in self.placeholders.items() if waiting]
            if len(left) < LEFTOVER_MIN:
                left = []
            # The batch is over either way: forget it.
            self.placeholders.clear()
            self.reached.clear()
            self.refused = False
            self.batch = 0
        n = 0
        over = not left
        while left:
            # A new copy has started: leave the rest for later.
            if self.active or time.time() - self.last_change < idle:
                with self.batch_lock:
                    for p in left:
                        self.placeholders.setdefault(p, True)
                break
            group, left = left[:25], left[25:]
            done = self.b.remove_if_empty(group)
            n += len(done)
            with self.batch_lock:
                self.cleaned.update(done)
            over = not left
        if over and not self.placeholders:
            self.forget()
        if n:
            self.invalidate()
            note("removed %d empty files left by a copy that stopped" % n)
            if not stopped:
                notify("The last copy stopped early: %d files were not copied. "
                       "Their empty copies were removed from the phone." % n)
        return n

    def ask_refresh(self):
        """Asks the watcher (phone-in-finder watch) to mount the drive again,
        once the leftovers of the stopped copy are gone."""
        with self.batch_lock:
            if not self.want_refresh or self.refused or self.active \
                    or time.time() - max(self.last_change, self.last_read) < STOPPED_IDLE:
                return  # not while anything is being copied, either way
            self.want_refresh = False
        note("asking for a refresh of the drive")
        open(REFRESH_FLAG, "w").close()

    def ask_quiet_refresh(self):
        """If the next copy might need a refresh, does it early, while nobody
        is using the Mac. Skipped by the watcher if a file is open."""
        now = time.time()
        with self.batch_lock:
            if self.active or self.placeholders or now - self.quiet_asked < 600 \
                    or now - max(self.last_change, self.last_read) < 60 \
                    or not self._cache_trouble(CACHE_SLOTS):
                return
        if away() < AWAY:
            return
        self.quiet_asked = now
        note("asking for a quiet refresh of the drive")
        with open(REFRESH_FLAG, "w") as f:
            f.write("quiet\n")

    def watch_leftovers(self):
        awake = 0
        self.finish_last()
        while True:
            time.sleep(5)
            try:
                if self.copying() and time.time() - awake > 120:
                    awake = time.time()
                    keep_awake()
                self.check_mount()
                if self.lost:
                    self.recover()
                else:
                    self.clean_leftovers()
                self.ask_refresh()
                self.ask_quiet_refresh()
            except Exception as e:
                note("failed: removing leftovers: %s" % e)

    def mutate(self, name, *args):
        self._w()
        try:
            getattr(self.b, name)(*args)
            with self.batch_lock:
                for p in args:
                    if self.placeholders.pop(p, None) and name == "remove":
                        self.reached.add(p)
        finally:
            self.last_change = time.time()
            self.invalidate()

    def remove(self, p):
        if is_junk(p):
            self.junk.pop(p, None)
            return
        self.mutate("remove", p)

    def read(self, p, s, l):
        if is_junk(p):
            d = self.junk.get(p, b"")
            return iter([d[s:] if l is None else d[s:s + l]])
        return self.b.read(p, s, l)


# --------------------------------------------------------------------------
# WebDAV handler
# --------------------------------------------------------------------------
def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


SLOW = 2.0  # requests slower than this are noted in server.log
LOG_FIRST = 40  # how many requests after start-up are logged
LOGGED = 0
IDLE = 60  # seconds an unused connection is kept open


def note(msg):
    t = time.time()
    sys.stderr.write("%s.%d %s\n" % (time.strftime("%H:%M:%S", time.localtime(t)),
                                     int(t * 10) % 10, msg))
    sys.stderr.flush()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "PhoneDAV/1.0"
    fs = None  # set at startup
    _sent = None  # the last file sent in full on this connection
    quiet = True

    def log_message(self, fmt, *args):
        if not self.quiet:
            sys.stderr.write("%s\n" % (fmt % args))

    # -- helpers ------------------------------------------------------------
    def _norm(self, url):
        p = unquote(urlsplit(url).path)
        p = posixpath.normpath("/" + p.lstrip("/"))
        return "/" if p in (".", "") else p

    def rpath(self):
        return self._norm(self.path)

    def reply(self, code, body=b"", headers=None, ctype=None):
        # Every change is logged, so a copy that goes wrong shows where it
        # stopped. 404 is normal (Finder asks about files that don't exist).
        if code < 400 and self.command in ("PUT", "MKCOL", "MOVE", "COPY", "DELETE"):
            note("%s %s -> %d" % (self.command, unquote(self.path), code))
        if code >= 400 and code != 404 and not (code == 423 and self.command == "GET"):
            note("failed: %s %s -> %d %s" % (self.command, unquote(self.path), code,
                                             body.decode("utf-8", "replace")))
        self._answered = True
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        if ctype:
            self.send_header("Content-Type", ctype)
        self.send_header("DAV", "1, 2")
        self.send_header("MS-Author-Via", "DAV")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def body_iter(self):
        # Raises ConnectionResetError if the upload stops early, so a cut-off
        # copy is never saved as if it were the whole file.
        te = self.headers.get("Transfer-Encoding", "").lower()
        if "chunked" in te:
            while True:
                line = self.rfile.readline()
                if not line:
                    raise ConnectionResetError("upload cut short")
                size = int(line.split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    while self.rfile.readline().strip():
                        pass
                    return
                left = size
                while left:
                    b = self.rfile.read(min(CHUNK, left))
                    if not b:
                        raise ConnectionResetError("upload cut short")
                    left -= len(b)
                    yield b
                self.rfile.readline()
        else:
            left = int(self.headers.get("Content-Length") or 0)
            while left:
                b = self.rfile.read(min(CHUNK, left))
                if not b:
                    raise ConnectionResetError("upload cut short")
                left -= len(b)
                yield b

    def body(self):
        # One iterator per request, so drain() after a failed upload reads
        # only what is left. Starting over would wait for bytes that never
        # come, and Finder would hang instead of hearing about the error.
        if self._body is None:
            self._body = self.body_iter()
        return self._body

    def drain(self):
        for _ in self.body():
            pass

    def handle_one_request(self):
        # Drop connections nobody uses; each one holds a thread and an open
        # file. Only the wait between requests is limited, never a transfer.
        self.connection.settimeout(IDLE)
        if self._sent:
            # Did the Mac read all of the last file? It closes the connection
            # if it didn't, and otherwise keeps it for the next request.
            p, self._sent = self._sent, None
            try:
                ready = select.select([self.connection], [], [], 1)[0]
                kept = not ready or bool(self.connection.recv(1, socket.MSG_PEEK))
            except OSError:
                kept = False
            if kept:
                self.fs.note_open(p, False)
        BaseHTTPRequestHandler.handle_one_request(self)

    def parse_request(self):
        self.connection.settimeout(None)
        self._body = None
        self._answered = False
        ok = BaseHTTPRequestHandler.parse_request(self)
        # The first requests after start-up are logged with times, so a
        # mount that stalls shows which request it was waiting on.
        global LOGGED
        if LOGGED < LOG_FIRST:
            LOGGED += 1
            self._logged = True
            note("-> %s %s %s [%s]" % (self.command, unquote(self.path or ""),
                                         self.request_version,
                                         self.headers.get("Depth", "") if ok else "bad"))
        return ok

    def dispatch(self, fn):
        t0 = time.time()
        try:
            self._dispatch(fn)
        finally:
            took = time.time() - t0
            if getattr(self, "_logged", False):
                note("<- %s %s done in %.2fs" % (self.command, unquote(self.path), took))
                self._logged = False
            if took >= SLOW:
                sys.stderr.write("%s slow: %s %s took %.1fs\n" % (
                    time.strftime("%H:%M:%S"), self.command, unquote(self.path), took))
                sys.stderr.flush()

    def _dispatch(self, fn):
        try:
            fn()
        except FsError as e:
            self.drain_safe()
            if self._answered:  # refused early, before the data was read
                self.close_connection = True
            else:
                self.reply(e.status, str(e).encode(), ctype="text/plain")
        except (BrokenPipeError, ConnectionResetError):
            note("cut off by the Mac: %s %s" % (self.command, unquote(self.path)))
            self.close_connection = True
        except Exception as e:  # noqa
            self.drain_safe()
            self.close_connection = True
            self.reply(500, ("%s: %s" % (type(e).__name__, e)).encode(), ctype="text/plain")

    def drain_safe(self):
        try:
            self.drain()
        except Exception:
            self.close_connection = True

    # -- methods ------------------------------------------------------------
    def do_OPTIONS(self):
        def f():
            self.drain()
            self.reply(200, headers={
                "Allow": "OPTIONS, GET, HEAD, PUT, DELETE, MKCOL, MOVE, COPY, PROPFIND, PROPPATCH, LOCK, UNLOCK"})
        self.dispatch(f)

    def _props(self, href, e, with_quota):
        name = posixpath.basename(href.rstrip("/")) or "Phone"
        rt = "<D:collection/>" if e.is_dir else ""
        x = ["<D:response><D:href>%s</D:href><D:propstat><D:prop>" % escape(quote(href))]
        x.append("<D:displayname>%s</D:displayname>" % escape(name))
        x.append("<D:resourcetype>%s</D:resourcetype>" % rt)
        x.append("<D:getlastmodified>%s</D:getlastmodified>" % formatdate(e.mtime, usegmt=True))
        x.append("<D:creationdate>%s</D:creationdate>" % iso(e.mtime))
        if not e.is_dir:
            x.append("<D:getcontentlength>%d</D:getcontentlength>" % e.size)
            x.append("<D:getcontenttype>%s</D:getcontenttype>" %
                     (mimetypes.guess_type(name)[0] or "application/octet-stream"))
        else:
            d = self.fs.disk() if with_quota else None
            if d:
                x.append("<D:quota-available-bytes>%d</D:quota-available-bytes>" % d[1])
                x.append("<D:quota-used-bytes>%d</D:quota-used-bytes>" % (d[0] - d[1]))
        x.append("<D:supportedlock><D:lockentry><D:lockscope><D:exclusive/></D:lockscope>"
                 "<D:locktype><D:write/></D:locktype></D:lockentry></D:supportedlock>")
        x.append("</D:prop><D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>")
        return "".join(x)

    def do_PROPFIND(self):
        def f():
            self.drain()
            p = self.rpath()
            # The watcher mounts the drive when this works.
            if not self.fs.ready.wait(4):
                return self.reply(503, b"still tidying up", ctype="text/plain")
            e = self.fs.stat(p)
            if e is None:
                return self.reply(404, b"not found", ctype="text/plain")
            depth = self.headers.get("Depth", "1")
            href = p if not e.is_dir or p.endswith("/") else p + "/"
            parts = [self._props(href, e, True)]
            if e.is_dir and depth != "0":
                for n, ce in sorted(self.fs.listdir(p)):
                    ch = posixpath.join(p, n) + ("/" if ce.is_dir else "")
                    parts.append(self._props(ch, ce, False))
            body = ('<?xml version="1.0" encoding="utf-8"?><D:multistatus xmlns:D="DAV:">%s</D:multistatus>'
                    % "".join(parts)).encode()
            self.reply(207, body, ctype='application/xml; charset="utf-8"')
        self.dispatch(f)

    def do_PROPPATCH(self):
        def f():
            self.drain()
            p = self.rpath()
            body = ('<?xml version="1.0" encoding="utf-8"?><D:multistatus xmlns:D="DAV:"><D:response>'
                    "<D:href>%s</D:href><D:propstat><D:prop/><D:status>HTTP/1.1 200 OK</D:status>"
                    "</D:propstat></D:response></D:multistatus>" % escape(quote(p))).encode()
            self.reply(207, body, ctype='application/xml; charset="utf-8"')
        self.dispatch(f)

    def _get(self):
        p = self.rpath()
        e = self.fs.stat(p)
        if e is None:
            return self.reply(404, b"not found", ctype="text/plain")
        if e.is_dir:
            return self.reply(200, b"", ctype="text/html")
        if e.size > SMALL_READ and not is_junk(p) and self.fs.copying() \
                and p not in self.fs.repairing:
            # Finder wants previews of the files it is copying, and stops
            # reading as soon as it has enough. Refusing keeps partly read
            # files out of macOS's cache; it asks again later.
            return self.reply(423, b"busy copying", ctype="text/plain")
        start, length, code = 0, None, 200
        rng = self.headers.get("Range", "")
        modified = formatdate(e.mtime, usegmt=True)
        if self.headers.get("If-Range", modified) != modified:
            rng = ""  # the file has changed: send all of it
        extra = {"Accept-Ranges": "bytes",
                 "Last-Modified": modified}
        if rng.startswith("bytes=") and e.size > 0:
            a, _, b = rng[6:].split(",")[0].partition("-")
            if a == "":
                n = int(b)
                start, end = max(0, e.size - n), e.size - 1
            else:
                start, end = int(a), (int(b) if b else e.size - 1)
            end = min(end, e.size - 1)
            if start > end:
                return self.reply(416, headers={"Content-Range": "bytes */%d" % e.size})
            length, code = end - start + 1, 206
            extra["Content-Range"] = "bytes %d-%d/%d" % (start, end, e.size)
        total = length if length is not None else e.size
        chunks = None
        if self.command == "GET" and SMALL_READ < total <= WHOLE_READ and not is_junk(p):
            # Fetch it all first, so the Mac gets it in an instant. Sent at the
            # phone's speed, previews close the file before it has all arrived.
            data = b"".join(self.fs.read(p, start, total))
            if len(data) != total:
                raise FsError(500, "the phone sent %d of %d bytes" % (len(data), total))
            chunks = [data]
        ctype = mimetypes.guess_type(p)[0] or "application/octet-stream"
        self.send_response(code)
        self.send_header("Content-Length", str(total))
        self.send_header("Content-Type", ctype)
        for k, v in extra.items():
            self.send_header(k, v)
        self.end_headers()
        if self.command == "HEAD":
            return
        sent = 0
        # Until we know better: also when the Mac stops reading (an exception).
        self.fs.note_open(p, e.size > SMALL_READ)
        for chunk in chunks or self.fs.read(p, start, total):
            self.wfile.write(chunk)
            sent += len(chunk)
            self.fs.last_read = time.time()
        if sent == total and start + total == e.size:
            self._sent = p  # see handle_one_request
        if sent != total:  # promised more than we delivered: drop the connection
            note("failed: GET %s sent %d of %d bytes" % (p, sent, total))
            self.close_connection = True

    def do_GET(self):
        self.dispatch(self._get)

    do_HEAD = do_GET

    def do_PUT(self):
        def f():
            p = self.rpath()
            parent = self.fs.stat(posixpath.dirname(p) or "/")
            if parent is None or not parent.is_dir:
                self.drain()
                return self.reply(409, b"parent missing", ctype="text/plain")
            old = self.fs.stat(p)
            if old is not None and old.is_dir:
                self.drain()
                return self.reply(405, b"is a directory", ctype="text/plain")
            # Finder streams bigger files in pieces and gives the size in its
            # own header. Only then does it look at errors while it is sending,
            # so only then is it safe and useful to refuse early.
            refuse = None
            total = int(self.headers.get("Content-Length") or "-1")
            if total < 0 and self.headers.get("X-Expected-Entity-Length", "").isdigit():
                total = int(self.headers["X-Expected-Entity-Length"]) or -1

                def refuse():
                    self.reply(507, b"the phone is full", ctype="text/plain")
            self.fs.write(p, self.body(), total, old is None, refuse)
            self.reply(204 if old else 201)
        self.dispatch(f)

    def do_DELETE(self):
        def f():
            self.drain()
            p = self.rpath()
            if p == "/":
                return self.reply(403, b"refusing to delete the root", ctype="text/plain")
            if self.fs.stat(p) is None:
                if p in self.fs.cleaned:  # Finder may still think it's there
                    self.fs.cleaned.discard(p)
                    return self.reply(204)
                return self.reply(404, b"not found", ctype="text/plain")
            self.fs.remove(p)
            self.reply(204)
        self.dispatch(f)

    def do_MKCOL(self):
        def f():
            self.drain()
            p = self.rpath()
            if self.fs.stat(p) is not None:
                return self.reply(405, b"exists", ctype="text/plain")
            par = self.fs.stat(posixpath.dirname(p) or "/")
            if par is None or not par.is_dir:
                return self.reply(409, b"parent missing", ctype="text/plain")
            self.fs.mutate("mkdir", p)
            self.reply(201)
        self.dispatch(f)

    def _transfer(self, op):
        self.drain()
        src = self.rpath()
        dst_hdr = self.headers.get("Destination")
        if not dst_hdr:
            return self.reply(400, b"no Destination", ctype="text/plain")
        dst = self._norm(dst_hdr)
        se = self.fs.stat(src)
        if se is None:
            return self.reply(404, b"not found", ctype="text/plain")
        if src == "/" or dst == "/" or dst == src or dst.startswith(src.rstrip("/") + "/"):
            return self.reply(403, b"invalid destination", ctype="text/plain")
        par = self.fs.stat(posixpath.dirname(dst) or "/")
        if par is None or not par.is_dir:
            return self.reply(409, b"parent missing", ctype="text/plain")
        existed = self.fs.stat(dst) is not None
        if existed:
            if self.headers.get("Overwrite", "T").upper() == "F":
                return self.reply(412, b"destination exists", ctype="text/plain")
            self.fs.remove(dst)
        if is_junk(src) or is_junk(dst):
            data = self.fs.junk.get(src)
            if data is not None:
                self.fs.junk[dst] = data
                if op == "move":
                    self.fs.junk.pop(src, None)
            return self.reply(204 if existed else 201)
        self.fs.mutate(op, src, dst)
        self.reply(204 if existed else 201)

    def do_MOVE(self):
        self.dispatch(lambda: self._transfer("move"))

    def do_COPY(self):
        self.dispatch(lambda: self._transfer("copy"))

    def do_LOCK(self):
        def f():
            self.drain()
            p = self.rpath()
            token = "opaquelocktoken:%x" % (hash((p, time.time())) & 0xFFFFFFFF)
            body = ('<?xml version="1.0" encoding="utf-8"?><D:prop xmlns:D="DAV:"><D:lockdiscovery>'
                    "<D:activelock><D:locktype><D:write/></D:locktype><D:lockscope><D:exclusive/>"
                    "</D:lockscope><D:depth>0</D:depth><D:timeout>Second-600</D:timeout>"
                    "<D:locktoken><D:href>%s</D:href></D:locktoken></D:activelock>"
                    "</D:lockdiscovery></D:prop>" % token).encode()
            self.reply(200, body, headers={"Lock-Token": "<%s>" % token},
                       ctype='application/xml; charset="utf-8"')
        self.dispatch(f)

    def do_UNLOCK(self):
        self.dispatch(lambda: (self.drain(), self.reply(204)))


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64  # the default of 5 can turn away bursts

    def get_request(self):
        try:
            return ThreadingHTTPServer.get_request(self)
        except OSError as e:  # e.g. too many open files; otherwise silent
            note("failed: new connection: %s" % e)
            time.sleep(0.2)
            raise

    def handle_error(self, request, client_address):
        # The Mac dropping a connection it no longer needs is normal.
        if not isinstance(sys.exc_info()[1], ConnectionError):
            ThreadingHTTPServer.handle_error(self, request, client_address)


class V6Server(Server):
    address_family = socket.AF_INET6


# --------------------------------------------------------------------------
def find_adb(explicit):
    if explicit:
        return explicit
    here = os.path.dirname(os.path.abspath(__file__))
    for c in (os.path.join(here, "vendor", "platform-tools", "adb"), shutil.which("adb")):
        if c and os.path.exists(c):
            return c
    return None


def main():
    ap = argparse.ArgumentParser(description="Expose an Android phone to Finder over WebDAV.")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--adb", help="path to adb")
    ap.add_argument("--serial", help="adb device serial (if several are connected)")
    ap.add_argument("--root", default="/sdcard", help="phone folder to expose (default /sdcard)")
    ap.add_argument("--mount", help="folder the Mac mounts this drive on")
    ap.add_argument("--readonly", action="store_true", help="block copy-to/edit/delete")
    ap.add_argument("--no-media-scan", action="store_true",
                    help="don't ask the phone to index changed files for Photos/Gallery")
    ap.add_argument("--local", metavar="DIR", help="serve a local folder instead (testing)")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()

    if a.local:
        backend = LocalBackend(a.local)
    else:
        adb = find_adb(a.adb)
        if not adb:
            sys.exit("adb not found. Run: ./phone-in-finder setup")
        backend = AdbBackend(adb, a.root, a.serial, media_scan=not a.no_media_scan)
    Handler.fs = Fs(backend, a.readonly, a.mount, "local" if a.local else a.serial or "")
    Handler.quiet = not a.verbose
    srv = Server(("127.0.0.1", a.port), Handler)
    threading.Thread(target=Handler.fs.watch_leftovers, daemon=True).start()
    threading.Thread(target=Handler.fs.watch_repairs, daemon=True).start()
    # Phone.localhost resolves to both ::1 (IPv6) and 127.0.0.1. macOS tries
    # ::1 first; answer there too rather than making it fall back, which
    # coincided with its first mount request stalling for the kernel's full
    # 90 s timeout. Only this Mac can reach ::1. Skipped if IPv6 is off.
    try:
        srv6 = V6Server(("::1", a.port), Handler)
        threading.Thread(target=srv6.serve_forever, daemon=True).start()
    except (OSError, AttributeError):
        pass

    def warm_up():
        # Open the adb shells and list the top folder before Finder asks, so
        # the drive appears quickly once it is mounted.
        try:
            Handler.fs.listdir("/")
            Handler.fs.disk()
        except Exception:
            pass
    threading.Thread(target=warm_up, daemon=True).start()
    print("Serving on http://127.0.0.1:%d/  (%s%s)" % (
        a.port, a.local or ("phone:" + a.root), ", read-only" if a.readonly else ""), flush=True)
    def quit(*_):
        raise KeyboardInterrupt
    # `phone-in-finder` stops the server with SIGTERM; close the adb shells
    # too, so none are left running.
    signal.signal(signal.SIGTERM, quit)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if isinstance(backend, AdbBackend):
            backend.shells.close()


if __name__ == "__main__":
    main()
