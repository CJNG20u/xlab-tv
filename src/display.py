"""Auto frame rate (AFR): switch the TV's refresh rate to match the video.

Wayland apps can't change the display mode themselves, so this uses the
desktop's own tool — ``kscreen-doctor`` on KDE Plasma (incl. Plasma Bigscreen),
``xrandr`` on X11. The resolution is kept; only the refresh rate changes, and
the original mode is restored when playback stops or xStreamLab exits.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess

log = logging.getLogger(__name__)


def target_rates(fps: float) -> list[float]:
    """Refresh rates that show ``fps`` without judder, best first."""
    if not fps or fps <= 0:
        return []
    out = []
    for mult in (1, 2, 3, 4, 5):
        hz = fps * mult
        if 23 <= hz <= 121:
            out.append(hz)
    return out


def pick_rate(fps: float, available: list[float], tol: float = 0.06) -> float | None:
    """The available refresh rate that best matches ``fps`` (``None`` if none fits)."""
    for hz in target_rates(fps):
        close = [r for r in available if abs(r - hz) <= tol]
        if close:
            return min(close, key=lambda r: abs(r - hz))
    return None


class _KScreen:
    tool = "kscreen-doctor"

    def __init__(self):
        self.original: tuple[str, str] | None = None   # (output name, mode id)

    def _outputs(self) -> list[dict]:
        out = subprocess.run([self.tool, "-j"], capture_output=True, text=True, timeout=10).stdout
        data = json.loads(out[out.index("{"):]) if "{" in out else {}
        return [o for o in data.get("outputs", []) if o.get("enabled") and o.get("connected", True)]

    def switch(self, fps: float) -> str | None:
        outs = self._outputs()
        if not outs:
            return None
        o = next((o for o in outs if o.get("priority") == 1), outs[0])
        modes = o.get("modes", [])
        cur = next((m for m in modes if str(m.get("id")) == str(o.get("currentModeId"))), None)
        if cur is None:
            return None
        size = cur.get("size")
        same = [m for m in modes if m.get("size") == size]
        hz = pick_rate(fps, [float(m.get("refreshRate", 0)) for m in same])
        if hz is None:
            return None
        mode = min(same, key=lambda m: abs(float(m.get("refreshRate", 0)) - hz))
        if str(mode.get("id")) == str(cur.get("id")):
            return f"{hz:.3g} Hz"
        if self.original is None:
            self.original = (o["name"], str(cur["id"]))
        subprocess.run([self.tool, f'output.{o["name"]}.mode.{mode["id"]}'], capture_output=True, timeout=15)
        return f"{float(mode.get('refreshRate', hz)):.3g} Hz"

    def restore(self) -> None:
        if self.original:
            name, mode = self.original
            subprocess.run([self.tool, f"output.{name}.mode.{mode}"], capture_output=True, timeout=15)
            self.original = None


class _XRandr:
    tool = "xrandr"
    _MODE = re.compile(r"^\s+(\d+x\d+)\S*\s+(.*)$")

    def __init__(self):
        self.original: tuple[str, str, str] | None = None   # (output, size, rate)

    def switch(self, fps: float) -> str | None:
        out = subprocess.run([self.tool, "--current"], capture_output=True, text=True, timeout=10).stdout
        output = None
        for line in out.splitlines():
            if " connected" in line:
                output = line.split()[0] if (" primary" in line or output is None) else output
        if output is None:
            return None
        block, inside = [], False
        for line in out.splitlines():
            if line.startswith(output + " "):
                inside = True
                continue
            if inside:
                if not line.startswith(" "):
                    break
                block.append(line)
        cur_size, cur_rate, rates = None, None, {}
        for line in block:
            m = self._MODE.match(line)
            if not m:
                continue
            size = m.group(1)
            for tok in m.group(2).split():
                rate = re.match(r"([\d.]+)", tok)
                if not rate:
                    continue
                rates.setdefault(size, []).append(float(rate.group(1)))
                if "*" in tok:
                    cur_size, cur_rate = size, rate.group(1)
        if cur_size is None:
            return None
        hz = pick_rate(fps, rates.get(cur_size, []))
        if hz is None:
            return None
        if self.original is None:
            self.original = (output, cur_size, cur_rate)
        subprocess.run([self.tool, "--output", output, "--mode", cur_size, "--rate", f"{hz:.3f}"],
                       capture_output=True, timeout=15)
        return f"{hz:.3g} Hz"

    def restore(self) -> None:
        if self.original:
            output, size, rate = self.original
            subprocess.run([self.tool, "--output", output, "--mode", size, "--rate", rate],
                           capture_output=True, timeout=15)
            self.original = None


class FrameRateMatcher:
    def __init__(self):
        self.backend = None
        if shutil.which("kscreen-doctor") and os.environ.get("WAYLAND_DISPLAY"):
            self.backend = _KScreen()
        elif shutil.which("xrandr") and os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
            self.backend = _XRandr()
        elif shutil.which("kscreen-doctor"):
            self.backend = _KScreen()

    def available(self) -> bool:
        return self.backend is not None

    def match(self, fps: float | None) -> str | None:
        """Switch to a rate for ``fps``; returns a label like ``"50 Hz"`` or ``None``."""
        if not fps or self.backend is None:
            return None
        try:
            return self.backend.switch(float(fps))
        except (OSError, ValueError, subprocess.SubprocessError, KeyError) as e:
            log.warning("AFR: could not switch refresh rate: %s", e)
            return None

    def restore(self) -> None:
        if self.backend is None:
            return
        try:
            self.backend.restore()
        except (OSError, subprocess.SubprocessError) as e:
            log.warning("AFR: could not restore refresh rate: %s", e)
