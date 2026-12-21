import logging
import multiprocessing as mp
import os
import threading
from gettext import gettext as _

import gi
import setproctitle

gi.require_version("Gtk", "3.0")
gi.require_version("AppIndicator3", "0.1")
from gi.repository import AppIndicator3 as AppIndicator
from gi.repository import GLib, Gtk
from pydbus import SessionBus

from hidamari_prism.commons import DBUS_NAME_SERVER, LOGGER_NAME, MODE_VIDEO, MODE_WEBPAGE, PROJECT
from hidamari_prism.utils import init_translations

logger = logging.getLogger(LOGGER_NAME)

APP_INDICATOR_ID = PROJECT
APP_INDICATOR_ICON = "io.github.swordberry.Hidamari_Prism"

# Reuse SessionBus instance to avoid creating multiple connections
_session_bus = None


def get_session_bus():
    """Get or create a singleton SessionBus instance"""
    global _session_bus
    if _session_bus is None:
        _session_bus = SessionBus()
    return _session_bus


def connect():
    # Connect to server using singleton SessionBus
    bus = get_session_bus()
    try:
        server = bus.get(DBUS_NAME_SERVER)
        return server
    except GLib.Error:
        logger.error("[Menu] Couldn't connect to server")
    return


def on_item_show():
    server = connect()
    if server:
        server.show_gui()


def on_item_mute():
    server = connect()
    if server:
        prev_state = server.is_mute
        server.is_mute = not prev_state


def on_item_pause():
    server = connect()
    if server:
        prev_state = server.is_paused_by_user
        server.is_paused_by_user = not prev_state
        if not prev_state:
            server.pause_playback()
        else:
            server.start_playback()


def on_item_shuffle_independent(item):
    server = connect()
    if server:
        enabled = bool(item.get_active())
        server.shuffle_independent = enabled
        logger.info(f"[Menu] shuffle_independent -> {enabled}")


def on_item_reload():
    server = connect()
    if server:
        server.reload()


def on_item_stop_wallpaper():
    server = connect()
    if server:
        server.stop_wallpaper()


def on_item_start_wallpaper():
    server = connect()
    if server:
        server.start_wallpaper()


def on_item_lucky():
    server = connect()
    if server:
        server.feeling_lucky()


def on_item_quit():
    server = connect()
    if server:
        server.quit()


def start_action(f: callable):
    """Use this function to execute callback (for not blocking the UI)"""
    t = threading.Thread(target=f)
    t.start()


def build_menu(mode):
    menu = Gtk.Menu()
    #
    item_show = Gtk.MenuItem(label=_("Show Hidamari Prism"))
    item_show.connect("activate", lambda *_: start_action(on_item_show))
    #
    item_mute = Gtk.MenuItem(label=_("Toggle Mute Audio"))
    item_mute.connect("activate", lambda *_: start_action(on_item_mute))
    #
    item_pause = Gtk.MenuItem(label=_("Toggle Play/Pause"))
    item_pause.connect("activate", lambda *_: start_action(on_item_pause))
    #
    item_reload = Gtk.MenuItem(label=_("Reload"))
    item_reload.connect("activate", lambda *_: start_action(on_item_reload))
    #
    item_stop = Gtk.MenuItem(label=_("Stop Wallpaper"))
    item_stop.connect("activate", lambda *_: start_action(on_item_stop_wallpaper))
    #
    item_start = Gtk.MenuItem(label=_("Start Wallpaper"))
    item_start.connect("activate", lambda *_: start_action(on_item_start_wallpaper))
    #
    item_lucky = Gtk.MenuItem(label=_("I'm Feeling Lucky"))
    item_lucky.connect("activate", lambda *_: start_action(on_item_lucky))
    #
    item_independent = Gtk.CheckMenuItem(
        label=_("Shuffle Monitors Independently")
    )
    server = connect()
    if server is not None:
        try:
            item_independent.set_active(bool(server.shuffle_independent))
        except GLib.Error:
            pass
    item_independent.connect(
        "activate",
        lambda item, *_: start_action(lambda: on_item_shuffle_independent(item)),
    )
    #
    item_quit = Gtk.MenuItem(label=_("Quit Hidamari Prism"))
    item_quit.connect("activate", lambda *_: start_action(on_item_quit))
    #
    # Filter out unsupported action in current mode
    if mode == MODE_WEBPAGE:
        item_list = [item_show, item_mute, item_stop, item_start, item_reload, item_lucky, item_independent, item_quit]
    else:
        item_list = [
            item_show,
            item_mute,
            item_pause,
            item_stop,
            item_start,
            item_reload,
            item_lucky,
            item_independent,
            item_quit,
        ]
    for item in item_list:
        menu.append(item)
    menu.show_all()
    return menu


def _show_systray_icon_kde_dbus(mode, localedir="/usr/share/locale"):
    """KDE Wayland fallback: pure StatusNotifierItem+DBusMenu over Gio D-Bus.
    Avoids GTK/AppIndicator native-Wayland segfaults and missing X11 in Flatpak.
    Menu/items match the old GTK tray menu.
    """
    init_translations(localedir)
    from gi.repository import Gio as _Gio, GLib as _GLib

    bus = _Gio.bus_get_sync(_Gio.BusType.SESSION, None)
    items = [
        (1, _("Show Hidamari Prism"), on_item_show),
        (2, _("Toggle Mute Audio"), on_item_mute),
        (3, _("Toggle Play/Pause"), on_item_pause),
        (4, _("Stop Wallpaper"), on_item_stop_wallpaper),
        (5, _("Start Wallpaper"), on_item_start_wallpaper),
        (6, _("Reload"), on_item_reload),
        (7, _("I'm Feeling Lucky"), on_item_lucky),
        (8, _("Shuffle Monitors Independently"), None),  # toggle
        (9, _("Quit Hidamari Prism"), on_item_quit),
    ]
    if mode == MODE_WEBPAGE:
        items = [it for it in items if it[0] != 3]
    item_map = {i:(label,cb) for i,label,cb in items}
    root_children = [i for i,_,_ in items]
    revision = 1

    def _props(iid):
        if iid == 0:
            return {'children-display': _GLib.Variant('s','submenu')}
        label,_ = item_map[iid]
        d = {'label': _GLib.Variant('s', label), 'enabled': _GLib.Variant('b', True), 'visible': _GLib.Variant('b', True)}
        if iid == 8:
            checked = False
            try:
                s = connect()
                if s:
                    checked = bool(s.shuffle_independent)
            except Exception:
                pass
            d['toggle-type'] = _GLib.Variant('s','checkmark')
            d['toggle-state'] = _GLib.Variant('i', 1 if checked else 0)
        return d

    def _layout(iid, depth):
        props = _props(iid)
        children = []
        if iid == 0 and depth != 0:
            nd = depth-1 if depth>0 else -1
            for cid in root_children:
                children.append(_GLib.Variant('(ia{sv}av)', _layout(cid, nd)))
        return (iid, props, children)

    MENU_XML = """
    <node>
      <interface name='com.canonical.dbusmenu'>
        <method name='GetLayout'>
          <arg type='i' name='parentId' direction='in'/>
          <arg type='i' name='recursionDepth' direction='in'/>
          <arg type='as' name='propertyNames' direction='in'/>
          <arg type='u' name='revision' direction='out'/>
          <arg type='(ia{sv}av)' name='layout' direction='out'/>
        </method>
        <method name='GetGroupProperties'>
          <arg type='ai' name='ids' direction='in'/>
          <arg type='as' name='propertyNames' direction='in'/>
          <arg type='a(ia{sv})' name='properties' direction='out'/>
        </method>
        <method name='Event'>
          <arg type='i' name='id' direction='in'/>
          <arg type='s' name='eventId' direction='in'/>
          <arg type='v' name='data' direction='in'/>
          <arg type='u' name='timestamp' direction='in'/>
        </method>
        <method name='AboutToShow'>
          <arg type='i' name='id' direction='in'/>
          <arg type='b' name='needUpdate' direction='out'/>
        </method>
        <property name='Version' type='u' access='read'/>
        <property name='TextDirection' type='s' access='read'/>
        <property name='Status' type='s' access='read'/>
        <property name='IconThemePath' type='as' access='read'/>
      </interface>
    </node>"""
    SNI_XML = """
    <node>
      <interface name='org.kde.StatusNotifierItem'>
        <method name='Activate'><arg type='i' name='x' direction='in'/><arg type='i' name='y' direction='in'/></method>
        <method name='SecondaryActivate'><arg type='i' name='x' direction='in'/><arg type='i' name='y' direction='in'/></method>
        <method name='ContextMenu'><arg type='i' name='x' direction='in'/><arg type='i' name='y' direction='in'/></method>
        <method name='Scroll'><arg type='i' name='delta' direction='in'/><arg type='s' name='orientation' direction='in'/></method>
        <property name='Category' type='s' access='read'/>
        <property name='Id' type='s' access='read'/>
        <property name='Title' type='s' access='read'/>
        <property name='Status' type='s' access='read'/>
        <property name='WindowId' type='i' access='read'/>
        <property name='IconName' type='s' access='read'/>
        <property name='IconThemePath' type='s' access='read'/>
        <property name='Menu' type='o' access='read'/>
        <property name='ItemIsMenu' type='b' access='read'/>
        <property name='ToolTip' type='(sa(iiay)ss)' access='read'/>
      </interface>
    </node>"""

    def menu_method_call(conn, sender, object_path, interface_name, method_name, parameters, invocation):
        try:
            if method_name == 'GetLayout':
                parentId, recDepth, propNames = parameters.unpack()
                if parentId != 0 and parentId not in item_map:
                    parentId = 0
                layout = _layout(parentId, recDepth)
                invocation.return_value(_GLib.Variant('(u(ia{sv}av))', (revision, layout)))
            elif method_name == 'GetGroupProperties':
                ids, propNames = parameters.unpack()
                out = []
                for iid in ids:
                    if iid == 0 or iid in item_map:
                        out.append((iid, _props(iid)))
                invocation.return_value(_GLib.Variant('(a(ia{sv}))', (out,)))
            elif method_name == 'Event':
                iid, eventId, data, ts = parameters.unpack()
                if eventId == 'clicked' and iid in item_map:
                    if iid == 8:
                        # toggle independent
                        def _toggle():
                            server = connect()
                            if server:
                                try:
                                    cur = bool(server.shuffle_independent)
                                    server.shuffle_independent = (not cur)
                                except Exception:
                                    pass
                        threading.Thread(target=_toggle, daemon=True).start()
                    else:
                        _, cb = item_map[iid]
                        if cb:
                            threading.Thread(target=cb, daemon=True).start()
                invocation.return_value(None)
            elif method_name == 'AboutToShow':
                invocation.return_value(_GLib.Variant('(b)', (False,)))
            else:
                invocation.return_value(None)
        except Exception as e:
            logger.error(f"[Systray] menu method {method_name} failed: {e}")
            try:
                invocation.return_error_literal(_Gio.dbus_error_quark(), _Gio.DBusError.FAILED, str(e))
            except Exception:
                pass

    def menu_get_prop(conn, sender, object_path, interface_name, property_name):
        if property_name == 'Version':
            return _GLib.Variant('u', 3)
        if property_name == 'TextDirection':
            return _GLib.Variant('s', 'ltr')
        if property_name == 'Status':
            return _GLib.Variant('s', 'normal')
        if property_name == 'IconThemePath':
            return _GLib.Variant('as', [])
        return None

    def sni_method_call(conn, sender, object_path, interface_name, method_name, parameters, invocation):
        # No-op; menu is primary interaction. Activate shows GUI for convenience.
        if method_name == 'Activate':
            try:
                threading.Thread(target=on_item_show, daemon=True).start()
            except Exception:
                pass
        invocation.return_value(None)

    def sni_get_prop(conn, sender, object_path, interface_name, property_name):
        icon_name = APP_INDICATOR_ICON or 'preferences-desktop-wallpaper-symbolic'
        vals = {
            'Category': _GLib.Variant('s', 'ApplicationStatus'),
            'Id': _GLib.Variant('s', APP_INDICATOR_ID),
            'Title': _GLib.Variant('s', 'Hidamari Prism'),
            'Status': _GLib.Variant('s', 'Active'),
            'WindowId': _GLib.Variant('i', 0),
            'IconName': _GLib.Variant('s', icon_name),
            'IconPixmap': _GLib.Variant('a(iiay)', []),
            'OverlayIconName': _GLib.Variant('s', ''),
            'OverlayIconPixmap': _GLib.Variant('a(iiay)', []),
            'AttentionIconName': _GLib.Variant('s', ''),
            'AttentionIconPixmap': _GLib.Variant('a(iiay)', []),
            'AttentionMovieName': _GLib.Variant('s', ''),
            'IconThemePath': _GLib.Variant('s', ''),
            'Menu': _GLib.Variant('o', '/StatusNotifierMenu'),
            'ItemIsMenu': _GLib.Variant('b', True),
            'ToolTip': _GLib.Variant('(sa(iiay)ss)', (icon_name, [], 'Hidamari Prism', '')),
        }
        return vals.get(property_name)

    menu_node = _Gio.DBusNodeInfo.new_for_xml(MENU_XML)
    sni_node = _Gio.DBusNodeInfo.new_for_xml(SNI_XML)
    bus.register_object('/StatusNotifierMenu', menu_node.interfaces[0], menu_method_call, menu_get_prop, None)
    bus.register_object('/StatusNotifierItem', sni_node.interfaces[0], sni_method_call, sni_get_prop, None)

    bus_name = f'org.kde.StatusNotifierItem.hidamari_prism_{os.getpid()}_1'
    try:
        _Gio.bus_own_name_on_connection(bus, bus_name, _Gio.BusNameOwnerFlags.NONE, None, None, None)
    except TypeError:
        _Gio.bus_own_name_on_connection(bus, bus_name, _Gio.BusNameOwnerFlags.NONE, None, None)

    def register():
        # Try both forms: bus name and object path. KDE watcher accepts either.
        for arg in (bus_name, '/StatusNotifierItem'):
            try:
                bus.call_sync('org.kde.StatusNotifierWatcher', '/StatusNotifierWatcher',
                              'org.kde.StatusNotifierWatcher', 'RegisterStatusNotifierItem',
                              _GLib.Variant('(s)', (arg,)), None,
                              _Gio.DBusCallFlags.NONE, -1, None)
                logger.info(f"[Systray] Registered KDE StatusNotifierItem: {arg}")
            except Exception as e:
                logger.warning(f"[Systray] watcher register retry ({arg}): {e}")
        return True

    register()
    _GLib.timeout_add_seconds(10, register)
    logger.info("[Systray] Ready (KDE DBus menu)")
    _GLib.MainLoop().run()


def show_systray_icon(mode, localedir="/usr/share/locale"):
    setproctitle.setproctitle(mp.current_process().name)
    # KDE Wayland: GTK/AppIndicator can segfault natively and X11 may be absent
    # in Flatpak. Use DBus SNI menu (same items) for KDE Wayland only.
    if os.environ.get("XDG_SESSION_TYPE") == "wayland" and ("KDE" in (os.environ.get("XDG_CURRENT_DESKTOP", "").upper()) or os.environ.get("KDE_FULL_SESSION")):
        _show_systray_icon_kde_dbus(mode, localedir)
        return

    init_translations(localedir)

    menu = build_menu(mode)
    indicator = AppIndicator.Indicator.new(
        id=APP_INDICATOR_ID,
        icon_name=APP_INDICATOR_ICON,
        category=AppIndicator.IndicatorCategory.SYSTEM_SERVICES,
    )
    indicator.set_status(AppIndicator.IndicatorStatus.ACTIVE)
    indicator.set_menu(menu)
    logger.info("[Systray] Ready")
    Gtk.main()


if __name__ == "__main__":
    show_systray_icon(MODE_VIDEO)
