import logging
import multiprocessing as mp
import subprocess
import sys
import os
import random
import signal
import time
from multiprocessing import Process

import setproctitle
from gi.repository import GLib
from pydbus import SessionBus

from hidamari_prism.commons import (
    CONFIG_KEY_BLUR_RADIUS,
    CONFIG_KEY_DATA_SOURCE,
    CONFIG_KEY_DONATE_ONCE,
    CONFIG_KEY_HARDWARE_ACCEL,
    CONFIG_KEY_HARDWARE_ACCEL_AUTOFALLBACK,
    CONFIG_KEY_LAUNCH_COUNT,
    CONFIG_KEY_MODE,
    CONFIG_KEY_MUTE,
    CONFIG_KEY_MUTE_WHEN_MAXIMIZED,
    CONFIG_KEY_PAUSE_WHEN_MAXIMIZED,
    CONFIG_KEY_PLAYLISTS,
    CONFIG_KEY_SHUFFLE,
    CONFIG_KEY_SHUFFLE_ACTIVE,
    CONFIG_KEY_SHUFFLE_ENABLED,
    CONFIG_KEY_SHUFFLE_INDEPENDENT,
    CONFIG_KEY_STATIC_WALLPAPER,
    CONFIG_KEY_SYSTRAY,
    CONFIG_KEY_VOLUME,
    DBUS_NAME_PLAYER,
    DBUS_NAME_SERVER,
    HARDWARE_ACCEL_AUTO,
    LOGGER_NAME,
    MODE_NULL,
    MODE_STREAM,
    MODE_VIDEO,
    MODE_WEBPAGE,
)
from hidamari_prism.menu import show_systray_icon


def _gui_process_main(version, pkgdatadir, localedir):
    """Launch GUI with a best-effort display environment.

    The server may run as a background/autostart process without Wayland/X11
    display variables in its environment; GTK then crashes during startup.
    This only fills missing variables and never overrides existing ones.
    """
    try:
        uid = os.getuid()
    except Exception:
        uid = None
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR") or (f"/run/user/{uid}" if uid is not None else None)
    if runtime_dir and not os.environ.get("XDG_RUNTIME_DIR"):
        os.environ["XDG_RUNTIME_DIR"] = runtime_dir
    if runtime_dir and os.path.isdir(runtime_dir):
        if not os.environ.get("WAYLAND_DISPLAY"):
            # Prefer the common Wayland socket names; pick the first existing one.
            for name in ("wayland-0", "wayland-1", "wayland-2"):
                if os.path.exists(os.path.join(runtime_dir, name)):
                    os.environ["WAYLAND_DISPLAY"] = name
                    break
            else:
                try:
                    for name in sorted(os.listdir(runtime_dir)):
                        if name.startswith("wayland-") and not name.endswith(".lock"):
                            os.environ["WAYLAND_DISPLAY"] = name
                            break
                except OSError:
                    pass
        if not os.environ.get("DISPLAY"):
            # X11 sessions may expose :0; don't guess beyond common default.
            if os.path.exists("/tmp/.X11-unix/X0") or os.path.exists(os.path.join(runtime_dir, "X0")):
                os.environ["DISPLAY"] = ":0"
    if not os.environ.get("XDG_SESSION_TYPE"):
        if os.environ.get("WAYLAND_DISPLAY"):
            os.environ["XDG_SESSION_TYPE"] = "wayland"
        elif os.environ.get("DISPLAY"):
            os.environ["XDG_SESSION_TYPE"] = "x11"
    # Import GTK/GUI lazily inside the child process. Importing it in the
    # server process (forkserver parent) can leave GTK/Gdk initialized in a
    # bad state for the spawned GUI child on Wayland.
    from hidamari_prism.gui.control import main as gui_main
    gui_main(version, pkgdatadir, localedir)


def _systray_process_main(mode, localedir):
    """Run tray in an isolated process (restored old menu/icon).

    On KDE Wayland, the GTK/AppIndicator tray can segfault on the native
    Wayland backend on some systems. Use XWayland for this tray process only
    when available. This does not affect GNOME/X11 and does not touch the
    wallpaper player process.
    """
    try:
        kde_wayland = os.environ.get("XDG_SESSION_TYPE") == "wayland" and ("KDE" in (os.environ.get("XDG_CURRENT_DESKTOP", "").upper()) or os.environ.get("KDE_FULL_SESSION"))
        if kde_wayland:
            if not os.environ.get("DISPLAY") and (os.path.exists("/tmp/.X11-unix/X0") or os.path.exists(f"/run/user/{os.getuid()}/X0")):
                os.environ["DISPLAY"] = ":0"
            # Prefer X11 backend for GTK tray on KDE Wayland to avoid native
            # Wayland segfaults seen on this system.
            if os.environ.get("DISPLAY"):
                os.environ.setdefault("GDK_BACKEND", "x11")
    except Exception:
        pass
    show_systray_icon(mode, localedir)
from hidamari_prism.monitor import Monitors
from hidamari_prism.player.video_player import main as video_player_main
from hidamari_prism.player.web_player import main as web_player_main
from hidamari_prism.utils import (
    ConfigUtil,
    EndSessionHandler,
    ensure_environment_profile,
    get_video_paths,
    is_kde,
    is_wayland,
    kde_restore_wallpaper_snapshot,
)

loop = GLib.MainLoop()
logger = logging.getLogger(LOGGER_NAME)


class Hidamari_PrismServer:
    """
    <node>
    <interface name='io.github.swordberry.hidamari_prism.server'>
        <method name='null'/>
        <method name='video'>
            <arg type='s' name='video_path' direction='in'/>
            <arg type='s' name='monitor' direction='in'/>
        </method>
        <method name='stream'>
            <arg type='s' name='stream_url' direction='in'/>
        </method>
        <method name='webpage'>
            <arg type='s' name='webpage_url' direction='in'/>
        </method>
        <method name='pause_playback'/>
        <method name='start_playback'/>
        <method name='apply_playlist_shuffle'/>
        <method name='play_playlist_video'>
            <arg type='s' name='video_path' direction='in'/>
        </method>
        <method name='reload_shuffle_settings'/>
        <method name="reload"/>
        <method name="feeling_lucky"/>
        <method name='apply_hardware_accel'/>
        <method name='stop_wallpaper'/>
        <method name='start_wallpaper'/>
        <method name='show_gui'/>
        <method name='quit'/>
        <property name="mode" type="s" access="read"/>
        <property name="volume" type="i" access="readwrite"/>
        <property name="blur_radius" type="i" access="readwrite"/>
        <property name="is_mute" type="b" access="readwrite"/>
        <property name="is_playing" type="b" access="read"/>
        <property name="is_paused_by_user" type="b" access="readwrite"/>
        <property name="is_static_wallpaper" type="b" access="readwrite"/>
        <property name="is_pause_when_maximized" type="b" access="readwrite"/>
        <property name="is_mute_when_maximized" type="b" access="readwrite"/>
        <property name="shuffle_independent" type="b" access="readwrite"/>
    </interface>
    </node>
    """

    def __init__(self, version, pkgdatadir, localedir, args):
        setproctitle.setproctitle("hidamari_prism-server")

        self.version = version
        self.pkgdatadir = pkgdatadir
        self.localedir = localedir
        self.args = args
        self._prev_mode = None
        self._player_count = 0

        # Processes
        # Switch to `forkserver` since v3.2 for performance. BTW `fork` didn't work (it crashes).
        # Ref: https://bnikolic.co.uk/blog/python/parallelism/2019/11/13/python-forkserver-preload.html
        mp.set_start_method("forkserver")
        self.gui_process = None
        self.sys_icon_process = None
        self.player_process = None

        signal.signal(signal.SIGINT, lambda *_: self.quit())
        signal.signal(signal.SIGTERM, lambda *_: self.quit())
        # SIGSEGV as a fail-safe
        signal.signal(signal.SIGSEGV, lambda *_: self.quit())
        # Monitoring EndSession (OS reboot, shutdown, etc.)
        EndSessionHandler(self.quit)

        # Configuration
        if args.reset:
            ConfigUtil().generate_template()
        self._load_config()

        # Detect/store the desktop environment on first launch so the app has a
        # stable profile to select the proper code paths for this system.
        ensure_environment_profile()

        # A fresh launch re-probes hardware decoding: clear the auto-fallback
        # flag so "auto" mode starts on hardware again this session (the
        # watchdog may set it later if this GPU's decoder misbehaves).
        if self.config.get(CONFIG_KEY_HARDWARE_ACCEL, HARDWARE_ACCEL_AUTO) == HARDWARE_ACCEL_AUTO:
            self.config[CONFIG_KEY_HARDWARE_ACCEL_AUTOFALLBACK] = False
            self._save_config()

        # Show the donation popup on the 1st launch of the program, once.
        launch_count = int(self.config.get(CONFIG_KEY_LAUNCH_COUNT, 0)) + 1
        self.config[CONFIG_KEY_LAUNCH_COUNT] = launch_count
        if launch_count == 1:
            self.config[CONFIG_KEY_DONATE_ONCE] = True
        self._save_config()

        # Player process
        self.reload()
        # Fallback: some startup paths (or a slow first setup) can miss showing
        # the wallpaper; ensure a live player exists when mode is video/stream.
        GLib.timeout_add_seconds(2, self._ensure_player_running)

        # Show main GUI
        if not args.background:
            self.show_gui()

        # KDE login: plasmashell may not be ready when the player maps its
        # desktop window. Re-present shortly after start so autostart shows
        # the live wallpaper without a manual Start.
        if is_kde() and getattr(args, "background", False):
            GLib.timeout_add_seconds(3, self._kde_autostart_present)
            GLib.timeout_add_seconds(8, self._kde_autostart_present)

        # Ensure tray stays available (e.g. after close/reopen/autostart races).
        GLib.timeout_add_seconds(5, self._periodic_systray_check)
        logger.info("[Server] Started")

    def _kde_autostart_present(self):
        try:
            player = get_instance(DBUS_NAME_PLAYER)
            if player:
                player.start_wallpaper()
                logger.info("[Server] KDE autostart presented live wallpaper")
        except Exception as e:
            logger.warning(f"[Server] KDE autostart present failed: {e}")
        return False

    def _load_config(self):
        self.config = ConfigUtil().load()

    def _save_config(self):
        # GUI owns playlists/shuffle; preserve disk values to avoid overwriting edits.
        try:
            latest = ConfigUtil().load()
            for key in (CONFIG_KEY_PLAYLISTS, CONFIG_KEY_SHUFFLE):
                if key in latest:
                    self.config[key] = latest[key]
        except Exception:
            pass
        ConfigUtil().save(self.config)

    def _setup_player(self, mode, data_source=None, monitor=None):
        """Setup and run player"""
        logger.info(f"[Mode] {mode}")
        self.config[CONFIG_KEY_MODE] = mode

        # Set data source if specified
        if data_source and monitor:
            self.config[CONFIG_KEY_DATA_SOURCE][monitor] = data_source
        if data_source is not None:
            self.config[CONFIG_KEY_DATA_SOURCE]["Default"] = data_source
        # Persist mode/data_source so restart/autostart resumes the last selection.
        self._save_config()

        # Tear down the old player by terminating/killing its process below.
        # We deliberately do NOT do a synchronous DBus ``quit_player()`` here:
        # that call only returns after the player's window.cleanup() finishes,
        # which can block forever on a wedged VLC decoder (e.g. a hardware
        # decode failure while "auto" mode falls back). The process signal
        # handling below terminates the same process regardless, so the
        # round-trip is redundant AND a deadlock vector.

        # Terminate old player process and wait for it to finish
        if self.player_process:
            self.player_process.terminate()
            self.player_process.join(timeout=5)  # Wait up to 5 seconds
            if self.player_process.is_alive():
                logger.warning("[Server] Player process didn't terminate, killing it")
                self.player_process.kill()
                self.player_process.join(timeout=2)
            self.player_process = None

        if mode in [MODE_VIDEO, MODE_STREAM]:
            self.player_process = Process(
                name=f"hidamari_prism-player-{self._player_count}", target=video_player_main
            )
        elif mode == MODE_WEBPAGE:
            self.player_process = Process(
                name=f"hidamari_prism-player-{self._player_count}", target=web_player_main
            )
        elif mode == MODE_NULL:
            pass
        else:
            raise ValueError("[Server] Unknown mode")
        if self.player_process is not None:
            # Never let a forced x11 backend leak into the player on KDE Wayland
            # when no X11 display exists; it prevents Gdk from initializing.
            env_backup = os.environ.get("GDK_BACKEND")
            if is_kde() and is_wayland() and not os.environ.get("DISPLAY") and os.environ.get("WAYLAND_DISPLAY"):
                os.environ["GDK_BACKEND"] = "wayland"
            try:
                self.player_process.start()
            finally:
                if env_backup is None:
                    os.environ.pop("GDK_BACKEND", None)
                else:
                    os.environ["GDK_BACKEND"] = env_backup
            self._player_count += 1

        # Refresh systray icon if the mode changed. A background launch (`-b`)
        # always gets a tray icon: it is the only way to reach the control
        # panel without putting a window in the taskbar.
        if self.config[CONFIG_KEY_SYSTRAY] or getattr(self.args, "background", False):
            if self._prev_mode != self.mode:
                if self.sys_icon_process:
                    self.sys_icon_process.terminate()
                self.sys_icon_process = Process(
                    name="hidamari_prism-systray",
                    target=_systray_process_main,
                    args=(mode, self.localedir),
                )
                self.sys_icon_process.start()
                self._prev_mode = self.mode
            else:
                # Also ensure tray exists (e.g. first start, or crashed).
                self._ensure_systray()

    def _ensure_systray(self):
        """Make sure the tray icon is running when it should be.

        The tray can die independently (e.g. closed/crashed). Reopen it so the
        control menu is always available after autostart or GUI reopen.
        """
        should_show = self.config.get(CONFIG_KEY_SYSTRAY) or getattr(self.args, "background", False)
        if not should_show:
            return
        proc = self.sys_icon_process
        if proc is not None:
            # Reap exited/zombie process so we can detect death and restart.
            if proc.exitcode is not None:
                try:
                    proc.join(timeout=0)
                except Exception:
                    pass
                self.sys_icon_process = None
            elif proc.is_alive():
                return
            else:
                try:
                    proc.join(timeout=0)
                except Exception:
                    pass
                self.sys_icon_process = None
        logger.info("[Server] (re)starting systray")
        self.sys_icon_process = Process(
            name="hidamari_prism-systray",
            target=_systray_process_main,
            args=(self.mode, self.localedir),
        )
        self.sys_icon_process.start()

    def _ensure_wallpaper_visible(self):
        player = get_instance(DBUS_NAME_PLAYER)
        if player:
            try:
                player.start_wallpaper()
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[Server] couldn't ensure wallpaper visible: {e}")

    def video(self, video_path=None, monitor=None):
        # Prefer swapping media in place on the already-running player process
        # rather than killing and re-spawning it. A fresh VLC instance initializes
        # its X/libva surface; if that lands while a monitor is being hot-unplugged,
        # the new decoder fights the compositor's teardown and can hard-freeze the
        # desktop (observed: get_buffer() failed / mmco thrash + GNOME wedge).
        # Reusing the live windows keeps the same VLC instances and X surfaces.
        if video_path and os.path.isfile(video_path):
            player = get_instance(DBUS_NAME_PLAYER)
            if player is not None and self.player_process and self.player_process.is_alive():
                try:
                    player.set_media_on_all(video_path)
                    self._ensure_wallpaper_visible()
                    return
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"[Server] in-place media swap failed, will respawn: {e}")
        self._setup_player(MODE_VIDEO, video_path, monitor)

    def stream(self, stream_url=None):
        self._setup_player(MODE_STREAM, stream_url)

    def webpage(self, webpage_url=None):
        self._setup_player(MODE_WEBPAGE, webpage_url)

    @staticmethod
    def pause_playback():
        player = get_instance(DBUS_NAME_PLAYER)
        if player:
            player.pause_playback()

    def start_playback(self):
        try:
            self._ensure_systray()
        except Exception:
            pass
        player = get_instance(DBUS_NAME_PLAYER)
        if player:
            player.start_playback()

    def apply_playlist_shuffle(self):
        """Apply the saved playlist/shuffle settings: if shuffle is enabled with
        a valid active playlist, start playing a video from that playlist (even
        if nothing is currently playing), then let the player shuffle through it."""
        logger.info("[Server] apply_playlist_shuffle called")
        self.config = ConfigUtil().load()
        if self.config[CONFIG_KEY_MODE] == MODE_NULL:
            # Nothing is playing: start a wallpaper from the active playlist
            # (random when shuffled, first-in-order otherwise).
            self._autostart_shuffle_video()
        # Apply playlist now: re-arm rotation and pick from the active playlist.
        player = get_instance(DBUS_NAME_PLAYER)
        if player:
            player.reload_shuffle()
        self._ensure_wallpaper_visible()

    def reload_shuffle_settings(self):
        """Tell the player to reload shuffle config and re-arm rotation.
        Does not force a new wallpaper selection."""
        player = get_instance(DBUS_NAME_PLAYER)
        if player:
            if hasattr(player, "arm_shuffle"):
                player.arm_shuffle()
            else:
                player.reload_shuffle()
        self._ensure_wallpaper_visible()

    def play_playlist_video(self, video_path=None):
        """Play a specific video wallpaper immediately on every display."""
        logger.info(f"[Server] play_playlist_video called with: {video_path}")
        self.config = ConfigUtil().load()
        if not video_path or not os.path.isfile(video_path):
            logger.warning(f"[Server] play_playlist_video: invalid path: {video_path}")
            return
        ds = self.config[CONFIG_KEY_DATA_SOURCE]
        if isinstance(ds, dict) and ds:
            for key in list(ds.keys()):
                ds[key] = video_path
        else:
            self.config[CONFIG_KEY_DATA_SOURCE] = video_path
        self.config[CONFIG_KEY_MODE] = MODE_VIDEO
        self._save_config()
        logger.info(f"[Server] Starting playlist video: {video_path}")
        self.video(video_path)

    def reload(self):
        if self.config[CONFIG_KEY_MODE] == MODE_VIDEO:
            self.video()
        elif self.config[CONFIG_KEY_MODE] == MODE_STREAM:
            self.stream()
        elif self.config[CONFIG_KEY_MODE] == MODE_WEBPAGE:
            self.webpage()
        elif self.config[CONFIG_KEY_MODE] == MODE_NULL:
            if not self._autostart_shuffle_video():
                pass
        else:
            raise ValueError("[Server] Unknown mode")
        self._ensure_wallpaper_visible()

    def apply_hardware_accel(self):
        """Re-create the player so the hardware-acceleration preference takes
        effect. VLC instance options (--avcodec-hw) are fixed when the player
        process starts, so toggling it needs a fresh player -- same mode and
        source, new decoder stack. Web mode is untouched (it doesn't decode
        video with VLC)."""
        logger.info("[Server] apply_hardware_accel called")
        self.config = ConfigUtil().load()
        mode = self.config.get(CONFIG_KEY_MODE)
        if mode not in (MODE_VIDEO, MODE_STREAM):
            logger.info("[Server] apply_hardware_accel: no video player to recreate")
            return
        self._setup_player(mode)

    def _ensure_player_running(self):
        try:
            mode = self.config.get(CONFIG_KEY_MODE)
            if mode not in (MODE_VIDEO, MODE_STREAM):
                return False
            if self.player_process and self.player_process.is_alive():
                # Also ensure wallpaper is visible (KDE autostart timing).
                self._ensure_wallpaper_visible()
                return False
            logger.warning("[Server] player missing at startup; reloading")
            self.reload()
        except Exception as e:
            logger.warning(f"[Server] ensure player running failed: {e}")
        return False

    def _periodic_systray_check(self):
        try:
            should_show = self.config.get(CONFIG_KEY_SYSTRAY) or getattr(self.args, "background", False)
            if should_show:
                self._ensure_systray()
        except Exception:
            pass
        return True

    def _autostart_shuffle_video(self):
        """If an active playlist is armed with valid files and nothing is
        currently playing, start a wallpaper from that playlist (random if
        shuffle is on, otherwise the first entry in order). Returns True if a
        wallpaper was started."""
        shutdown_config = self.config.get(CONFIG_KEY_SHUFFLE, {}) or {}
        active = shutdown_config.get(CONFIG_KEY_SHUFFLE_ACTIVE, "")
        playlists = self.config.get(CONFIG_KEY_PLAYLISTS, {}) or {}
        videos = [v for v in playlists.get(active, []) if os.path.isfile(v)]
        if not videos:
            return False
        shuffle_enabled = bool(shutdown_config.get(CONFIG_KEY_SHUFFLE_ENABLED, False))

        self.config[CONFIG_KEY_MODE] = MODE_VIDEO
        ds = self.config[CONFIG_KEY_DATA_SOURCE]

        if (shuffle_enabled
                and shutdown_config.get(CONFIG_KEY_SHUFFLE_INDEPENDENT, False)
                and isinstance(ds, dict) and ds):
            # Independent mode on autostart: keep the selected wallpaper on
            # "Default" (the primary/main monitor) and give every other monitor
            # a random one. The player re-balances this per real monitors.
            primary_wallpaper = ds.get("Default") or videos[0]
            if not os.path.isfile(primary_wallpaper):
                primary_wallpaper = videos[0]
            ds["Default"] = primary_wallpaper
            random.shuffle(videos)
            others = [k for k in ds.keys() if k != "Default"]
            for i, key in enumerate(others):
                ds[key] = videos[i % len(videos)]
        else:
            # Shuffle off: start the ordered rotation from the first entry.
            video_path = random.choice(videos) if shuffle_enabled else videos[0]
            if isinstance(ds, dict):
                for key in list(ds.keys()):
                    ds[key] = video_path
            else:
                self.config[CONFIG_KEY_DATA_SOURCE] = video_path

        self._save_config()
        self.video()
        return True

    def feeling_lucky(self):
        """Random play a video from the directory"""
        monitors = Monitors().get_monitors()
        for monitor in monitors:
            file_list = get_video_paths()
            # Remove current data source from the random selection
            if self.config[CONFIG_KEY_DATA_SOURCE][monitor] in file_list:
                file_list.remove(self.config[CONFIG_KEY_DATA_SOURCE][monitor])
            if file_list:
                video_path = random.choice(file_list)
                self.config[CONFIG_KEY_MODE] = MODE_VIDEO
                self.config[CONFIG_KEY_DATA_SOURCE][monitor] = video_path
                self._save_config()
            self.video(video_path)

    @staticmethod
    def stop_wallpaper():
        """Turn the animated wallpaper off on every monitor.

        The player windows are hidden (unmapped) so the underlying OS wallpaper
        shows through again, but the player process keeps running so the
        wallpaper can be brought back instantly with ``start_wallpaper``.
        """
        player = get_instance(DBUS_NAME_PLAYER)
        if player:
            player.stop_wallpaper()

    def start_wallpaper(self):
        self._ensure_systray()
        player = get_instance(DBUS_NAME_PLAYER)
        if player:
            player.start_wallpaper()

    def show_gui(self):
        """Show main GUI"""
        self._ensure_systray()
        # Launch GUI as a separate process. Using multiprocessing fork/forkserver
        # can inherit GTK state and crash on Wayland; a plain subprocess starts
        # cleanly.
        env = os.environ.copy()
        try:
            uid = os.getuid()
        except Exception:
            uid = None
        runtime_dir = env.get("XDG_RUNTIME_DIR") or (f"/run/user/{uid}" if uid is not None else None)
        if runtime_dir:
            env.setdefault("XDG_RUNTIME_DIR", runtime_dir)
            if not env.get("WAYLAND_DISPLAY") and os.path.isdir(runtime_dir):
                for name in ("wayland-0", "wayland-1", "wayland-2"):
                    if os.path.exists(os.path.join(runtime_dir, name)):
                        env["WAYLAND_DISPLAY"] = name
                        break
            if not env.get("DISPLAY") and (os.path.exists("/tmp/.X11-unix/X0") or (runtime_dir and os.path.exists(os.path.join(runtime_dir, "X0")))):
                env["DISPLAY"] = ":0"
        if not env.get("XDG_SESSION_TYPE"):
            if env.get("WAYLAND_DISPLAY"):
                env["XDG_SESSION_TYPE"] = "wayland"
            elif env.get("DISPLAY"):
                env["XDG_SESSION_TYPE"] = "x11"
        # The server process forces GDK_BACKEND=x11 for legacy GNOME/X11 behavior.
        # On KDE Wayland that prevents the control window from appearing; prefer
        # the native Wayland backend when a Wayland display is available.
        if is_kde() and env.get("WAYLAND_DISPLAY"):
            env["GDK_BACKEND"] = "wayland"
        elif env.get("WAYLAND_DISPLAY") and not env.get("DISPLAY"):
            # No X11 display available; don't force x11.
            env.pop("GDK_BACKEND", None)
        # Run GUI in a clean process. The in-process multiprocessing GUI path can
        # crash on KDE Wayland due to inherited GTK state in the server.
        if os.path.exists("/app/share/hidamari_prism/hidamari_prism"):
            py_path = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = "/app/share/hidamari_prism" + ((":" + py_path) if py_path else "")
        env["HIDAMARI_GUI_VERSION"] = str(self.version)
        env["HIDAMARI_GUI_PKGDATADIR"] = str(self.pkgdatadir)
        env["HIDAMARI_GUI_LOCALEDIR"] = str(self.localedir)
        gui_cmd = [
            sys.executable,
            "-c",
            (
                "import os,sys; sys.argv=['hidamari_prism-gui']; "
                "from hidamari_prism.gui.control import main; "
                "main(os.environ.get('HIDAMARI_GUI_VERSION','devel'),"
                "os.environ.get('HIDAMARI_GUI_PKGDATADIR','/usr/share/hidamari_prism'),"
                "os.environ.get('HIDAMARI_GUI_LOCALEDIR','/usr/share/locale'))"
            ),
        ]
        try:
            # Reap previous GUI process handle if it already exited.
            old = getattr(self, "gui_process", None)
            if isinstance(old, subprocess.Popen) and old.poll() is None:
                # A GUI is already running; ask it to present via D-Bus activation.
                try:
                    bus = SessionBus()
                    app = bus.get("io.github.swordberry.Hidamari_Prism.gui")
                    app.Activate({})
                    return
                except Exception:
                    pass
            self.gui_process = subprocess.Popen(gui_cmd, env=env, start_new_session=True)
        except Exception as e:
            logger.error(f"[Server] Failed to launch GUI: {e}")

    def quit(self):
        # Restore the user's Plasma wallpaper before the player is terminated.
        # The player is stopped with SIGTERM (see below), so its own
        # ``set_original_wallpaper`` shutdown path would not run and the
        # generated static frame would otherwise stay as the desktop
        # background after quitting.
        if is_kde():
            try:
                kde_restore_wallpaper_snapshot()
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[Server] couldn't restore KDE wallpaper: {e}")
        # Do NOT do a synchronous DBus ``quit_player()`` here (see the note in
        # ``_setup_player``): that call only returns after the player's
        # window.cleanup() finishes, which can block forever on a wedged VLC
        # decoder. If this method stalls, the GUI blocked waiting for its reply
        # never closes and the whole app hangs. Terminating the process signal
        # stops its video just as well and always returns.
        for process in [self.player_process, self.gui_process, self.sys_icon_process]:
            if not process:
                continue
            is_running = process.poll() is None if isinstance(process, subprocess.Popen) else process.is_alive()
            if is_running:
                process.terminate()
                try:
                    if isinstance(process, subprocess.Popen):
                        process.wait(timeout=3)
                    else:
                        process.join(timeout=3)
                except Exception:
                    pass
                is_running = process.poll() is None if isinstance(process, subprocess.Popen) else process.is_alive()
                if is_running:
                    name = getattr(process, "name", "gui")
                    logger.warning(f"[Server] Process {name} didn't terminate, killing it")
                    process.kill()
                    if isinstance(process, subprocess.Popen):
                        try:
                            process.wait(timeout=1)
                        except Exception:
                            pass
                    else:
                        process.join(timeout=1)

        loop.quit()
        logger.info("[Server] Stopped")

    @property
    def mode(self):
        return self.config[CONFIG_KEY_MODE]

    @property
    def volume(self):
        return self.config[CONFIG_KEY_VOLUME]

    @volume.setter
    def volume(self, volume):
        self.config[CONFIG_KEY_VOLUME] = volume
        player = get_instance(DBUS_NAME_PLAYER)
        if player is not None:
            player.volume = volume

    @property
    def blur_radius(self):
        return self.config[CONFIG_KEY_BLUR_RADIUS]

    @blur_radius.setter
    def blur_radius(self, blur_radius):
        self.config[CONFIG_KEY_BLUR_RADIUS] = blur_radius
        player = get_instance(DBUS_NAME_PLAYER)
        if player is not None:
            player.reload_config()

    @property
    def is_mute(self):
        return self.config[CONFIG_KEY_MUTE]

    @is_mute.setter
    def is_mute(self, is_mute):
        self.config[CONFIG_KEY_MUTE] = is_mute
        player = get_instance(DBUS_NAME_PLAYER)
        if player is not None:
            player.is_mute = is_mute

    @property
    def is_playing(self):
        player = get_instance(DBUS_NAME_PLAYER)
        if player is not None:
            return player.is_playing
        return False

    @property
    def is_paused_by_user(self):
        player = get_instance(DBUS_NAME_PLAYER)
        if player is not None and player.mode in [MODE_VIDEO, MODE_STREAM]:
            return player.is_paused_by_user
        return None

    @is_paused_by_user.setter
    def is_paused_by_user(self, is_paused_by_user):
        player = get_instance(DBUS_NAME_PLAYER)
        if player is not None and player.mode in [MODE_VIDEO, MODE_STREAM]:
            player.is_paused_by_user = is_paused_by_user

    @property
    def is_static_wallpaper(self):
        return self.config[CONFIG_KEY_STATIC_WALLPAPER]

    @is_static_wallpaper.setter
    def is_static_wallpaper(self, is_static_wallpaper):
        self.config[CONFIG_KEY_STATIC_WALLPAPER] = is_static_wallpaper
        player = get_instance(DBUS_NAME_PLAYER)
        if player is not None:
            player.reload_config()

    @property
    def is_pause_when_maximized(self):
        return self.config[CONFIG_KEY_PAUSE_WHEN_MAXIMIZED]

    @is_pause_when_maximized.setter
    def is_pause_when_maximized(self, is_pause_when_maximized):
        self.config[CONFIG_KEY_PAUSE_WHEN_MAXIMIZED] = is_pause_when_maximized
        player = get_instance(DBUS_NAME_PLAYER)
        if player is not None:
            player.reload_config()

    @property
    def is_mute_when_maximized(self):
        return self.config[CONFIG_KEY_MUTE_WHEN_MAXIMIZED]

    @is_mute_when_maximized.setter
    def is_mute_when_maximized(self, is_mute_when_maximized):
        self.config[CONFIG_KEY_MUTE_WHEN_MAXIMIZED] = is_mute_when_maximized
        player = get_instance(DBUS_NAME_PLAYER)
        if player is not None:
            player.reload_config()

    @property
    def shuffle_independent(self):
        """Read the per-monitor independent-shuffle toggle from the config."""
        shuffle_config = self.config.get(CONFIG_KEY_SHUFFLE, {}) or {}
        return bool(shuffle_config.get(CONFIG_KEY_SHUFFLE_INDEPENDENT, False))

    @shuffle_independent.setter
    def shuffle_independent(self, enabled):
        logger.info(f"[Server] shuffle_independent -> {bool(enabled)}")
        self.config[CONFIG_KEY_SHUFFLE][CONFIG_KEY_SHUFFLE_INDEPENDENT] = bool(enabled)
        self._save_config()
        player = get_instance(DBUS_NAME_PLAYER)
        if player is not None:
            player.reload_shuffle()


def get_instance(dbus_name):
    bus = SessionBus()
    try:
        instance = bus.get(dbus_name)
    except GLib.Error:
        return None
    return instance


def main(version, pkgdatadir, localedir, args):
    server = get_instance(DBUS_NAME_SERVER)
    if server is not None:
        # A second launch only raises the control panel when it was asked for
        # explicitly. Background launches (`-b`, e.g. autostart/session restore)
        # must stay silent instead of popping a window into the taskbar.
        if not args.background:
            server.show_gui()
    else:
        # Pause before launching
        time.sleep(args.p)
        bus = SessionBus()
        server = Hidamari_PrismServer(version, pkgdatadir, localedir, args)
        try:
            bus.publish(DBUS_NAME_SERVER, server)
            loop.run()
        except RuntimeError as e:
            raise Exception("Failed to create server") from e
