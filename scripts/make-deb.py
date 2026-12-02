#!/usr/bin/env python3
"""Assemble a Debian package from an electron-builder "dir" output.

We do not use electron-builder's deb target because it shells out to fpm, which
is a Linux ELF binary and cannot run on the Windows/macOS build host. The
unpacked directory produced by `--linux dir` is fully cross-platform, so the
deb container is assembled here with the standard library only.

Layout produced:
  /opt/Bruno/...                    application payload
  /usr/bin/bruno                    launcher wrapper (exports IME env, execs payload)
  /usr/share/applications/bruno.desktop
  /usr/share/icons/hicolor/<size>/apps/bruno.png

Usage:
  python scripts/make-deb.py --app-dir out/linux-arm64-unpacked \
      --version 2.0.0 --arch arm64 --output dist/bruno_2.0.0_arm64.deb
"""

import argparse
import hashlib
import io
import lzma
import os
import shutil
import stat
import tarfile
import time

INSTALL_DIR = "opt/Bruno"
BIN_NAME = "bruno"
# Electron's real executable. It is renamed on install so the launcher can take
# the name every entry point points at: a desktop file, a dock pin or a shortcut
# left over from an earlier build that calls /opt/Bruno/bruno directly all end
# up in the wrapper instead of starting Electron bare.
BIN_EXEC = "bruno.bin"

DESKTOP_ENTRY = """[Desktop Entry]
Name=Bruno
GenericName=API Client
Comment=Opensource API Client for Exploring and Testing APIs
Exec=/usr/bin/{bin} %U
Terminal=false
Type=Application
Icon={bin}
StartupWMClass=Bruno
Categories=Development;
MimeType=x-scheme-handler/bruno;
Keywords=api;http;rest;graphql;postman;insomnia;
"""

# /usr/bin/bruno is a wrapper rather than a symlink so that the input-method
# environment can be repaired before Electron starts. GTK reads GTK_IM_MODULE
# once, while initialising, so it has to be in the environment of the process
# itself -- setting it later from the main process is too late.
#
# Session managers normally export these variables. Minimal sessions, custom
# autostart entries and `su`/`sudo -E`-less launches often do not, and then GTK
# falls back to its "simple" IM context, which has no CJK support at all.
LAUNCHER = """#!/bin/sh
# Bruno launcher: wire the input method up before GTK initialises and pick an
# ozone backend that can actually deliver CJK input on this machine.
#
# 1. Chromium only reaches the compositor IME through its own text-input path,
#    which needs zwp_text_input_v3 from the compositor. Some compositors (UOS
#    1070's among them) do not implement it, so --enable-wayland-ime is
#    accepted but no focused-input event ever arrives and fcitx composes
#    nothing. XWayland uses the long-established GTK path instead, which does
#    work, so the launcher always runs the app with --ozone-platform=x11.
#    On an X11 session the flag is a no-op; BRUNO_OZONE_PLATFORM=wayland opts
#    back into native Wayland.
#
# 2. GTK reads GTK_IM_MODULE once, while initialising, and silently ignores a
#    value whose module is not installed -- falling back to its "simple"
#    context. Which of fcitx / fcitx5 / ibus / xim is loadable depends on what
#    the distro shipped, and desktop sessions sometimes export a value that
#    only makes sense for their native toolkit (UOS exports one meant for
#    Wayland surfaces). Pick a module that is installed and belongs to the IME
#    that is actually running, and fall back to xim, which works with any of
#    them as long as XMODIFIERS points at the daemon.
#
# 3. GPU compositing stays on. Disabling it is opt-in (BRUNO_DISABLE_GPU=1),
#    kept as an escape hatch for machines where the candidate window stops
#    following the caret: on the Ozone X11 backend Chromium can stop syncing
#    the IME caret rectangle when compositing through the GPU, and fcitx then
#    falls back to drawing the list below the window instead of at the caret.
#
# Sourced before the decision: ~/.config/bruno/launcher.env (shell syntax), so a
# wrong guess on a particular machine can be corrected with
#   BRUNO_GTK_IM_MODULE=xim
# without rebuilding the package.
#
# Every decision is appended to $XDG_RUNTIME_DIR/bruno-launcher.log so a
# "no candidates" report can be diagnosed from the device instead of guessed at.

log_file="${XDG_RUNTIME_DIR:-/tmp}/bruno-launcher.log"
if [ ! -d "${log_file%/*}" ] || [ ! -w "${log_file%/*}" ]; then
  log_file=/tmp/bruno-launcher.log
fi
if [ -f "$log_file" ] && [ "$(wc -c < "$log_file" 2>/dev/null || echo 0)" -gt 131072 ]; then
  : > "$log_file" 2>/dev/null
fi
say() { printf '%s\\n' "$*" >> "$log_file" 2>/dev/null; }

user_conf="${XDG_CONFIG_HOME:-$HOME/.config}/bruno/launcher.env"
conf_lines=""
conf_desc="<none>"
if [ -r "$user_conf" ]; then
  # Record what the file overrides before sourcing it. A stale line here -- most
  # often BRUNO_OZONE_PLATFORM=wayland left over from a Wayland experiment --
  # silently defeats every other decision below and looks exactly like "the
  # fix does not work", while a command line typed in a terminal still works
  # because an explicit --ozone-platform wins. Printing it turns that into
  # something visible.
  conf_lines="$(grep -E '^[[:space:]]*(export[[:space:]]+)?(BRUNO_[A-Z_]+|GTK_IM_MODULE|QT_IM_MODULE|XMODIFIERS|GDK_BACKEND)=' "$user_conf" 2>/dev/null | tr '\\n' ';' | sed 's/;$//' | cut -c1-240)"
  conf_desc="${user_conf}: ${conf_lines:-<no overrides>}"
  . "$user_conf"
fi

in_gtk="${GTK_IM_MODULE:-}"
in_qt="${QT_IM_MODULE:-}"
in_xmod="${XMODIFIERS:-}"

# Exact process-name lookup. pgrep is used when present, but the /proc scan is
# the real implementation: a missing procps must not silently disable the whole
# repair, which is what a pgrep-only version does.
proc_running() {
  if command -v pgrep >/dev/null 2>&1 && pgrep -x "$1" >/dev/null 2>&1; then
    return 0
  fi
  for f in /proc/[0-9]*/comm; do
    [ -r "$f" ] || continue
    read -r name < "$f" 2>/dev/null || continue
    [ "$name" = "$1" ] && return 0
  done
  return 1
}

# Is this GTK IM module name installed? The immodules cache is what GTK itself
# consults, so a name that is not in it is a name GTK cannot load.
#
# The layouts differ between distros: Debian/UOS put it under an architecture
# triplet (aarch64-linux-gnu), openSUSE uses /usr/lib64, and some builds keep
# im-*.so without a cache at all. A probe that only knows one of them reports
# "not installed" on a machine where the module is very much there, and the
# launcher then exports nothing -- which is exactly the state that produces no
# input from the icon but input from a terminal, where the variable happened to
# be exported by the shell.
module_installed() {
  case "${1:-}" in ""|none|simple) return 1 ;; esac
  if [ -n "${GTK_IM_MODULE_FILE:-}" ] && [ -r "$GTK_IM_MODULE_FILE" ]; then
    grep -q "\\"$1\\"" "$GTK_IM_MODULE_FILE" 2>/dev/null && return 0
  fi
  for c in /usr/lib/*/gtk-3.0/3.0.0/immodules.cache \
           /usr/lib/gtk-3.0/3.0.0/immodules.cache \
           /usr/lib64/gtk-3.0/3.0.0/immodules.cache \
           /etc/gtk-3.0/gtk.immodules; do
    if [ -z "$c" ] || [ ! -r "$c" ]; then continue; fi
    grep -q "\\"$1\\"" "$c" 2>/dev/null && return 0
  done
  for f in /usr/lib/*/gtk-3.0/3.0.0/immodules/im-"$1".so \
           /usr/lib/*/gtk-3.0/3.0.0/immodules/libim-"$1".so \
           /usr/lib/gtk-3.0/3.0.0/immodules/im-"$1".so \
           /usr/lib64/gtk-3.0/3.0.0/immodules/im-"$1".so \
           /usr/lib/*/gtk-3.0/immodules/im-"$1".so \
           /usr/lib/gtk-3.0/immodules/im-"$1".so; do
    [ -e "$f" ] && return 0
  done
  # Last resort: any triplet or vendor layout the globs above missed.
  if command -v find >/dev/null 2>&1; then
    found="$(find /usr/lib /usr/lib64 /usr/local/lib -maxdepth 4 \
               -name "im-$1.so" -o -maxdepth 4 -name "libim-$1.so" 2>/dev/null | head -n 1)"
    [ -n "$found" ] && return 0
  fi
  return 1
}

# Which IME is in charge? A running daemon wins; an installed binary is the
# next best guess, since GTK_IM_MODULE is normally exported for the session
# whether or not the daemon has started yet.
#
# fcitx4 comes first on purpose. On UOS 1070 arm64 fcitx5 cannot be used -- it
# installs, autostarts, and then input stops working everywhere -- so fcitx4 is
# the daemon such a machine actually types with. Because fcitx5 also registers
# the XIM server name "fcitx", a leftover fcitx5 process would otherwise be
# picked here, get handed the fcitx5 module (or win the XIM name), and produce
# the very "installed fcitx5, lost the keyboard" state this launcher exists to
# avoid. A real fcitx5-only machine has no fcitx4 running, so it still wins.
detect_daemon() {
  if proc_running fcitx; then echo fcitx; return; fi
  if proc_running fcitx5; then echo fcitx5; return; fi
  if proc_running ibus-daemon; then echo ibus; return; fi
  if command -v fcitx >/dev/null 2>&1; then echo fcitx; return; fi
  if command -v fcitx5 >/dev/null 2>&1; then echo fcitx5; return; fi
  if command -v ibus-daemon >/dev/null 2>&1; then echo ibus; return; fi
  echo ""
}

daemon=""
ime="${BRUNO_GTK_IM_MODULE:-}"
if [ -z "$ime" ]; then
  daemon="$(detect_daemon)"
  case "$daemon" in
    # fcitx5's own GTK module speaks the modern protocol and is the right one
    # when the daemon really is fcitx5.
    fcitx5) if module_installed fcitx5; then ime=fcitx5; elif module_installed xim; then ime=xim; fi ;;
    # fcitx4 ships an X11-only GTK module whose caret reporting is what pins the
    # candidate list to the bottom edge of the window on this hardware; its XIM
    # front-end both accepts input and positions the popup. Prefer XIM.
    fcitx)  if module_installed xim; then ime=xim; elif module_installed fcitx; then ime=fcitx; fi ;;
    ibus)   if module_installed ibus; then ime=ibus; elif module_installed xim; then ime=xim; fi ;;
  esac
fi
# Keep the session's own value only when GTK could actually load it.
if [ -z "$ime" ]; then
  case "$in_gtk" in
    fcitx|fcitx5|ibus|xim) if module_installed "$in_gtk"; then ime="$in_gtk"; fi ;;
  esac
fi
# Nothing to go on yet. Handing GTK a name is never worse than leaving it
# unset: an unset GTK_IM_MODULE means GTK's "simple" context, which has no CJK
# support at all, whereas a module GTK cannot load only logs a warning and ends
# up in the same place. xim is the one front-end every IME package provides.
if [ -z "$ime" ]; then
  if module_installed xim; then ime=xim; fi
fi

if [ -n "$ime" ]; then
  # XMODIFIERS names the XIM server. fcitx4 and fcitx5 both register as
  # "fcitx", ibus as "ibus", and a wrong name is worse than none: the XIM
  # client then connects to a server that does not exist and never gets a
  # composition event.
  ime_name=""
  case "$ime" in ibus) ime_name=ibus ;; esac
  if [ -z "$ime_name" ]; then
    case "$daemon" in
      ibus) ime_name=ibus ;;
      fcitx|fcitx5) ime_name=fcitx ;;
    esac
  fi
  if [ -z "$ime_name" ]; then
    case "$in_xmod" in @im=?*) ime_name="${in_xmod#@im=}" ;; esac
  fi
  if [ -z "$ime_name" ]; then ime_name=fcitx; fi
  ime_name="${BRUNO_IME_NAME:-$ime_name}"
  GTK_IM_MODULE="$ime"
  QT_IM_MODULE="$ime_name"
  XMODIFIERS="@im=$ime_name"
  export GTK_IM_MODULE QT_IM_MODULE XMODIFIERS
fi

# Always default to X11/XWayland. On a plain X11 session the switch is a no-op,
# so keeping it unconditional leaves no difference between launching from the
# desktop, from the task bar and by hand.
ozone="${BRUNO_OZONE_PLATFORM:-x11}"
# An explicit --ozone-platform on the command line always wins.
for arg in "$@"; do
  case "$arg" in
    --ozone-platform|--ozone-platform=*) ozone="" ;;
  esac
done

# The window is an X11 one, so the GTK library Chromium loads for input methods
# and file dialogs has to run on the X11 backend as well. A Wayland session
# exports WAYLAND_DISPLAY, and GDK then picks its Wayland backend regardless of
# how the app itself draws. On that backend GTK3 can only attach IM modules that
# speak text-input-v3; an X11-only module such as fcitx4's is dropped, which
# leaves the app with no input method at all. When it does load, the caret
# rectangle reaches the IME without a window origin, and the candidate list ends
# up pinned at a fixed spot at the bottom of the window instead of under the
# cursor. Pin GDK to x11 whenever an X11 display is available.
if [ -n "${DISPLAY:-}" ] && { [ -z "$ozone" ] || [ "$ozone" = "x11" ]; }; then
  GDK_BACKEND="${BRUNO_GDK_BACKEND:-x11}"
  export GDK_BACKEND
fi

# Compositing stays on; disabling it is only a fallback for machines where the
# candidate window refuses to follow the caret. Set BRUNO_DISABLE_GPU=1 to opt
# in. Any explicit GPU switch on the command line still wins over both.
add_gpu_off="${BRUNO_DISABLE_GPU:-0}"
for arg in "$@"; do
  case "$arg" in
    --disable-gpu) add_gpu_off=0 ;;
    --enable-gpu|--enable-gpu-rasterization|--ignore-gpu-blocklist) add_gpu_off=0 ;;
    --use-gl=*|--use-angle=*|--use-vulkan=*) add_gpu_off=0 ;;
  esac
done

xim_servers() {
  if command -v xprop >/dev/null 2>&1; then
    xprop -root XIM_SERVERS 2>/dev/null | sed 's/^[^=]*= *//' 
  fi
}

parent_cmd() {
  if [ -r "/proc/$PPID/cmdline" ]; then
    tr '\\0' ' ' < "/proc/$PPID/cmdline" 2>/dev/null | cut -c1-140
  fi
}

say "--- $(date '+%F %T' 2>/dev/null) uid=$(id -u 2>/dev/null) pid=$$ ppid=$PPID"
say "origin desktop=${XDG_CURRENT_DESKTOP:-?} parent='$(parent_cmd)'"
say "session=${XDG_SESSION_TYPE:-?} wayland=${WAYLAND_DISPLAY:-none} display=${DISPLAY:-none}"
say "conf  $conf_desc"
say "in    GTK_IM_MODULE='$in_gtk' QT_IM_MODULE='$in_qt' XMODIFIERS='$in_xmod'"
say "probe fcitx5=$(proc_running fcitx5 && echo run || echo -) fcitx=$(proc_running fcitx && echo run || echo -) ibus=$(proc_running ibus-daemon && echo run || echo -)"
if proc_running fcitx && proc_running fcitx5; then
  say "warn  fcitx4 and fcitx5 are both running; they register the same XIM name,"
  say "warn  so whichever started first owns it. Uninstall fcitx5 if input stays dead."
fi
say "daemon='${daemon:-none}' chosen GTK_IM_MODULE='${ime:-<inherit>}' XMODIFIERS='${XMODIFIERS:-}'"
say "modules fcitx5=$(module_installed fcitx5 && echo yes || echo -) fcitx=$(module_installed fcitx && echo yes || echo -) ibus=$(module_installed ibus && echo yes || echo -) xim=$(module_installed xim && echo yes || echo -)"
say "xim   servers='$(xim_servers)'"
say "gpu   disable-gpu=$([ "$add_gpu_off" = 1 ] && echo on || echo off) (BRUNO_DISABLE_GPU=${BRUNO_DISABLE_GPU:-default}) ozone='${ozone:-native}' GDK_BACKEND='${GDK_BACKEND:-auto}'"
if [ -n "$ozone" ] && [ "$ozone" != "x11" ]; then
  say "warn  --ozone-platform=$ozone means native Wayland: input needs zwp_text_input_v3,"
  say "warn  which this compositor does not implement. Unset BRUNO_OZONE_PLATFORM in"
  say "warn  $user_conf if typing does nothing."
fi

# One sentence that says whether this launch can possibly work. It is the first
# thing to read in a "still no Chinese" report, and it names the fix.
verdict="OK"
if [ -n "$ozone" ] && [ "$ozone" != "x11" ]; then
  verdict="PROBLEM: 应用跑在原生 Wayland（ozone=$ozone），本机合成器没有实现 zwp_text_input_v3，输入法必然收不到焦点。删掉 $user_conf 里的 BRUNO_OZONE_PLATFORM 一行，再重启应用。"
elif [ -z "$ime" ]; then
  verdict="PROBLEM: 没有任何可加载的 GTK 输入法模块，GTK 会退回无中文能力的 simple 上下文。"
elif [ -n "$in_gtk" ] && [ "$in_gtk" != "$ime" ]; then
  verdict="OK: 会话里的 GTK_IM_MODULE=$in_gtk 已被改写为 $ime"
fi

# "bruno --ime-info" dumps the decision above plus the tail of the log, so a
# machine where input silently does nothing can be diagnosed with one command
# instead of a round of guesses.
for arg in "$@"; do
  case "$arg" in
    --ime-info|--ime-report|--diagnose)
      echo "bruno input-method report  $(date '+%F %T' 2>/dev/null)"
      echo "  session    XDG_SESSION_TYPE=${XDG_SESSION_TYPE:-?} WAYLAND_DISPLAY=${WAYLAND_DISPLAY:-none} DISPLAY=${DISPLAY:-none}"
      echo "  desktop    ${XDG_CURRENT_DESKTOP:-?}   parent='$(parent_cmd)'"
      echo "  inherited  GTK_IM_MODULE='$in_gtk' QT_IM_MODULE='$in_qt' XMODIFIERS='$in_xmod'"
      echo "  running    fcitx5=$(proc_running fcitx5 && echo yes || echo no) fcitx=$(proc_running fcitx && echo yes || echo no) ibus=$(proc_running ibus-daemon && echo yes || echo no)"
      echo "  modules    fcitx5=$(module_installed fcitx5 && echo yes || echo no) fcitx=$(module_installed fcitx && echo yes || echo no) ibus=$(module_installed ibus && echo yes || echo no) xim=$(module_installed xim && echo yes || echo no)"
      echo "  xim        servers='$(xim_servers)'"
      echo "  chosen     GTK_IM_MODULE='${ime:-<none>}' XMODIFIERS='${XMODIFIERS:-<none>}' GDK_BACKEND='${GDK_BACKEND:-auto}' ozone='${ozone:-native}'"
      echo "  overrides  $conf_desc"
      echo "  verdict    $verdict"
      echo "  log        $log_file"
      echo "  --- last lines ---"
      tail -n 20 "$log_file" 2>/dev/null | sed 's/^/  /'
      exit 0
      ;;
  esac
done

if [ -n "$ozone" ]; then
  set -- --ozone-platform="$ozone" "$@"
fi
if [ "$add_gpu_off" = "1" ]; then
  set -- --disable-gpu "$@"
fi

# Tells the app it is already running behind the wrapper, so its own
# input-method repair (packages/bruno-electron/src/index.js) does not re-exec a
# second time.
BRUNO_IME_RELAUNCH=1
export BRUNO_IME_RELAUNCH

say "exec  /@INSTALL_DIR@/@EXEC_BIN@ $*"
exec /@INSTALL_DIR@/@EXEC_BIN@ "$@"
"""

POSTINST = """#!/bin/sh
set -e
# Chromium's SUID sandbox binary must be root-owned and mode 4755. Some archive
# tools drop the setuid bit, so reapply it on every install.
if [ -f /opt/Bruno/chrome-sandbox ]; then
  chown root:root /opt/Bruno/chrome-sandbox || true
  chmod 4755 /opt/Bruno/chrome-sandbox || true
fi
# Refresh desktop database / icon cache when the helpers are present.
if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database -q /usr/share/applications || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
  gtk-update-icon-cache -q -t -f /usr/share/icons/hicolor || true
fi
exit 0
"""

POSTRM = """#!/bin/sh
set -e
if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database -q /usr/share/applications || true
fi
exit 0
"""


def control_file(args, installed_kb):
    depends = ", ".join(args.depends)
    return f"""Package: {args.package}
Version: {args.version}
Section: devel
Priority: optional
Architecture: {args.arch}
Maintainer: {args.maintainer}
Installed-Size: {installed_kb}
Depends: {depends}
Homepage: https://www.usebruno.com
Description: Opensource API Client for Exploring and Testing APIs
 Bruno is a fast, Git-friendly API client. It stores collections as plain
 files on disk so they can be versioned, reviewed and shared like source code,
 and supports REST, GraphQL, gRPC, WebSocket and SSE requests.
"""


def assert_dpkg_compatible(path):
    """Reject archives dpkg cannot read.

    Python defaults to PAX_FORMAT, which emits ``x`` extended headers for any
    path longer than 100 bytes. Electron ships paths like
    ./opt/Bruno/resources/app.asar.unpacked/node_modules/@lydell/node-pty-linux-arm64/prebuilds/linux-arm64/
    so PAX headers are unavoidable with the default format, and dpkg fails with
    "unsupported PAX tar header type 'x'". GNU_FORMAT encodes the same long
    names with the ``L`` header dpkg does understand.
    """
    bad = []
    long_names = 0
    with lzma.open(path, "rb") as fh:
        while True:
            hdr = fh.read(512)
            if len(hdr) < 512 or hdr == b"\0" * 512:
                break
            typeflag = hdr[156:157].decode("latin1")
            raw_size = hdr[124:136].split(b"\0")[0].decode("ascii", "replace").strip()
            try:
                size = int(raw_size, 8) if raw_size else 0
            except ValueError:
                size = 0
            if typeflag in ("x", "g"):
                name = hdr[0:100].split(b"\0")[0].decode("utf-8", "replace")
                bad.append((typeflag, name))
            elif typeflag == "L":
                long_names += 1
            remaining = ((size + 511) // 512) * 512
            while remaining > 0:
                chunk = min(remaining, 1 << 20)
                if not fh.read(chunk):
                    remaining = 0
                remaining -= chunk
    if bad:
        raise SystemExit(
            f"!! {os.path.basename(path)} contains {len(bad)} PAX header(s) dpkg cannot read: "
            + ", ".join(f"{t}:{n}" for t, n in bad[:3])
        )
    print(f"    {os.path.basename(path)}: GNU 格式校验通过（{long_names} 个长路径用 L 头编码，0 个 PAX 头）")


def build_data_tar(app_dir, icon_dir, workdir):
    """Create data.tar.xz and return (path, list of (md5, relpath))."""
    staging = os.path.join(workdir, "data")
    payload = os.path.join(staging, INSTALL_DIR)
    if not os.path.isdir(payload):
        if os.path.isdir(staging):
            shutil.rmtree(staging)
        os.makedirs(staging)
        shutil.copytree(app_dir, payload, symlinks=True)

    # The Electron binary is renamed and the launcher takes its name. Without
    # this, anything that calls /opt/Bruno/bruno directly -- a dock pin, a
    # shortcut copied to the desktop by an earlier build, a shell alias --
    # skips the wrapper and starts Electron with neither --ozone-platform nor
    # the input-method environment, which is exactly the difference reported
    # between "launch from the icon" and "launch from a terminal".
    real_bin = os.path.join(payload, BIN_EXEC)
    shipped_bin = os.path.join(payload, BIN_NAME)
    if os.path.isfile(shipped_bin) and not os.path.islink(shipped_bin):
        if os.path.exists(real_bin):
            os.remove(real_bin)
        os.replace(shipped_bin, real_bin)

    # Two copies of the same wrapper: /usr/bin/bruno for the desktop entry and
    # PATH, /opt/Bruno/bruno for every shortcut that points straight at the
    # install directory.
    launcher_body = LAUNCHER.replace("@EXEC_BIN@", BIN_EXEC).replace("@INSTALL_DIR@", INSTALL_DIR)
    for rel in (f"{INSTALL_DIR}/{BIN_NAME}", f"usr/bin/{BIN_NAME}"):
        dest = os.path.join(staging, rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if os.path.exists(dest) or os.path.islink(dest):
            os.remove(dest)
        with open(dest, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(launcher_body)
        os.chmod(dest, 0o755)

    apps_dir = os.path.join(staging, "usr/share/applications")
    os.makedirs(apps_dir, exist_ok=True)
    with open(os.path.join(apps_dir, f"{BIN_NAME}.desktop"), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(DESKTOP_ENTRY.format(bin=BIN_NAME))
    os.chmod(os.path.join(apps_dir, f"{BIN_NAME}.desktop"), 0o644)

    if icon_dir and os.path.isdir(icon_dir):
        for entry in sorted(os.listdir(icon_dir)):
            src_path = os.path.join(icon_dir, entry)
            if os.path.isdir(src_path):
                size = entry
                src = os.path.join(src_path, "apps", f"{BIN_NAME}.png")
                if not os.path.isfile(src):
                    src = os.path.join(src_path, f"{BIN_NAME}.png")
            elif entry.lower().endswith(".png") and "x" in entry:
                size = entry[:-4]
                src = src_path
            else:
                continue
            if os.path.isfile(src):
                dst_dir = os.path.join(staging, f"usr/share/icons/hicolor/{size}/apps")
                os.makedirs(dst_dir, exist_ok=True)
                shutil.copy2(src, os.path.join(dst_dir, f"{BIN_NAME}.png"))

    # Chromium SUID sandbox helper
    sandbox = os.path.join(staging, INSTALL_DIR, "chrome-sandbox")
    if os.path.isfile(sandbox):
        os.chmod(sandbox, 0o4755)

    md5s = []
    for root, _dirs, files in os.walk(staging):
        for name in files:
            full = os.path.join(root, name)
            if os.path.islink(full):
                continue
            rel = os.path.relpath(full, staging).replace(os.sep, "/")
            with open(full, "rb") as fh:
                md5s.append((hashlib.md5(fh.read()).hexdigest(), rel))

    out = os.path.join(workdir, "data.tar.xz")
    with tarfile.open(out, "w:xz", preset=6, format=tarfile.GNU_FORMAT) as tar:
        for entry in sorted(os.listdir(staging)):
            tar.add(os.path.join(staging, entry), arcname=f"./{entry}", filter=normalize)
    assert_dpkg_compatible(out)
    return out, md5s


def file_mode(arcname):
    base = os.path.basename(arcname)
    if base == "chrome-sandbox":
        return 0o4755
    if base in {BIN_NAME, BIN_EXEC, "electron", "chrome_crashpad_handler"}:
        return 0o755
    if base.endswith(".so") or ".so." in base or base.endswith(".node"):
        return 0o755
    return 0o644


def normalize(ti):
    ti.uid = 0
    ti.gid = 0
    ti.uname = "root"
    ti.gname = "root"
    ti.mtime = int(time.time())
    # Windows cannot represent unix modes, so the archive carries them explicitly.
    if ti.isdir():
        ti.mode = 0o755
    elif ti.issym():
        ti.mode = 0o777
    else:
        ti.mode = file_mode(ti.name)
    return ti


def build_control_tar(control_txt, md5s, workdir):
    staging = os.path.join(workdir, "control")
    if os.path.isdir(staging):
        shutil.rmtree(staging)
    os.makedirs(staging)

    with open(os.path.join(staging, "control"), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(control_txt)
    os.chmod(os.path.join(staging, "control"), 0o644)

    with open(os.path.join(staging, "md5sums"), "w", encoding="utf-8", newline="\n") as fh:
        for digest, rel in sorted(md5s, key=lambda x: x[1]):
            assert "\\" not in rel, f"md5sums 路径必须使用正斜杠: {rel}"
            fh.write(f"{digest}  {rel}\n")
    os.chmod(os.path.join(staging, "md5sums"), 0o644)

    for name, body in (("postinst", POSTINST), ("postrm", POSTRM)):
        path = os.path.join(staging, name)
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(body)

    # Windows text mode would turn these into CRLF. dpkg keeps the CR as part
    # of the field value / file name, so force LF and check the result.
    for name in ("control", "md5sums", "postinst", "postrm"):
        with open(os.path.join(staging, name), "rb") as fh:
            body = fh.read()
        if b"\r" in body:
            raise SystemExit(f"!! {name} 中存在 CR 字符，dpkg 会把它当作内容的一部分")

    modes = {"control": 0o644, "md5sums": 0o644, "postinst": 0o755, "postrm": 0o755}
    out = os.path.join(workdir, "control.tar.xz")
    with tarfile.open(out, "w:xz", preset=6, format=tarfile.GNU_FORMAT) as tar:
        for name in sorted(os.listdir(staging)):
            full = os.path.join(staging, name)
            info = tar.gettarinfo(full, arcname=f"./{name}")
            info.mode = modes.get(name, 0o644)
            info.uid = info.gid = 0
            info.uname = info.gname = "root"
            info.mtime = int(time.time())
            with open(full, "rb") as fh:
                tar.addfile(info, fh)
    assert_dpkg_compatible(out)
    return out


def ar_append(fh, name, data, mode=0o100644):
    header = (
        f"{name + '/':<16}"
        + f"{0:<12}"
        + f"{0:<6}"
        + f"{0:<6}"
        + f"{mode:o}".ljust(8)
        + f"{len(data):<10}"
        + "`\n"
    )
    header = header.encode("ascii")
    if len(header) != 60:
        raise ValueError(f"bad ar header length {len(header)} for {name}")
    fh.write(header)
    fh.write(data)
    if len(data) % 2:
        fh.write(b"\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--app-dir", required=True, help="electron-builder dir output")
    ap.add_argument("--version", required=True)
    ap.add_argument("--arch", default="arm64")
    ap.add_argument("--package", default="bruno")
    ap.add_argument("--output", required=True)
    ap.add_argument("--icon-dir", default="packages/bruno-electron/resources/icons/png")
    ap.add_argument(
        "--depends",
        default=(
            "libgtk-3-0,libnotify4,libnss3,libxss1,libxtst6,xdg-utils,"
            "libatspi2.0-0,libuuid1,libsecret-1-0,libasound2"
        ),
    )
    ap.add_argument("--maintainer", default="Bruno Software Inc <support@usebruno.com>")
    ap.add_argument("--reuse-tar", action="store_true", help="reuse existing data.tar.xz")
    ap.add_argument("--workdir", default=".uospkg/build", help="scratch directory for staging")
    args = ap.parse_args()

    args.depends = [d.strip() for d in args.depends.split(",") if d.strip()]
    app_dir = os.path.abspath(args.app_dir)
    if not os.path.isdir(app_dir):
        raise SystemExit(f"app dir not found: {app_dir}")

    total = 0
    for root, _dirs, files in os.walk(app_dir):
        for name in files:
            p = os.path.join(root, name)
            if not os.path.islink(p):
                total += os.path.getsize(p)
    installed_kb = max(1, total // 1024)

    workdir = os.path.abspath(args.workdir)
    # Keep an existing payload so a re-run only rebuilds the archive, not the
    # 490 MiB copy of the app directory.
    os.makedirs(workdir, exist_ok=True)

    data_tar_path = os.path.join(workdir, "data.tar.xz")
    if args.reuse_tar and os.path.exists(data_tar_path):
        staging = os.path.join(workdir, "data")
        md5s = []
        for root, _dirs, files in os.walk(staging):
            for name in files:
                full = os.path.join(root, name)
                if os.path.islink(full):
                    continue
                with open(full, "rb") as fh:
                    md5s.append((hashlib.md5(fh.read()).hexdigest(), os.path.relpath(full, staging)))
        data_tar = data_tar_path
        print(f"reusing existing data.tar.xz ({len(md5s)} files)")
    else:
        data_tar, md5s = build_data_tar(app_dir, args.icon_dir, workdir)
    control_tar = build_control_tar(control_file(args, installed_kb), md5s, workdir)

    os.makedirs(os.path.dirname(os.path.abspath(args.output)) or ".", exist_ok=True)
    with open(args.output, "wb") as out:
        out.write(b"!<arch>\n")
        ar_append(out, "debian-binary", b"2.0\n")
        with open(control_tar, "rb") as fh:
            ar_append(out, "control.tar.xz", fh.read())
        with open(data_tar, "rb") as fh:
            ar_append(out, "data.tar.xz", fh.read())

    size_mb = os.path.getsize(args.output) / 1024 / 1024
    print(f"wrote {args.output}  ({size_mb:.1f} MiB, installed {installed_kb/1024:.1f} MiB)")
    print(f"files: {len(md5s)}, arch: {args.arch}, version: {args.version}")


if __name__ == "__main__":
    main()
