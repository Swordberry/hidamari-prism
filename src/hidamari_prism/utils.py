import gettext
import json
import locale
import logging
import os
import shutil
import time
from pprint import pformat

import gi

try:
    gi.require_version("Wnck", "3.0")
    from gi.repository import Wnck
except (ValueError, ImportError):
    Wnck = None

import pydbus
from gi.repository import Gio, GLib

from hidamari_prism.commons import (
    AUTOSTART_DESKTOP_CONTENT,
    AUTOSTART_DESKTOP_CONTENT_FLATPAK,
    AUTOSTART_DESKTOP_PATH,
    AUTOSTART_DIR,
    CONFIG_DIR,
    CONFIG_KEY_DATA_SOURCE,
    CONFIG_KEY_HARDWARE_ACCEL,
    CONFIG_KEY_HARDWARE_ACCEL_AUTOFALLBACK,
    CONFIG_KEY_MUTE_WHEN_MAXIMIZED,
    CONFIG_KEY_PLAYLISTS,
    CONFIG_KEY_SHUFFLE,
    CONFIG_KEY_SHUFFLE_INDEPENDENT,
    CONFIG_PATH,
    CONFIG_TEMPLATE,
    CONFIG_VERSION,
    HARDWARE_ACCEL_AUTO,
    HARDWARE_ACCEL_OFF,
    HARDWARE_ACCEL_ON,
    LOGGER_NAME,
    MODE_VIDEO,
    PROJECT,
    TRANSLATION_DOMAIN,
    VIDEO_WALLPAPER_DIR,
)

logger = logging.getLogger(LOGGER_NAME)


def init_translations(localedir):
    """Bind the gettext text domain for the current process.

    The forkserver children (GUI, systray) don't inherit the launcher's gettext
    setup, so each entry point binds it itself. We bind at both the C-library
    level (for GtkBuilder/.ui strings) and the Python level (for _()); missing
    catalogs simply fall back to the original strings, so this can't crash.
    """
    try:
        locale.bindtextdomain(TRANSLATION_DOMAIN, localedir)
        locale.textdomain(TRANSLATION_DOMAIN)
    except (AttributeError, OSError) as e:
        logger.debug("[i18n] C locale bind skipped: %s", e)
    gettext.bindtextdomain(TRANSLATION_DOMAIN, localedir)
    gettext.textdomain(TRANSLATION_DOMAIN)


def is_gnome():
    """
    Check if current DE is GNOME or not.
    On Ubuntu 20.04, $XDG_CURRENT_DESKTOP = ubuntu:GNOME
    On Fedora 34, $XDG_CURRENT_DESKTOP = GNOME
    Hence we do the detection by looking for the word "gnome"
    """
    return "gnome" in str(os.environ.get("XDG_CURRENT_DESKTOP") or "").lower()


def is_wayland():
    """
    Check if current session is Wayland or not.
    $XDG_SESSION_TYPE = x11 | wayland
    """
    return os.environ.get("XDG_SESSION_TYPE") == "wayland"


def is_kde():
    """
    Check if current DE is KDE Plasma or not.
    On Plasma 5/6, $XDG_CURRENT_DESKTOP is typically "KDE".
    Some distributions set "KDE:Plasma" or "X-KDE-..."; match both words.
    """
    desktop = str(os.environ.get("XDG_CURRENT_DESKTOP") or "").lower()
    return "kde" in desktop or "plasma" in desktop


def is_flatpak():
    """
    Check if Hidamari_Prism is a Flatpak
    Reference:
    https://gitlab.gnome.org/jrb/crosswords/-/blob/master/src/crosswords-init.c#L179
    """
    return os.path.isfile("/.flatpak-info")


ENVIRONMENT_PROFILE_PATH = os.path.join(CONFIG_DIR, "environment.json")


def detect_environment_profile():
    """Detect the runtime environment and return the matching code profile.

    The profile is stored on first launch so the app can consistently pick the
    environment-specific code paths (GNOME/X11, KDE/Wayland, etc.) without
    re-probing in ad-hoc ways. Detection itself is still based on live system
    signals; this record makes the selection explicit and stable.
    """
    desktop = "gnome" if is_gnome() else "kde" if is_kde() else "other"
    session = "wayland" if is_wayland() else "x11"
    if desktop == "gnome":
        profile = "gnome-wayland" if session == "wayland" else "gnome-x11"
    elif desktop == "kde":
        profile = "kde-wayland" if session == "wayland" else "kde-x11"
    else:
        profile = f"other-{session}"
    return {
        "profile": profile,
        "desktop": desktop,
        "session": session,
        "is_flatpak": is_flatpak(),
    }


def ensure_environment_profile():
    """Check/store the environment profile on first launch and return it.

    Existing installs get the file created on their next launch. The stored
    profile is updated if the detected environment changes (e.g. GNOME -> KDE
    session), so the app switches to the proper code for the current system.
    """
    detected = detect_environment_profile()
    stored = None
    try:
        with open(ENVIRONMENT_PROFILE_PATH, encoding="utf-8") as f:
            stored = json.load(f)
    except (OSError, ValueError, TypeError):
        stored = None

    if stored != detected:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        with open(ENVIRONMENT_PROFILE_PATH, "w", encoding="utf-8") as f:
            json.dump(detected, f, indent=3)
            f.write("\n")
        action = "Initialized" if stored is None else "Updated"
        logger.info(f"[Env] {action} environment profile: {detected['profile']}")
    else:
        logger.debug(f"[Env] Environment profile: {detected['profile']}")
    return detected


def setup_autostart(autostart):
    if is_flatpak():
        """
        Use portal to autostart for Flatpak
        Documentation:
        https://libportal.org/method.Portal.request_background.html
        https://libportal.org/method.Portal.request_background_finish.html
        """

        gi.require_version("Xdp", "1.0")
        from gi.repository import Xdp

        xdp = Xdp.Portal.new()

        # Request Autostart
        xdp.request_background(
            None,  # parent
            "Autostart Hidamari_Prism in background",  # reason
            ["hidamari_prism", "-b"],  # commandline
            Xdp.BackgroundFlags.AUTOSTART if autostart else Xdp.BackgroundFlags.NONE,  # flags
            None,  # cancellable
            lambda portal, result, user_data: logger.debug(
                f"[Utils] autostart={autostart}, request_background sucess={portal.request_background_finish(result)}"
            ),  # callback
            None,  # user_data
        )

    os.makedirs(AUTOSTART_DIR, exist_ok=True)
    logger.debug(f"[Utils] autostart={autostart}, path={AUTOSTART_DESKTOP_PATH}")
    if autostart:
        with open(AUTOSTART_DESKTOP_PATH, mode="w") as f:
            if is_flatpak():
                # Write files to the sandbox as well, for the following reasons:
                # (1) So that we know if autostart is enabled by looking the file in sandbox
                # (2) Acts as a fallback in case the portal doesn't work
                f.write(AUTOSTART_DESKTOP_CONTENT_FLATPAK)
            else:
                f.write(AUTOSTART_DESKTOP_CONTENT)
    else:
        if os.path.isfile(AUTOSTART_DESKTOP_PATH):
            os.remove(AUTOSTART_DESKTOP_PATH)

    # Clean stale duplicate Hidamari autostart entries that would launch the GUI
    # (missing -b/--background). Keeps the canonical file and any entry that
    # already uses background mode.
    try:
        for name in os.listdir(AUTOSTART_DIR):
            if not name.endswith(".desktop") or "Hidamari_Prism" not in name:
                continue
            path = os.path.join(AUTOSTART_DIR, name)
            if os.path.realpath(path) == os.path.realpath(AUTOSTART_DESKTOP_PATH):
                continue
            try:
                with open(path, encoding="utf-8", errors="ignore") as f:
                    content = f.read()
            except OSError:
                continue
            if "hidamari_prism" not in content.lower() and PROJECT not in content:
                continue
            has_bg = ("hidamari_prism -b" in content) or ("hidamari_prism --background" in content)
            if not has_bg:
                os.remove(path)
                logger.info(f"[Utils] Removed stale autostart entry without -b: {path}")
    except OSError as e:
        logger.debug(f"[Utils] autostart cleanup skipped: {e}")


def get_video_paths():
    """Return the playable wallpaper files (videos *and* static images) in the
    Hidamari Prism folder. Images are included so they can be used as static
    wallpapers alongside videos."""
    # Prefer configured dir; fall back to common locations when the configured
    # path is unavailable (e.g. sandbox/portal differences).
    candidates = [VIDEO_WALLPAPER_DIR]
    home = os.environ.get("HOME", "")
    for path in (
        os.path.join(home, "Videos", "Hidamari_Prism"),
        os.path.join(home, "Hidamari_Prism"),
    ):
        if path not in candidates:
            candidates.append(path)
    base_dir = next((p for p in candidates if os.path.isdir(p)), None)
    if base_dir is None:
        return []
    file_list = []
    try:
        names = os.listdir(base_dir)
    except OSError:
        return []
    for filename in names:
        filepath = os.path.join(base_dir, filename)
        try:
            file = Gio.file_new_for_path(filepath)
            info = file.query_info("standard::content-type", Gio.FileQueryInfoFlags.NONE, None)
            mime_type = info.get_content_type() or ""
        except Exception:
            continue
        if "video" in mime_type or "image" in mime_type:
            file_list.append(filepath)
    return sorted(file_list)


def is_static_image(path):
    """Return True if the given path is a static image (png/jpg/etc.) rather
    than a video. Used to switch the player between looping video and a static
    image rendered through VLC's image demuxer."""
    try:
        file = Gio.file_new_for_path(path)
        info = file.query_info(
            "standard::content-type", Gio.FileQueryInfoFlags.NONE, None
        )
        mime_type = info.get_content_type()
    except GLib.Error:
        return False
    return mime_type.startswith("image/")


"""
GNOME extension utils
"""


def gnome_extension_is_enabled(extension_name: str):
    try:
        gnome_ext = pydbus.SessionBus().get("org.gnome.Shell.Extensions")
        info: dict = gnome_ext.GetExtensionInfo(extension_name)
        return info["state"] == 1  # ENABLE = 1
    except Exception as e:  # noqa: BLE001
        logger.debug(f"[Utils] gnome_extension_is_enabled failed for {extension_name}: {e}")
        return False


def gnome_extension_set_enable(extension_name: str):
    try:
        gnome_ext = pydbus.SessionBus().get("org.gnome.Shell.Extensions")
        success: bool = gnome_ext.EnableExtension(extension_name)
        return success
    except Exception as e:  # noqa: BLE001
        logger.debug(f"[Utils] gnome_extension_set_enable failed for {extension_name}: {e}")
        return False


def gnome_extension_set_disable(extension_name: str):
    try:
        gnome_ext = pydbus.SessionBus().get("org.gnome.Shell.Extensions")
        success: bool = gnome_ext.DisableExtension(extension_name)
        return success
    except Exception as e:  # noqa: BLE001
        logger.debug(f"[Utils] gnome_extension_set_disable failed for {extension_name}: {e}")
        return False


def gnome_extension_is_installed(extension_name: str):
    try:
        gnome_ext = pydbus.SessionBus().get("org.gnome.Shell.Extensions")
        installed: dict = gnome_ext.ListExtensions()
        return extension_name in installed.keys()
    except Exception as e:  # noqa: BLE001
        logger.debug(f"[Utils] gnome_extension_is_installed failed for {extension_name}: {e}")
        return False


def gnome_desktop_icon_workaround():
    """
    Workaround for GNOME desktop icon extensions not displaying the icons on top of Hidamari_Prism.
    Call this right after the wallpaper is shown.
    """
    if not is_gnome():
        return
    extension_list = [
        "ding@rastersoft.com",
        "desktopicons-neo@darkdemon",
        "gtk4-ding@smedius.gitlab.com",
        "zorin-desktop-icons@zorinos.com",
    ]
    for ext in extension_list:
        # Check if installed and enabled
        if gnome_extension_is_installed(ext) and gnome_extension_is_enabled(ext):
            # Reload the extension
            logger.info(f"[Utils] Apply workaround for {ext}")
            gnome_extension_set_disable(ext)
            gnome_extension_set_enable(ext)


"""
Handlers
"""


class ActiveHandler:
    """
    Handler for monitoring screen lock
    GNOME:
    https://gitlab.gnome.org/GNOME/gnome-shell/-/blob/main/data/dbus-interfaces/org.gnome.ScreenSaver.xml
    Cinamon:
    https://github.com/linuxmint/cinnamon-screensaver/blob/master/libcscreensaver/org.cinnamon.ScreenSaver.xml
    Freedesktop:
    https://github.com/KDE/kscreenlocker/blob/master/dbus/org.freedesktop.ScreenSaver.xml
    """

    def __init__(self, on_active_changed: callable):
        self.session_bus = pydbus.SessionBus()
        self.proxies = []
        self.signal_subscriptions = []

        screensaver_list = [
            "org.gnome.ScreenSaver",
            "org.cinnamon.ScreenSaver",
            "org.freedesktop.ScreenSaver",
        ]
        for s in screensaver_list:
            try:
                proxy = self.session_bus.get(s)
                # Store proxy reference to prevent garbage collection
                self.proxies.append(proxy)
                subscription = proxy.ActiveChanged.connect(on_active_changed)
                self.signal_subscriptions.append((proxy, subscription))
            except GLib.Error:
                pass

    def cleanup(self):
        """Cleanup signal subscriptions"""
        # pydbus has no disconnect; connections drop when the proxies are GC'd
        self.signal_subscriptions.clear()
        self.proxies.clear()


class EndSessionHandler:
    """
    Handler for monitoring end session
    References:
    https://github.com/backloop/gendsession

    PrepareForShutdown() signal from logind is not handled
    https://gitlab.gnome.org/GNOME/gnome-shell/-/issues/787
    """

    def __init__(self, on_end_session: callable):
        self.on_end_session = on_end_session

        if is_gnome():
            try:
                session_bus = pydbus.SessionBus()
                proxy = session_bus.get("org.gnome.SessionManager")
                client_id = proxy.RegisterClient("", "")
                self.session_client = session_bus.get("org.gnome.SessionManager", client_id)
                self.session_client.QueryEndSession.connect(self.__query_end_session_handler_gnome)
                self.session_client.EndSession.connect(self.__end_session_handler_gnome)
            except Exception as e:
                logger.debug(f"[EndSessionHandler] GNOME session registration unavailable: {e}")
        else:
            try:
                system_bus = pydbus.SystemBus()
                proxy = system_bus.get(".login1")
                proxy.PrepareForShutdown.connect(self.__end_session_handler)
            except Exception as e:
                logger.debug(f"[EndSessionHandler] login1 unavailable: {e}")

    def __end_session_response_gnome(self, ok=True):
        if ok:
            self.session_client.EndSessionResponse(True, "")
        else:
            self.session_client.EndSessionResponse(False, "Not ready")

    def __query_end_session_handler_gnome(self, flags):
        # Ignore flags, always agree on the QueryEndSesion
        self.__end_session_response_gnome(True)

    def __end_session_handler_gnome(self, flags):
        logger.debug("[EndSessionHandler] called")
        self.on_end_session()
        self.__end_session_response_gnome(True)

    def __end_session_handler(self, *_):
        logger.debug("[EndSessionHandler] called")
        self.on_end_session()


WINDOW_STATE_ALL_MONITORS = "__all__"


def _best_monitor_for_rect(rects, x, y, w, h):
    """Return the monitor model whose geometry overlaps the given window rect
    the most; falls back to the monitor whose center is nearest."""
    cx, cy = x + w / 2, y + h / 2
    best_overlap = -1
    best_model_overlap = None
    best_dist = float("inf")
    best_model_dist = None
    for model, (mx, my, mw, mh) in rects.items():
        ox = max(0, min(x + w, mx + mw) - max(x, mx))
        oy = max(0, min(y + h, my + mh) - max(y, my))
        area = ox * oy
        if area > best_overlap:
            best_overlap = area
            best_model_overlap = model
        dcx, dcy = mx + mw / 2, my + mh / 2
        dist = (cx - dcx) ** 2 + (cy - dcy) ** 2
        if dist < best_dist:
            best_dist = dist
            best_model_dist = model
    if best_overlap > 0:
        return best_model_overlap
    return best_model_dist


class WindowHandler:
    """
    Handler for monitoring window events (maximized and fullscreen mode) for X11

    Reports which monitors currently have a maximized or fullscreen window, so
    only the wallpapers behind that window pause (the other monitors keep
    playing). ``get_monitor_rects`` is a callable returning
    ``{model: (x, y, w, h)}`` geometry for every monitor; it is used to
    attribute a blocking window to its monitor.
    """

    def __init__(self, on_window_state_changed: callable, get_monitor_rects=None):
        if Wnck is None:
            raise RuntimeError("Wnck is not available")
        self.on_window_state_changed = on_window_state_changed
        self.get_monitor_rects = get_monitor_rects
        self.screen = Wnck.Screen.get_default()
        self.screen.force_update()

        # Store signal handler IDs for cleanup
        self.signal_handlers = []
        self.window_signal_handlers = {}

        # Connect screen signals and store handler IDs
        handler_id = self.screen.connect("window-opened", self.window_opened, None)
        self.signal_handlers.append((self.screen, handler_id))

        handler_id = self.screen.connect("window-closed", self.eval, None)
        self.signal_handlers.append((self.screen, handler_id))

        handler_id = self.screen.connect("active-workspace-changed", self.eval, None)
        self.signal_handlers.append((self.screen, handler_id))

        # Connect to existing windows
        for window in self.screen.get_windows():
            self._connect_window(window)

        self.prev_state = None
        # Initial check
        self.eval()

    def _connect_window(self, window):
        """Connect to a window and store the handler ID"""
        if window not in self.window_signal_handlers:
            handler_id = window.connect("state-changed", self.eval, None)
            self.window_signal_handlers[window] = handler_id

    def window_opened(self, screen, window, _):
        self._connect_window(window)

    def _busy_monitors(self):
        busy = set()
        rects = self.get_monitor_rects() if self.get_monitor_rects else {}
        can_attribute = bool(rects)
        for window in self.screen.get_windows():
            base_state = not Wnck.Window.is_minimized(window) and Wnck.Window.is_on_workspace(
                window, self.screen.get_active_workspace()
            )
            # Pause only for fullscreen windows: a maximized window still
            # leaves the wallpaper visible on other monitors (and the user may
            # want animation visible around it), but a fullscreen window covers it.
            blocked = Wnck.Window.is_fullscreen(window) and base_state
            if not blocked:
                continue
            if can_attribute:
                try:
                    geom = window.get_geometry()
                    x, y, w, h = geom
                    model = _best_monitor_for_rect(rects, x, y, w, h)
                except Exception:  # noqa: BLE001
                    model = None
                if model:
                    busy.add(model)
                else:
                    busy.add(WINDOW_STATE_ALL_MONITORS)
            else:
                busy.add(WINDOW_STATE_ALL_MONITORS)
        return busy

    def eval(self, *args):
        cur_state = {"busy_monitors": self._busy_monitors()}
        if self.prev_state is None or self.prev_state != cur_state:
            self.prev_state = cur_state
            self.on_window_state_changed(cur_state)
            logger.debug(f"[WindowHandler] busy monitors: {sorted(cur_state['busy_monitors'])}")

    def cleanup(self):
        """Cleanup all signal handlers to prevent memory leaks"""
        # Disconnect screen signals
        for obj, handler_id in self.signal_handlers:
            try:
                obj.disconnect(handler_id)
            except Exception as e:
                logger.warning(f"[WindowHandler] Error disconnecting screen signal: {e}")
        self.signal_handlers.clear()

        # Disconnect window signals
        for window, handler_id in self.window_signal_handlers.items():
            try:
                window.disconnect(handler_id)
            except Exception as e:
                logger.warning(f"[WindowHandler] Error disconnecting window signal: {e}")
        self.window_signal_handlers.clear()


GNOME_EXTENSION_UUID = "window-state@io.github.swordberry.Hidamari_Prism"


def _app_data_dir():
    """The app's own ~/.var/app/<appid> dir, writable by the sandbox and,
    via the absolute path, by the host-side GNOME Shell extension too."""
    return os.path.join(os.path.expanduser("~"), ".var", "app", PROJECT)


def _gnome_extension_state_path():
    return os.path.join(_app_data_dir(), "window_state")


def wayland_window_state():
    """Parse the state file mirror written by the bundled GNOME Shell
    extension, or None if it is not available (extension disabled/absent).

    The file lists one monitor per line, keyed by monitor connector name (the
    same names Gdk reports via ``Monitor.get_model()``)::

        eDP-1=m
        HDMI-A-1=f

    where the value describes the blocking window on that monitor (``m``
    maximized, ``f`` fullscreen, ``m+f`` both). The app pauses only the
    wallpaper(s) on monitors that appear here, so a maximized window on one
    screen no longer freezes the wallpapers on the other screens.
    """
    try:
        with open(_gnome_extension_state_path(), encoding="utf-8") as f:
            busy = set()
            for line in f:
                if "=" not in line:
                    continue
                key, _, value = line.strip().partition("=")
                value = value.strip()
                if key in ("m", "f"):
                    continue  # legacy all-monitors format
                if value and value != "0":
                    busy.add(key)
        return {"busy_monitors": busy}
    except OSError:
        return None


def window_state_extension_ready():
    """True when the bundled GNOME Shell extension is installed and enabled."""
    if not is_gnome():
        return False
    try:
        shell = pydbus.SessionBus().get("org.gnome.Shell", "/org/gnome/Shell")
        info = shell.GetExtensionInfo(GNOME_EXTENSION_UUID)
        return str(info.get("state", -1)) == "1"  # ENABLED
    except Exception:  # noqa: BLE001
        return False


def window_state_extension_installed():
    """True when the bundled GNOME Shell extension's files already exist in
    the host extensions directory. This is the "already set up" check used to
    avoid re-showing the install prompt on every toggle."""
    if not is_gnome():
        return False
    ext_dir = os.path.join(
        os.path.expanduser("~"), ".local", "share", "gnome-shell", "extensions"
    )
    dest = os.path.join(ext_dir, GNOME_EXTENSION_UUID)
    return os.path.isfile(os.path.join(dest, "metadata.json")) and os.path.isfile(
        os.path.join(dest, "extension.js")
    )


def ensure_window_state_extension(pkgdatadir):
    """Install (once) the bundled GNOME Shell extension and ask Shell to enable
    it, so the wallpaper can detect maximized/fullscreen windows under GNOME
    Wayland. Returns (ok, message).

    GNOME Shell only discovers brand-new extension directories at session
    start (a documented limitation), so even after the files are copied and
    EnableExtension is accepted, the extension cannot run until the user
    restarts their session at least once. `ok` therefore reflects that the
    files were installed and Shell accepted the enable request; callers should
    treat a True result as "installed, working after a session restart" unless
    window_state_extension_ready() is already True."""
    if not is_gnome():
        return False, "GNOME Shell window detection is only supported on GNOME."
    if not pkgdatadir:
        return False, "Bundled GNOME Shell extension files are missing."

    src = os.path.join(pkgdatadir, "extensions", GNOME_EXTENSION_UUID)
    if not os.path.isdir(src):
        return False, "Bundled GNOME Shell extension files are missing."

    # GNOME Shell reads extensions from the HOST ~/.local/share/gnome-shell/
    # extensions. In the sandbox XDG_DATA_HOME is redirected to the app's own
    # ~/.var/app/<appid>/data, so GLib.get_user_data_dir() would point at the
    # wrong (invisible-to-Shell) location -- build the path from $HOME instead.
    extensions_dir = os.path.join(
        os.path.expanduser("~"), ".local", "share", "gnome-shell", "extensions"
    )
    dest = os.path.join(extensions_dir, GNOME_EXTENSION_UUID)
    try:
        os.makedirs(extensions_dir, exist_ok=True)
        if not os.path.isdir(dest):
            shutil.copytree(src, dest)
        else:
            # Refresh anything missing, keep any user tweaks to existing files.
            for name in os.listdir(src):
                src_file = os.path.join(src, name)
                dst_file = os.path.join(dest, name)
                if not os.path.exists(dst_file):
                    shutil.copy2(src_file, dst_file)
    except OSError as e:
        return False, f"Couldn't install the GNOME Shell extension: {e}"

    # Ask GNOME Shell to enable it. GNOME Shell cannot discover a brand-new
    # extension directory until the session is restarted; EnableExtension
    # therefore only succeeds once the directory is already known (previous
    # install). Both cases are acceptable -- the feature takes effect after the
    # user logs back in.
    try:
        shell = pydbus.SessionBus().get("org.gnome.Shell", "/org/gnome/Shell")
    except Exception as e:  # noqa: BLE001
        return False, f"Couldn't reach GNOME Shell: {e}"

    known = False
    for _ in range(10):
        try:
            if GNOME_EXTENSION_UUID in shell.ListExtensions():
                known = True
                break
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.5)

    if known:
        for _ in range(10):
            try:
                shell.EnableExtension(GNOME_EXTENSION_UUID)
                if window_state_extension_ready():
                    return True, ""
            except Exception as e:  # noqa: BLE001
                logger.error(f"[Extension] EnableExtension failed: {e}")
            time.sleep(0.5)
        return False, (
            "The extension files were installed but GNOME Shell could not "
            "enable them. Check the GNOME Extensions settings."
        )

    # Extension is fresh: GNOME Shell will only see it after a session
    # restart. Files are in place; the activity resumes on next login.
    logger.info("[Extension] New extension installed; awaits session restart")
    return True, "RELOAD_REQUIRED"


"""
KDE Plasma (KWin) helpers
"""

KDE_WINDOW_STATE_SCRIPT_ID = "hidamari-prism-window-state"

# Saved the first time a static frame is applied so a crash (or a kill while
# the generated frame is still set) cannot make the app mistake its own
# wallpaper for the user's original on the next launch.
KDE_WALLPAPER_SNAPSHOT_PATH = os.path.join(
    CONFIG_DIR, "kde-original-wallpapers.json"
)

_KWIN_SCRIPT = r"""
// Hidamari Prism - KWin window-state reporter.
//
// KWin's scripting API can see every window even on Wayland. This script
// reports every maximized/fullscreen window on the current desktop to the
// running Hidamari Prism video player, which maps each window to a Gdk monitor
// and pauses only the wallpaper(s) behind it.
//
// Each entry is sent as "outputName|x,y,w,h" (entries separated by ";").
// The output name lets the player match KWin's output to the Gdk monitor even
// though XWayland scales the coordinates Gdk reports for the wallpaper windows.
// The rectangle is a fallback for KWin builds without output names.

var _hpConnected = [];
var _hpLastPayload = null;

function _hpAllWindows() {
    if (typeof workspace.windowList === "function")
        return workspace.windowList();
    if (typeof workspace.clientList === "function")
        return workspace.clientList();
    return [];
}

function _hpIsOnCurrentDesktop(w) {
    try {
        if (!w.desktops || w.desktops.length === 0)
            return true; // on all desktops
        var current = workspace.currentDesktop;
        for (var i = 0; i < w.desktops.length; i++) {
            if (w.desktops[i] === current)
                return true;
        }
        return false;
    } catch (e) {
        return true;
    }
}

function _hpReport() {
    var rects = [];
    var wins = _hpAllWindows();
    for (var i = 0; i < wins.length; i++) {
        var w = wins[i];
        if (!w || w.deleted)
            continue;
        if (w.desktopWindow || w.dock || w.minimized)
            continue;
        if (!_hpIsOnCurrentDesktop(w))
            continue;
        var blocked = false;
        try {
            // Fullscreen only (not maximized): keep wallpaper animating unless
            // a window actually covers the screen.
            blocked = !!w.fullScreen;
        } catch (e) {
            blocked = false;
        }
        if (!blocked)
            continue;
        var name = "";
        try {
            if (w.output && w.output.name)
                name = ("" + w.output.name).replace(/[|;]/g, "");
        } catch (e) {}
        try {
            var g = w.frameGeometry;
            rects.push(name + "|" + Math.round(g.x) + "," + Math.round(g.y) + "," +
                       Math.round(g.width) + "," + Math.round(g.height));
        } catch (e) {}
    }
    // KWin fires geometry/activation signals very frequently (e.g. on every
    // pixel of a window drag). Only cross the D-Bus boundary when the set of
    // blocking windows actually changed; the player would discard identical
    // payloads anyway, but sending them still costs KWin and player CPU.
    var payload = rects.join(";");
    if (payload === _hpLastPayload)
        return;
    try {
        callDBus("io.github.swordberry.Hidamari_Prism.player",
                 "/io/github/swordberry/Hidamari_Prism/player",
                 "io.github.swordberry.hidamari_prism.player",
                 "report_window_state", payload);
        _hpLastPayload = payload;
    } catch (e) {}
}

function _hpOnGeometryChanged(w) {
    // Moving/resizing an ordinary window cannot change which monitors are
    // blocked. Only fullscreen windows need to report when their frame moves
    // between outputs.
    try {
        if (w && w.fullScreen)
            _hpReport();
    } catch (e) {}
}

function _hpSafeConnect(obj, signal, callback) {
    try {
        if (obj && obj[signal] && typeof obj[signal].connect === "function")
            obj[signal].connect(callback);
    } catch (e) {}
}

function _hpConnectWindow(w) {
    if (!w || _hpConnected.indexOf(w) !== -1)
        return;
    _hpConnected.push(w);
    // KWin 6 names; the KWin 5 equivalents are harmless if absent.
    _hpSafeConnect(w, "fullScreenChanged", _hpReport);
    _hpSafeConnect(w, "minimizedChanged", _hpReport);
    // Bind the window explicitly: KWin versions differ on whether this signal
    // passes the old geometry, the window, or no argument at all.
    _hpSafeConnect(w, "frameGeometryChanged", function () {
        _hpOnGeometryChanged(w);
    });
    _hpSafeConnect(w, "desktopsChanged", _hpReport);
    _hpSafeConnect(w, "outputChanged", _hpReport);
    _hpSafeConnect(w, "clientFullScreenSet", _hpReport);
    _hpSafeConnect(w, "closed", function () {
        var i = _hpConnected.indexOf(w);
        if (i !== -1)
            _hpConnected.splice(i, 1);
        // Closing a maximized/fullscreen window unblocks its monitor; without
        // this the wallpaper would stay paused until some other event fired.
        _hpReport();
    });
}

function _hpStart() {
    var wins = _hpAllWindows();
    for (var i = 0; i < wins.length; i++)
        _hpConnectWindow(wins[i]);
    _hpSafeConnect(workspace, "windowAdded", _hpConnectWindow);
    _hpSafeConnect(workspace, "clientAdded", _hpConnectWindow);
    _hpSafeConnect(workspace, "windowRemoved", function (w) {
        var i = _hpConnected.indexOf(w);
        if (i !== -1)
            _hpConnected.splice(i, 1);
        _hpReport();
    });
    _hpSafeConnect(workspace, "currentDesktopChanged", _hpReport);
    _hpReport();
}

_hpStart();
"""

_KWIN_METADATA = """{
    "KPlugin": {
        "Id": "hidamari-prism-window-state",
        "Name": "Hidamari Prism Window State",
        "Description": "Reports maximized and fullscreen windows to Hidamari Prism",
        "Icon": "preferences-system-windows",
        "License": "GPL-3.0-or-later",
        "Version": "1.0"
    },
    "X-Plasma-API": "javascript",
    "X-Plasma-MainScript": "code/main.js"
}
"""


def _kde_script_dir():
    return os.path.join(
        os.path.expanduser("~"),
        ".local",
        "share",
        "kwin",
        "scripts",
        KDE_WINDOW_STATE_SCRIPT_ID,
    )


def _write_if_changed(path, content):
    """Write ``content`` only when it differs from the file on disk.

    KWin scripts are re-installed every time the player starts or window
    detection is enabled. Avoid pointless disk writes (and the resulting
    inotify wakeups) when the bundled script has not changed.
    """
    try:
        with open(path, encoding="utf-8") as f:
            if f.read() == content:
                return
    except OSError:
        pass
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)


def _install_kwin_script():
    """Write the bundled KWin script to the host's KWin scripts directory.

    KWin runs outside the Flatpak sandbox and can only read files on the host,
    so the script must live at a host-visible path. The Flatpak manifest grants
    write access to ``~/.local/share/kwin`` for exactly this purpose. Returns
    the absolute path to ``main.js``.
    """
    script_dir = _kde_script_dir()
    code_dir = os.path.join(script_dir, "contents", "code")
    os.makedirs(code_dir, exist_ok=True)
    main_path = os.path.join(code_dir, "main.js")
    _write_if_changed(main_path, _KWIN_SCRIPT)
    _write_if_changed(os.path.join(script_dir, "metadata.json"), _KWIN_METADATA)
    return main_path


def _kwin_scripting_proxy():
    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    return Gio.DBusProxy.new_sync(
        bus,
        Gio.DBusProxyFlags.NONE,
        None,
        "org.kde.KWin",
        "/Scripting",
        "org.kde.kwin.Scripting",
        None,
    )


def _kwin_load_script(main_path):
    """(Re)load and start the KWin script. Safe to call repeatedly."""
    proxy = _kwin_scripting_proxy()
    try:
        proxy.call_sync(
            "unloadScript",
            GLib.Variant("(s)", (KDE_WINDOW_STATE_SCRIPT_ID,)),
            0,
            -1,
            None,
        )
    except GLib.Error:
        pass
    proxy.call_sync(
        "loadScript",
        GLib.Variant("(ss)", (main_path, KDE_WINDOW_STATE_SCRIPT_ID)),
        0,
        -1,
        None,
    )
    proxy.call_sync("start", None, 0, -1, None)


def _kwin_unload_script():
    try:
        proxy = _kwin_scripting_proxy()
        proxy.call_sync(
            "unloadScript",
            GLib.Variant("(s)", (KDE_WINDOW_STATE_SCRIPT_ID,)),
            0,
            -1,
            None,
        )
    except Exception as e:  # noqa: BLE001
        logger.debug(f"[Utils] couldn't unload KWin script: {e}")


def ensure_kde_window_detection():
    """Install/load the KWin script that reports maximized/fullscreen windows.

    Returns ``(ok, message)`` like ``ensure_window_state_extension``. Unlike
    GNOME, KWin scripts can be loaded immediately through D-Bus, so no session
    restart is required.
    """
    if not is_kde():
        return False, "KWin window detection is only supported on KDE Plasma."
    try:
        main_path = _install_kwin_script()
    except OSError as e:
        return False, f"Couldn't install the KWin script: {e}"
    try:
        _kwin_load_script(main_path)
    except Exception as e:  # noqa: BLE001
        return False, f"Couldn't load the KWin script: {e}"
    return True, ""


def _monitor_model_for_output(name, monitor_rects):
    """Map a KWin output name (e.g. ``DP-2``) to a Gdk monitor model.

    Gdk models sometimes append the monitor's EDID name (``DP-2-D40f-J09``), so
    an exact match is tried first, then a unique name-with-separator prefix
    match. Returns ``None`` when the output cannot be identified unambiguously.
    """
    name = str(name or "").strip().lower()
    if not name:
        return None
    for model in monitor_rects:
        if model.lower() == name:
            return model
    matches = []
    for model in monitor_rects:
        m = model.lower()
        if m.startswith(name + "-") or name.startswith(m + "-"):
            matches.append(model)
    if len(matches) == 1:
        return matches[0]
    return None


def busy_monitors_from_kwin(payload, monitor_rects):
    """Translate a KWin window-state payload into busy monitor models.

    The payload is ``name|x,y,w,h`` entries separated by ``;``. The output name
    is preferred; when KWin cannot report one (or it does not match a Gdk
    monitor) the rectangle is used. Windows that cannot be attributed make
    every wallpaper pause, which is the safe fallback.
    """
    busy = set()
    for chunk in str(payload or "").split(";"):
        if not chunk:
            continue
        name, _, rect = chunk.partition("|")
        model = _monitor_model_for_output(name, monitor_rects)
        if model is None and rect:
            parts = rect.split(",")
            if len(parts) == 4:
                try:
                    x, y, w, h = (float(p) for p in parts)
                except ValueError:
                    x = y = w = h = None
                if x is not None:
                    model = (
                        _best_monitor_for_rect(monitor_rects, x, y, w, h)
                        if monitor_rects
                        else None
                    )
        busy.add(model if model else WINDOW_STATE_ALL_MONITORS)
    return busy


def busy_monitors_from_rects(rects, monitor_rects):
    """Map blocking-window rectangles to Gdk monitor models.

    ``rects`` is an iterable of ``(x, y, w, h)`` in the compositor's logical
    coordinate space; ``monitor_rects`` is ``{model: (x, y, w, h)}`` from
    ``VideoPlayer._monitor_rects``. Windows that cannot be attributed to a
    monitor make every wallpaper pause, which is the safe fallback.
    """
    busy = set()
    for x, y, w, h in rects:
        model = _best_monitor_for_rect(monitor_rects, x, y, w, h) if monitor_rects else None
        busy.add(model if model else WINDOW_STATE_ALL_MONITORS)
    return busy


"""
KDE Plasma static wallpaper helpers
"""


def _plasma_shell_proxy():
    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    return Gio.DBusProxy.new_sync(
        bus,
        Gio.DBusProxyFlags.NONE,
        None,
        "org.kde.plasmashell",
        "/PlasmaShell",
        "org.kde.PlasmaShell",
        None,
    )


def plasma_evaluate_script(script):
    """Evaluate JavaScript in Plasma's shell and return its printed output."""
    proxy = _plasma_shell_proxy()
    result = proxy.call_sync(
        "evaluateScript", GLib.Variant("(s)", (script,)), 0, -1, None
    )
    return result.unpack()[0]


def kde_screen_indexes():
    """Return the Plasma screen indexes that currently have a desktop."""
    try:
        raw = plasma_evaluate_script(
            "const ds=desktops();let s=[];"
            "for(let i=0;i<ds.length;i++){s.push(ds[i].screen);}"
            'print(s.join(","));'
        )
    except GLib.Error as e:
        logger.debug(f"[StaticWallpaper] kde_screen_indexes failed: {e}")
        return []
    indexes = []
    for part in str(raw).split(","):
        part = part.strip()
        if part.isdigit():
            indexes.append(int(part))
    return indexes


def kde_get_wallpapers():
    """Snapshot the current Plasma wallpaper for every screen.

    Returns ``{screen_index: {"Image": path, "FillMode": value}}``. Only the
    ``org.kde.image`` plugin is supported (the default for picture wallpapers).
    """
    originals = {}
    proxy = _plasma_shell_proxy()
    for index in kde_screen_indexes():
        try:
            result = proxy.call_sync(
                "wallpaper", GLib.Variant("(u)", (index,)), 0, -1, None
            )
            params = result.unpack()[0]
        except GLib.Error as e:
            logger.debug(f"[StaticWallpaper] couldn't read wallpaper {index}: {e}")
            continue
        originals[index] = {
            "Image": params.get("Image", ""),
            "FillMode": params.get("FillMode", 2),
            "wallpaperPlugin": params.get("wallpaperPlugin", "org.kde.image"),
        }
    return originals


def kde_set_wallpaper(image_path, screens=None):
    """Set the given image as the Plasma wallpaper on all (or selected) screens."""
    path = json.dumps(str(image_path))
    screens_js = json.dumps(list(screens)) if screens is not None else "null"
    plasma_evaluate_script(
        "const ds=desktops();"
        f"const screens={screens_js};"
        "for(let i=0;i<ds.length;i++){"
        "if(screens!==null && screens.indexOf(ds[i].screen)===-1) continue;"
        'ds[i].wallpaperPlugin="org.kde.image";'
        'ds[i].currentConfigGroup=["Wallpaper","org.kde.image","General"];'
        f"ds[i].writeConfig(\"Image\",{path});"
        "}"
    )


def _kde_wallpaper_is_generated(params):
    """True when the captured wallpaper is a frame this app generated."""
    image = str(params.get("Image") or "")
    if not image:
        return False
    return os.path.dirname(os.path.realpath(image)) == os.path.realpath(
        CONFIG_DIR
    ) and os.path.basename(image).startswith("static-")


def kde_capture_original_wallpapers():
    """Snapshot the user's Plasma wallpapers, surviving a previous crash.

    The first capture is saved to disk. If the app is restarted while one of
    its generated ``static-*.png`` frames is still the active wallpaper, the
    saved snapshot is reused instead of treating that frame as the original.
    """
    current = kde_get_wallpapers()
    if not current:
        return current
    if any(_kde_wallpaper_is_generated(p) for p in current.values()):
        try:
            with open(KDE_WALLPAPER_SNAPSHOT_PATH, encoding="utf-8") as f:
                saved = json.load(f)
            snapshot = {int(k): v for k, v in saved.items()}
            if snapshot:
                logger.info("[StaticWallpaper] reusing saved original wallpapers")
                return snapshot
        except (OSError, ValueError, TypeError) as e:
            logger.debug(f"[StaticWallpaper] no saved wallpaper snapshot: {e}")
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        with open(KDE_WALLPAPER_SNAPSHOT_PATH, "w", encoding="utf-8") as f:
            json.dump({str(k): v for k, v in current.items()}, f)
    except OSError as e:
        logger.debug(f"[StaticWallpaper] couldn't save wallpaper snapshot: {e}")
    return current


def kde_restore_wallpaper_snapshot():
    """Restore the saved Plasma wallpapers, if a static frame is still active.

    The server calls this while quitting: the player is terminated with
    SIGTERM (deliberately, see ``Hidamari_PrismServer.quit``), so its normal
    ``set_original_wallpaper`` shutdown path may never run. Returns True when a
    snapshot existed and was restored.
    """
    try:
        with open(KDE_WALLPAPER_SNAPSHOT_PATH, encoding="utf-8") as f:
            saved = json.load(f)
        snapshot = {int(k): v for k, v in saved.items()}
    except (OSError, ValueError, TypeError) as e:
        logger.debug(f"[StaticWallpaper] no wallpaper snapshot to restore: {e}")
        return False
    if not snapshot:
        return False
    logger.info("[StaticWallpaper] restoring original wallpapers on quit")
    kde_restore_wallpapers(snapshot)
    return True


def kde_restore_wallpapers(originals):
    """Restore wallpapers captured by :func:`kde_get_wallpapers`.

    Screens that used a different wallpaper plugin (e.g. slideshow) only get
    their plugin restored; their own configuration is left untouched.
    """
    for index, params in originals.items():
        image = json.dumps(str(params.get("Image", "")))
        plugin_name = params.get("wallpaperPlugin") or "org.kde.image"
        plugin = json.dumps(plugin_name)
        if plugin_name == "org.kde.image":
            body = (
                'ds[i].currentConfigGroup=["Wallpaper",plugin,"General"];'
                'ds[i].writeConfig("Image",image);'
            )
        else:
            body = ""
        plasma_evaluate_script(
            "const ds=desktops();"
            f"const screen={int(index)};"
            f"const plugin={plugin};"
            f"const image={image};"
            "for(let i=0;i<ds.length;i++){"
            "if(ds[i].screen!==screen) continue;"
            "ds[i].wallpaperPlugin=plugin;"
            f"{body}"
            "}"
        )
    try:
        os.remove(KDE_WALLPAPER_SNAPSHOT_PATH)
    except OSError:
        pass


class WaylandWindowHandler:
    """Window-state handler for GNOME Wayland.

    GNOME blocks every window-introspection D-Bus API available to (sandboxed)
    apps ("GetWindows is not allowed"), so Hidamari Prism ships a tiny GNOME
    Shell extension instead: it watches native window events and mirrors which
    monitor has a maximized/fullscreen window into a small
    file in the app's own data directory. This handler polls that file once
    per second -- a sub-millisecond stat/read -- which is far cheaper than the
    60fps of decode work it lets us avoid when the wallpaper is covered.
    """

    POLL_INTERVAL_SEC = 1

    def __init__(self, on_window_state_changed: callable, get_monitor_rects=None):
        self.on_window_state_changed = on_window_state_changed
        self._prev = None
        self._timer_id = GLib.timeout_add_seconds(self.POLL_INTERVAL_SEC, self._poll)
        self._poll()

    def _read(self):
        return wayland_window_state()

    def _poll(self):
        state = self._read()
        if state is None:
            # Extension gone (disabled/uninstalled): treat it as "nothing is
            # maximized" so the wallpaper always resumes cleanly.
            if self._prev is not None:
                self._prev = None
                self._emit({"busy_monitors": set()})
        elif state != self._prev:
            self._prev = state
            self._emit(state)
        return GLib.SOURCE_CONTINUE

    def _emit(self, state):
        try:
            self.on_window_state_changed(state)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[WaylandWindowHandler] {e}")

    def cleanup(self):
        if self._timer_id is not None:
            GLib.source_remove(self._timer_id)
            self._timer_id = None


class KWinWindowHandler:
    """Window-state handler for KDE Plasma Wayland.

    KWin's scripting API can inspect every window, so the bundled KWin script
    pushes each maximized/fullscreen window's output name and geometry to the
    player over D-Bus whenever the window layout changes. This handler
    installs/loads that script and translates the pushed entries into monitor
    models.
    """

    def __init__(self, on_window_state_changed: callable, get_monitor_rects=None):
        self.on_window_state_changed = on_window_state_changed
        self.get_monitor_rects = get_monitor_rects
        self._prev = None
        self._prev_payload = None
        main_path = _install_kwin_script()
        self._main_path = main_path
        _kwin_load_script(main_path)
        logger.info("[KWinWindowHandler] KWin window-state script loaded")

    def refresh(self):
        """Reload the script so it reports the current window state again.

        The handler is built before the player owns its D-Bus name, so the
        script's first report can race name acquisition and be lost. Reloading
        once after publishing replays whatever is already on screen (e.g. a
        maximized window restored at login).
        """
        try:
            _kwin_load_script(self._main_path)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[KWinWindowHandler] refresh failed: {e}")

    def needs_refresh(self):
        """True when the script has not delivered any state yet."""
        return self._prev_payload is None

    def handle_payload(self, payload: str):
        """Handle a ``report_window_state`` payload from the KWin script."""
        # The script already suppresses duplicates, but a player restart or a
        # script reload can replay the current state. Skip the monitor lookup
        # and the state comparison for an identical payload.
        if payload == self._prev_payload:
            return
        self._prev_payload = payload
        rects_ = self.get_monitor_rects() if self.get_monitor_rects else {}
        state = {"busy_monitors": busy_monitors_from_kwin(payload, rects_)}
        if state != self._prev:
            self._prev = state
            self._emit(state)

    def _emit(self, state):
        try:
            self.on_window_state_changed(state)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[KWinWindowHandler] {e}")

    def cleanup(self):
        _kwin_unload_script()
        self._prev = None
        self._prev_payload = None


class ConfigUtil:
    def generate_template(self):
        os.makedirs(CONFIG_DIR, exist_ok=True)
        self.save(CONFIG_TEMPLATE)

    @staticmethod
    def _check(config: dict):
        """Check if the config is valid"""
        is_all_keys_match = all(key in config for key in CONFIG_TEMPLATE)
        is_version_match = config.get("version") == CONFIG_VERSION
        return is_all_keys_match and is_version_match

    def _invalid(self):
        logger.debug("[Config] Invalid. A new config will be generated.")
        self.generate_template()
        return CONFIG_TEMPLATE

    def _migrateV3To4(self, config: dict):
        logger.debug("[Config] Migration from version 3 to 4.")
        curr_data_source = config["data_source"]
        config["data_source"] = CONFIG_TEMPLATE[CONFIG_KEY_DATA_SOURCE]
        config["data_source"]["Default"] = curr_data_source
        config["is_pause_when_maximized"] = config["is_detect_maximized"]
        del config["is_detect_maximized"]
        config["is_mute_when_maximized"] = CONFIG_TEMPLATE[CONFIG_KEY_MUTE_WHEN_MAXIMIZED]
        config["version"] = 4
        # save config file
        self.save(config)

    def _migrateV4To5(self, config: dict):
        logger.debug("[Config] Migration from version 4 to 5.")
        config[CONFIG_KEY_PLAYLISTS] = CONFIG_TEMPLATE[CONFIG_KEY_PLAYLISTS]
        config[CONFIG_KEY_SHUFFLE] = CONFIG_TEMPLATE[CONFIG_KEY_SHUFFLE]
        config["version"] = 5
        # save config file
        self.save(config)

    def _migrateV5To6(self, config: dict):
        logger.debug("[Config] Migration from version 5 to 6.")
        shuffle = config.get(CONFIG_KEY_SHUFFLE, {}) or {}
        shuffle.setdefault(CONFIG_KEY_SHUFFLE_INDEPENDENT, False)
        config[CONFIG_KEY_SHUFFLE] = shuffle
        config["version"] = 6
        # save config file
        self.save(config)

    def _migrateV6To7(self, config: dict):
        logger.debug("[Config] Migration from version 6 to 7.")
        config.setdefault(CONFIG_KEY_HARDWARE_ACCEL, True)
        config["version"] = 7
        # save config file
        self.save(config)

    def _migrateV7To8(self, config: dict):
        logger.debug("[Config] Migration from version 7 to 8.")
        # Hardware acceleration became a three-state preference (auto/on/off),
        # replacing the old boolean. A legacy bool maps to on/off; anything else
        # (or a fresh config) lands on "auto".
        prev = config.get(CONFIG_KEY_HARDWARE_ACCEL, HARDWARE_ACCEL_AUTO)
        if isinstance(prev, bool):
            # The old boolean "true" already meant "hardware decoding with the
            # auto-fallback watchdog", so it maps to the new "auto" (not "on").
            config[CONFIG_KEY_HARDWARE_ACCEL] = HARDWARE_ACCEL_AUTO if prev else HARDWARE_ACCEL_OFF
        elif prev not in (HARDWARE_ACCEL_AUTO, HARDWARE_ACCEL_ON, HARDWARE_ACCEL_OFF):
            config[CONFIG_KEY_HARDWARE_ACCEL] = HARDWARE_ACCEL_AUTO
        config.setdefault(CONFIG_KEY_HARDWARE_ACCEL_AUTOFALLBACK, False)
        config["version"] = 8
        # save config file
        self.save(config)

    def _migrateV8To9(self, config: dict):
        logger.debug("[Config] Migration from version 8 to 9.")
        config["version"] = 9
        # save config file
        self.save(config)

    def _checkMissingMonitors(self, old_config: dict, template: dict):
        # Extract the monitors from both configurations
        old_monitors = old_config.get("data_source", {}).keys()
        template_monitors = template.get("data_source", {}).keys()
        # Find monitors in the template that are not in the old configuration
        missing_monitors = set(template_monitors) - set(old_monitors)
        if len(missing_monitors) > 0:
            logger.warning(
                f"[Config] There are missing {len(missing_monitors)} monitors in config. Creating default one"
            )
            self._createMissingMonitors(missing_monitors, old_config)

    def _createMissingMonitors(self, keys: set, config: dict):
        # we will set to Default new monitor sources
        for key in keys:
            config["data_source"][key] = config["data_source"]["Default"]
        self.save(config)

    def _checkDefaultSource(self, config: dict):
        # Check if the 'Default' source is empty
        default_source = config["data_source"].get("Default", "")
        mode = config.get("mode")
        if mode == MODE_VIDEO and not os.path.isfile(default_source):
            logger.warning(
                "[Config] Default source is empty or not a valid file. Setting to the first on available."
            )

            # Get all values from the 'data_source' dictionary
            values = list(config["data_source"].values())
            # If there are no values in 'data_source', return early
            if not values:
                return

            # Set the 'Default' source to the first value available
            for value in values:
                if len(value) > 0 and os.path.isfile(value):
                    config["data_source"]["Default"] = value
                    self.save(config)
                    break

    def load(self):
        if os.path.isfile(CONFIG_PATH):
            with open(CONFIG_PATH) as f:
                json_str = f.read()
                try:
                    config = json.loads(json_str)
                    # migration to version 4 for data_source type change
                    if config.get("version") <= 3 and CONFIG_VERSION >= 4:
                        self._migrateV3To4(config)
                    # migration to version 5 for playlist & shuffle support
                    if config.get("version") <= 4 and CONFIG_VERSION >= 5:
                        self._migrateV4To5(config)
                    # migration to version 6 for independent-per-monitor shuffle
                    if config.get("version") <= 5 and CONFIG_VERSION >= 6:
                        self._migrateV5To6(config)
                    # migration to version 7 for hardware-acceleration preference
                    if config.get("version") <= 6 and CONFIG_VERSION >= 7:
                        self._migrateV6To7(config)
                    # migration to version 8 for hardware-accel auto/on/off modes
                    if config.get("version") <= 7 and CONFIG_VERSION >= 8:
                        self._migrateV7To8(config)
                    # migration to version 9
                    if config.get("version") <= 8 and CONFIG_VERSION >= 9:
                        self._migrateV8To9(config)
                    self._checkDefaultSource(config)
                    self._checkMissingMonitors(config, CONFIG_TEMPLATE)
                    if self._check(config):
                        logs = []
                        logs.append("--------- Config ---------")
                        logs.append(pformat(config, indent=3))
                        logs.append("--------------------------")
                        logs_str = "\n".join(logs)
                        logger.debug(f"[Config] Loaded {CONFIG_PATH}\n{logs_str}")
                        return config
                except json.decoder.JSONDecodeError:
                    logger.debug("[Config] JSONDecodeError")
        return self._invalid()

    def save(self, config):
        old_config = None
        if os.path.isfile(CONFIG_PATH):
            with open(CONFIG_PATH) as f:
                json_str = f.read()
                try:
                    old_config = json.loads(json_str)
                    if not self._check(old_config):
                        old_config = None
                except json.decoder.JSONDecodeError:
                    old_config = None
        # Skip if the config is identical
        if old_config == config:
            return
        with open(CONFIG_PATH, "w") as f:
            json_str = json.dumps(config, indent=3)
            print(json_str, file=f)
            logs = []
            logs.append("--------- Config ---------")
            logs.append(pformat(config, indent=3))
            logs.append("--------------------------")
            logs_str = "\n".join(logs)
            logger.debug(f"[Config] Saved {CONFIG_PATH}\n{logs_str}")
