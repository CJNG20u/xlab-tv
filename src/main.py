"""Entry point: ``python3 -m src.main [--windowed] [--no-cec] [--db PATH] [-v]``."""

from __future__ import annotations

import argparse
import logging
import os
import sys

# The video is a Gtk.GLArea fed by libmpv. GTK's Vulkan renderer (the default on
# Wayland since GTK 4.16) can composite that area as black; the GL renderer shares
# the GL context directly. Must be set before GTK initialises the display.
os.environ.setdefault("GSK_RENDERER", "gl")  # "ngl" was renamed "gl" in GTK 4.18

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio  # noqa: E402

from . import db  # noqa: E402

APP_ID = "dev.xlab.TV"


class XlabApp(Adw.Application):
    def __init__(self, args: argparse.Namespace):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.NON_UNIQUE)
        self.args = args
        self.win = None

    def do_startup(self):
        Adw.Application.do_startup(self)
        Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        from .window import install_css
        install_css()

        for name, accels, cb in (
            ("playlists", ["<Control>p"], lambda *_: self.win and self.win.open_playlist_manager()),
            ("quit", ["<Control>q"], lambda *_: self.win.close() if self.win else self.quit()),
        ):
            act = Gio.SimpleAction.new(name, None)
            act.connect("activate", cb)
            self.add_action(act)
            self.set_accels_for_action(f"app.{name}", accels)
        self.set_accels_for_action("win.toggle-fullscreen", ["F11"])

    def do_activate(self):
        if self.win is None:
            from .window import XlabWindow
            self.win = XlabWindow(self, db.connect(self.args.db), enable_cec=not self.args.no_cec)
            if not self.args.windowed:
                self.win.fullscreen()
        self.win.present()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="xlab-tv", description="10-foot IPTV player")
    ap.add_argument("--windowed", action="store_true", help="start in a window instead of fullscreen")
    ap.add_argument("--no-cec", action="store_true", help="don't start the HDMI-CEC listener")
    ap.add_argument("--db", help="database path (default: $XDG_DATA_HOME/xlab-tv/xlabtv.db)")
    ap.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s.%(msecs)03d %(levelname)-5s %(name)s: %(message)s",
                        datefmt="%H:%M:%S")
    return XlabApp(args).run([sys.argv[0]])


if __name__ == "__main__":
    sys.exit(main())
