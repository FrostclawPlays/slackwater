# Slackwater

[![CI](https://github.com/FrostclawPlays/slackwater/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/FrostclawPlays/slackwater/actions/workflows/ci.yml)

An unofficial TIDAL player for Linux, built with Qt and libmpv. It signs in to your
account and streams FLAC up to 24-bit/192 kHz where TIDAL offers it.

- Lossless playback with gapless transitions, optional crossfade, and loudness normalization
- Search for tracks, artists, albums, and playlists, with back and forward navigation
- Liked music, playlist editing, synced lyrics, and blocking
- Media keys and desktop media controls through MPRIS

## Before you start

- Slackwater uses TIDAL's private API through
  [python-tidalapi](https://github.com/EbbLabs/python-tidal), which signs in as TIDAL's own
  Android app. TIDAL does not endorse this. It may break without notice, may breach TIDAL's
  terms, and carries some risk to your account. (TIDAL's public developer API gives
  ordinary apps 30-second previews only.)
- It streams and does not download. DRM-protected streams are refused.
- You need an active TIDAL subscription.

## Install

You need Python 3.11 or newer. On NixOS, skip to [NixOS](#nixos).

```sh
git clone https://github.com/FrostclawPlays/slackwater.git
cd slackwater
./install.sh
```

Run the script as your normal user. It asks for your password when it installs system
packages, puts the app in `~/.local/share/slackwater`, adds a launcher entry, and creates
the `~/.local/bin/slackwater` command. Run it again to update, or after a system upgrade
that changes your Python version. Add `--yes` to skip the package manager's prompts.

| Distribution | System packages it installs |
| --- | --- |
| Debian 13, Ubuntu 26.04 | `python3`, `python3-venv`, `libmpv2`, `python3-pyside6.*`, `qt6-wayland`, `qt6-svg-plugins` |
| Ubuntu 24.04 | `python3`, `python3-venv`, `libmpv2`, and a few libraries Qt needs |
| Fedora | `python3`, `python3-pyside6`, `mpv-libs` |
| Arch | `python`, `pyside6`, `mpv` |
| openSUSE Tumbleweed | `python3`, `python3-pip`, `python3-pyside6`, `libmpv2` |

The remaining Python packages come from PyPI into the app's own environment. Related
distributions that declare one of these as their parent, such as Linux Mint or Manjaro,
follow the same path.

Ubuntu 24.04 has no PySide6 package, so Qt comes from PyPI there. The app works, but it
does not follow your desktop's Qt theme.

On Arch, if `pacman` cannot find a package, update first with `sudo pacman -Syu`.

### NixOS

With flakes enabled, try it without installing:

```sh
nix run github:FrostclawPlays/slackwater
```

To install it, add the flake as an input and list the package:

```nix
# flake.nix
inputs.slackwater.url = "github:FrostclawPlays/slackwater";

# in a NixOS module that receives `inputs`
environment.systemPackages = [
  inputs.slackwater.packages.${pkgs.stdenv.hostPlatform.system}.default
];
```

The flake also provides `overlays.default`. Without flakes, run this in a clone:

```sh
nix-build -E '(import <nixpkgs> {}).callPackage ./nix/package.nix {}'
```

## Sign in

1. Click **Open sign-in page** and sign in on TIDAL's site.
2. TIDAL lands on an "Oops" page. Copy the whole address from the address bar, and use
   it right away, because the code in it expires within a minute or two.
3. Return to Slackwater. The box should fill itself from the clipboard (if it stays empty,
   paste with Ctrl+V). Click **Finish sign-in**.

Your password never passes through the app. The tokens are stored in your keyring
(KWallet or GNOME Keyring), or in `~/.config/slackwater/session.json`, readable only by
you, if no keyring is available.

## Check that you are getting lossless

The line under the artist name shows what TIDAL sent and what the app hands to the audio
server, for example `FLAC 24-bit / 96 kHz → output s32 96 kHz`. A 24-bit stream travels
in a 32-bit container, so `s32` is expected.

### Avoid resampling in PipeWire

PipeWire often runs the sound card at 48 kHz and resamples everything else. To let it
follow the track's rate, create `~/.config/pipewire/pipewire.conf.d/10-rates.conf`:

```
context.properties = {
    default.clock.allowed-rates = [ 44100 48000 88200 96000 176400 192000 ]
}
```

Then run `systemctl --user restart pipewire pipewire-pulse wireplumber`. While music plays,
`pw-top` shows the rate the device is using. Your DAC must support the rate, and another
app that is playing sound can hold the device at its own rate.

Keep the in-app volume at 100% and use the volume control on your DAC or speakers if you
want the samples left untouched.

## Controls

| Action | How |
| --- | --- |
| Play or pause | Space, or the media key |
| Next and previous | Ctrl+Right and Ctrl+Left, or the media keys |
| Search | Ctrl+F |
| Back and forward | The arrow buttons, Alt+Left and Alt+Right, or the mouse side buttons |
| Lyrics | Ctrl+L |
| Playback settings | Ctrl+, or the **Settings** button |
| Play next, add to queue, or go to the artist, album, or track radio | Right-click a track |
| Quit | Ctrl+Q |

## Search and artists

Search results have tabs for tracks, artists, albums, and playlists. Open an artist to see
their top tracks, albums, and EPs and singles. Each list shows up to 50 entries. You can
also right-click a track or album and choose **Go to artist**. When several artists are
credited, pick one from the list.

**Back** and **Forward** retrace the pages you visited, and return to the same tab and
place in the list. A column sort is not kept.

## Track radio

To hear more like a song, right-click it and choose **Go to track radio**, or click
**Radio** beside the heart for the song that is playing. The page lists that track,
followed by the ones TIDAL considers similar. Double-click one, or use **Play all**.

## Likes and playlists

| To | Do this |
| --- | --- |
| Like or unlike the playing track | Click the heart beside the playback buttons |
| Like or unlike any track | Right-click it |
| Like or unlike an album or someone's playlist | Right-click its cover, or open it and use the button beside its title |
| Add a track or album to a playlist | Right-click it, then **Add to playlist** |
| Create a playlist | **New playlist** on the Playlists page, or inside **Add to playlist** |
| Rename or delete your playlist | Right-click its cover, or open it and use the buttons beside its title |
| Reorder or remove tracks | Open your playlist and right-click a track |

These change your TIDAL account, so your other devices see them too. Deleting a playlist
asks first and cannot be undone. Adding skips tracks the playlist already has. **Move up**
and **Move down** are off while the list is sorted by a column; click that column header
until the arrow disappears.

## Lyrics

Open **Lyrics** in the sidebar to read along with the playing track. When TIDAL sends
timings, the current line is highlighted and stays centred, and clicking a line jumps to
it. If you scroll away, following resumes a few seconds later. Some tracks have untimed
words or none. Lyrics are held in memory and never saved to disk.

## Playback settings

Open **Settings** at the top of the window. Changes apply as you make them and are
remembered. Everything starts off and unfiltered.

| Setting | What it does |
| --- | --- |
| Normalize audio | Turns loud tracks down, using TIDAL's loudness figures. **Even out every track** suits shuffled lists. **Even out albums** keeps the loud and quiet tracks of an album as they were. It never turns a track up. |
| Crossfade | Fades each track into the next over 1 to 12 seconds. **Off** joins them without a gap. |
| Autoplay | When the queue ends, adds tracks TIDAL considers similar to the last one. It does nothing while repeat is on. |
| Allow explicit content | When off, tracks and albums marked explicit are greyed out and skipped. |
| Allow AI content | The same for tracks and albums that TIDAL labels as AI. It depends on TIDAL's label, so unlabeled AI music still plays. |

Skipped tracks are removed from the queue. Turning a filter off again does not put them
back.

Normalization and crossfade change the samples, so leave both off for bit-perfect output.
Crossfade opens a second audio stream while two tracks overlap, so it needs an output
that can be shared, such as PipeWire's. A device opened exclusively through ALSA cannot
do that. Set crossfade to **Off** for albums whose tracks run into each other.

## Blocking

Right-click a track to block it or one of its artists, or right-click an album cover or an
artist to block the artist. Blocked music is greyed out, leaves the queue, and is skipped.
Unblock from the same menu or from the list in **Settings**.

Blocks are saved to your TIDAL account, so TIDAL's own apps see them too.

## Not included

Offline downloads, mixes, video, Dolby Atmos, following artists, and playlist folders.

## Troubleshooting

- Run `slackwater --debug` in a terminal. Read the log before you share it, since it can
  contain account and session identifiers.
- "Sign-in failed": each code works once and expires quickly. Open the sign-in page again.
- "DRM-protected stream": TIDAL has changed what it sends to this client. Slackwater does
  not work around DRM, so use the official web player for that track.
- The output list shows only **System default**: Slackwater found no PipeWire server, so it
  plays through PulseAudio or ALSA. Choose the device in your desktop's sound settings, or
  start PipeWire and restart the app.

## Uninstall

```sh
./install.sh --uninstall
```

To delete the stored sign-in too, use **Sign out** in the app first.

## Development

The tests need no TIDAL account. They generate FLAC files, serve them locally, play them
through libmpv, and compare the output sample for sample. TIDAL's server is simulated, so
they cannot tell you whether TIDAL has changed something.

After running `install.sh`, add the test tools:

| Distribution | Packages |
| --- | --- |
| Debian 13, Ubuntu 26.04 | `python3-pytest ffmpeg dbus python3-pyside6.qttest` |
| Fedora | `python3-pytest /usr/bin/ffmpeg /usr/bin/dbus-run-session` |
| openSUSE | `python3-pytest /usr/bin/ffmpeg dbus-1-daemon dbus-1-tools` |
| Arch | `python-pytest ffmpeg dbus` |

On Ubuntu 24.04, install `ffmpeg` and `dbus`, then run
`~/.local/share/slackwater/venv/bin/pip install pytest`.

```sh
dbus-run-session -- ~/.local/share/slackwater/venv/bin/python -m pytest
```

The GitHub workflow runs the installer and tests on Debian, Ubuntu, Fedora, Arch, and
openSUSE, and builds the Nix package.

| File in `slackwater/` | Contents |
| --- | --- |
| `ui.py`, `settings_dialog.py` | The windows |
| `player.py`, `playqueue.py` | Playback through libmpv, and the queue |
| `catalog.py`, `library.py`, `auth.py` | Talking to TIDAL, your collection, and sign-in |
| `rules.py`, `history.py`, `lyrics.py` | Filters and blocks, back and forward, lyric timing |
| `mpris.py`, `tasks.py` | Desktop media controls, and background work |

## License

Slackwater is free software under version 3 of the GNU General Public License. It comes
with no warranty. See [LICENSE](LICENSE).
