"""Full-screen 10-foot views: the EPG grid guide and the Movies/Series browser."""

from . import common, epg_grid, vod_browser

CSS = common.CSS + epg_grid.CSS + vod_browser.CSS
