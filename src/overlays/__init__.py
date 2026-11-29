"""Translucent live-TV overlays, all driven by the D-pad."""

from . import channel_drawer, info_banner, number_osd

CSS = channel_drawer.CSS + info_banner.CSS + number_osd.CSS
