#!/bin/bash
# One-line installer for Phone in Finder. Paste into Terminal:
#   curl -fsSL https://raw.githubusercontent.com/rhilander/phone-in-finder/main/install.sh | bash
# To remove it again:
#   curl -fsSL https://raw.githubusercontent.com/rhilander/phone-in-finder/main/install.sh | bash -s uninstall
#
# It downloads the latest version from GitHub, gets Google's adb, copies the
# program to ~/Library/Application Support/Phone in Finder and sets up the
# background helper that mounts your phone when you plug it in.
# Files downloaded with curl aren't flagged by macOS Gatekeeper, so there are
# no "unidentified developer" warnings to click through.
set -e
REPO="${PHONE_IN_FINDER_REPO:-rhilander/phone-in-finder}"
BRANCH="${PHONE_IN_FINDER_BRANCH:-main}"
APP="$HOME/Library/Application Support/Phone in Finder"

say() { printf '\n==> %s\n' "$1"; }
fail() { printf '\nError: %s\n' "$1" >&2; exit 1; }

[ "$(uname -s)" = "Darwin" ] || fail "Phone in Finder only works on a Mac."

if [ "$1" = "uninstall" ]; then
  if [ -x "$APP/phone-in-finder" ]; then
    "$APP/phone-in-finder" uninstall
  else
    # Nothing installed under the new name: fetch the script just to clean up
    # anything left by older versions.
    TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
    curl -fsSL "https://raw.githubusercontent.com/$REPO/$BRANCH/phone-in-finder" -o "$TMP/phone-in-finder"
    bash "$TMP/phone-in-finder" uninstall
  fi
  exit 0
fi

# macOS's python3 comes with Apple's free Command Line Tools. If they're
# missing, running python3 makes macOS offer to install them.
if ! python3 -c 'import http.server' >/dev/null 2>&1; then
  xcode-select --install >/dev/null 2>&1 || true
  fail "This needs Apple's Command Line Tools (for python3).
A macOS window should have appeared offering to install them: click Install,
wait for it to finish, then paste the install command again."
fi

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
say "Downloading Phone in Finder from github.com/$REPO ..."
curl -fsSL "https://github.com/$REPO/archive/refs/heads/$BRANCH.zip" -o "$TMP/src.zip" \
  || fail "Download failed. Check your internet connection and try again."
unzip -q "$TMP/src.zip" -d "$TMP"
SRC="$(find "$TMP" -mindepth 1 -maxdepth 1 -type d | head -1)"
[ -f "$SRC/phone-in-finder" ] || fail "The download didn't look right. Try again later."
chmod +x "$SRC/phone-in-finder"

say "Installing (this downloads Google's adb, about 15 MB, the first time) ..."
"$SRC/phone-in-finder" install

cat <<'DONE'

All set. If macOS asks about a background item, allow it. If it later asks
whether "Phone in Finder Helper" can access files on a network volume, allow
that too: it keeps big copies to the phone from being stopped.

Next, on your phone:
  1. Turn on USB debugging (see the README if you haven't done this yet).
  2. In Developer options, set "Default USB configuration" to "File transfer".
  3. Plug the phone into your Mac and unlock it.
  4. Tap "Allow" on the "Allow USB debugging?" prompt.

Your phone then appears in Finder's sidebar under Locations as "Phone".
DONE
