"""
MttVDD virtual display - core helpers.

Why this is small
-----------------
The previous Parsec VDD engine needed ~750 lines of driver IOCTL pinging,
a keepalive daemon and a guardian process, because Parsec only keeps a
display alive while something pings it.

MttVDD works the opposite way: it is **statically configured**. The driver
reads C:\\VirtualDisplayDriver\\vdd_settings.xml at load time and creates
the declared number of displays. They then simply persist.

So there is no daemon, no ping loop and no "driver wedged" state to recover
from. What is left to do is:

  * read / write the config XML
  * ask Windows what the driver actually exposes
  * reload the driver so config changes take effect
  * change the active mode of a virtual display

That is the whole surface, and it is all below.

Note on paths: C:\\VirtualDisplayDriver\\ is chosen by the driver, not by us.
It is the one location outside C:\\VirtualDisplay\\ and cannot be moved.
"""

import ctypes
import json
import os
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from ctypes import wintypes

ROOT = r"C:\VirtualDisplay"
DRIVER_DIR = os.path.join(ROOT, "driver")
CONFIG_PATH = r"C:\VirtualDisplayDriver\vdd_settings.xml"
# The device instance number (ROOT\DISPLAY\0001 on this machine) is assigned
# when the driver is installed and differs from machine to machine, so it must
# be discovered rather than hardcoded - otherwise a panel copied to another PC
# looks for an instance that does not exist there.
DEVICE_STARTED_MARKS = ("\u5df2\u542f\u52a8", "Started")   # 已启动 / Started


def find_device():
    """Instance id of the running MttVDD device, or None.

    Matches on the driver's own friendly name, "Virtual Display Driver", which
    is English whatever the OS language is (pnputil's labels are localised, the
    device description is not).
    """
    rc, out, _ = _run(["pnputil", "/enum-devices", "/class", "Display"])
    if rc != 0:
        return None
    for blk in re.split(r"\n\s*\n", out):
        if DRIVER_MATCH not in blk:
            continue
        m = re.search(r"ROOT\\DISPLAY\\\d+", blk)
        if not m:
            continue
        if any(k in blk for k in DEVICE_STARTED_MARKS):
            return m.group(0)
    return None
DRIVER_MATCH = "Virtual Display Driver"
MARK = "Currently available display devices:"    # DeviceString the driver reports

# ---------------- Win32 ----------------

_user32 = ctypes.windll.user32


def _ensure_dpi_awareness():
    """Declare this process DPI aware, once, at import.

    Without it Windows virtualises DPI and GetDpiForMonitor cheerfully reports
    96 for every monitor - i.e. every display looks like 100% scaling, which is
    exactly how this was first misread. Best effort: whoever set awareness
    first wins, and a failure here is not fatal.
    """
    try:
        DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)
        if _user32.SetProcessDpiAwarenessContext(
                DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2):
            return True
    except Exception:                                          # noqa: BLE001
        pass
    try:
        if ctypes.windll.shcore.SetProcessDpiAwareness(2) == 0:  # per-monitor
            return True
    except Exception:                                          # noqa: BLE001
        pass
    try:
        return bool(_user32.SetProcessDPIAware())
    except Exception:                                          # noqa: BLE001
        return False


DPI_AWARE = _ensure_dpi_awareness()


class DISPLAY_DEVICEW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("DeviceName", ctypes.c_wchar * 32),
        ("DeviceString", ctypes.c_wchar * 128),
        ("StateFlags", wintypes.DWORD),
        ("DeviceID", ctypes.c_wchar * 128),
        ("DeviceKey", ctypes.c_wchar * 128),
    ]


class DEVMODEW(ctypes.Structure):
    """DEVMODE in its *display* form.

    dmOrientation..dmPrintQuality is a union: for display devices it holds
    dmPosition (POINTL) + dmDisplayOrientation + dmDisplayFixedOutput instead
    of the eight printer shorts. Reading positions is what lets us tell
    "extend" apart from "clone" and move a display around.
    """
    _fields_ = [
        ("dmDeviceName", ctypes.c_wchar * 32),
        ("dmSpecVersion", wintypes.WORD),
        ("dmDriverVersion", wintypes.WORD),
        ("dmSize", wintypes.WORD),
        ("dmDriverExtra", wintypes.WORD),
        ("dmFields", wintypes.DWORD),
        ("dmPositionX", ctypes.c_long),
        ("dmPositionY", ctypes.c_long),
        ("dmDisplayOrientation", wintypes.DWORD),
        ("dmDisplayFixedOutput", wintypes.DWORD),
        ("dmColor", ctypes.c_short),
        ("dmDuplex", ctypes.c_short),
        ("dmYResolution", ctypes.c_short),
        ("dmTTOption", ctypes.c_short),
        ("dmCollate", ctypes.c_short),
        ("dmFormName", ctypes.c_wchar * 32),
        ("dmLogPixels", wintypes.WORD),
        ("dmBitsPerPel", wintypes.DWORD),
        ("dmPelsWidth", wintypes.DWORD),
        ("dmPelsHeight", wintypes.DWORD),
        ("dmDisplayFlags", wintypes.DWORD),
        ("dmDisplayFrequency", wintypes.DWORD),
        ("dmICMMethod", wintypes.DWORD),
        ("dmICMIntent", wintypes.DWORD),
        ("dmMediaType", wintypes.DWORD),
        ("dmDitherType", wintypes.DWORD),
        ("dmReserved1", wintypes.DWORD),
        ("dmReserved2", wintypes.DWORD),
        ("dmPanningWidth", wintypes.DWORD),
        ("dmPanningHeight", wintypes.DWORD),
    ]


ENUM_CURRENT_SETTINGS = -1
CDS_UPDATEREGISTRY = 0x00000001
CDS_TEST = 0x00000002
CDS_SET_PRIMARY = 0x00000010
CDS_NORESET = 0x10000000       # stage this change; apply the batch with a NULL call
DISP_CHANGE_SUCCESSFUL = 0
DISP_CHANGE_BADMODE = -2
DISP_CHANGE_FAILED = -1

DM_POSITION = 0x00000020
DM_PELSWIDTH = 0x00080000
DM_PELSHEIGHT = 0x00100000
DM_DISPLAYFREQUENCY = 0x00400000

# SetDisplayConfig flags. Values matter: SDC_TOPOLOGY_SUPPLIED is 0x10, not
# 0x400 (that is SDC_ALLOW_CHANGES), and it may NOT be combined with the other
# topology flags - it means "caller supplies its own path array" and requires
# that array to be non-NULL.
SDC_TOPOLOGY_INTERNAL = 0x00000001
SDC_TOPOLOGY_CLONE = 0x00000002
SDC_TOPOLOGY_EXTEND = 0x00000004
SDC_TOPOLOGY_EXTERNAL = 0x00000008
SDC_VALIDATE = 0x00000040
SDC_APPLY = 0x00000080

TOPOLOGIES = {
    "extend":   (SDC_TOPOLOGY_EXTEND,   "扩展（物理屏 + 虚拟屏）"),
    "virtual":  (SDC_TOPOLOGY_EXTERNAL, "只用虚拟屏（关掉物理屏）"),
    # 「仅物理屏」原来是 SDC_TOPOLOGY_INTERNAL（Windows 的「仅电脑屏幕」），
    # 那块把扩展出去的物理副屏也一起关掉，所以这个位置改成只关虚拟屏；
    # code 保留但不再走 topology_valid / set_topology（见 disconnect_virtual）。
    "physical": (SDC_TOPOLOGY_INTERNAL, "没有虚拟屏亮着"),
    "clone":    (SDC_TOPOLOGY_CLONE,    "复制（两块屏显示相同内容）"),
}


def _decode(raw):
    """Console tools emit the OEM codepage (GBK on Chinese Windows);
    PowerShell leans UTF-8. Try both, never raise."""
    if not raw:
        return ""
    for enc in ("utf-8", "gbk", "cp936", "big5"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def _run(args, timeout=60):
    """Run a command -> (rc, stdout, stderr). Never raises."""
    try:
        p = subprocess.run(args, capture_output=True, timeout=timeout,
                           creationflags=0x08000000)  # CREATE_NO_WINDOW
        return p.returncode, _decode(p.stdout), _decode(p.stderr)
    except subprocess.TimeoutExpired:
        return 124, "", "timeout after %ss" % timeout
    except Exception as exc:                                  # noqa: BLE001
        return 1, "", str(exc)


# ---------------- config ----------------

DEFAULT_CONFIG = """<?xml version='1.0' encoding='utf-8'?>
<vdd_settings>
    <monitors>
        <count>1</count>
    </monitors>
    <gpu>
        <friendlyname>default</friendlyname>
    </gpu>
    <global>
        <g_refresh_rate>60</g_refresh_rate>
        <g_refresh_rate>120</g_refresh_rate>
        <g_refresh_rate>144</g_refresh_rate>
    </global>
    <resolutions>
        <resolution>
            <width>2560</width>
            <height>1440</height>
            <refresh_rate>60</refresh_rate>
        </resolution>
        <resolution>
            <width>1920</width>
            <height>1080</height>
            <refresh_rate>60</refresh_rate>
        </resolution>
        <resolution>
            <width>3840</width>
            <height>2160</height>
            <refresh_rate>60</refresh_rate>
        </resolution>
        <resolution>
            <width>2160</width>
            <height>1440</height>
            <refresh_rate>60</refresh_rate>
        </resolution>
    </resolutions>
    <options>
        <CustomEdid>false</CustomEdid>
        <PreventSpoof>false</PreventSpoof>
        <EdidCeaOverride>false</EdidCeaOverride>
        <HardwareCursor>true</HardwareCursor>
        <SDR10bit>false</SDR10bit>
        <HDRPlus>false</HDRPlus>
        <logging>false</logging>
        <debuglogging>false</debuglogging>
    </options>
</vdd_settings>
"""


def ensure_config():
    """Create the driver's config file if it is missing.

    Returns the path when it wrote one, None when it was already there.
    Writing to C://VirtualDisplayDriver// needs admin, so callers should be
    prepared for a PermissionError.
    """
    if os.path.exists(CONFIG_PATH):
        return None
    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    with open(CONFIG_PATH, "w", encoding="utf-8", newline="\r\n") as f:
        f.write(DEFAULT_CONFIG)
    return CONFIG_PATH


def read_config(path=CONFIG_PATH):
    """Read vdd_settings.xml into a plain dict.

    Returns {count, gpu, refresh_rates[], resolutions[(w,h,hz)], options{}}.
    Raises FileNotFoundError / ET.ParseError so callers can report precisely.
    """
    tree = ET.parse(path)
    r = tree.getroot()
    cfg = {
        "path": path,
        "count": int((r.findtext("monitors/count") or "1").strip()),
        "gpu": (r.findtext("gpu/friendlyname") or "default").strip(),
        "refresh_rates": [int(e.text) for e in r.findall("global/g_refresh_rate")],
        "resolutions": [],
        "options": {},
    }
    for res in r.findall("resolutions/resolution"):
        try:
            cfg["resolutions"].append((
                int(res.findtext("width")),
                int(res.findtext("height")),
                int(res.findtext("refresh_rate")),
            ))
        except (TypeError, ValueError):
            continue
    opts = r.find("options")
    if opts is not None:
        for o in opts:
            cfg["options"][o.tag] = (o.text or "").strip()
    return cfg


def write_config(cfg, path=CONFIG_PATH):
    """Write a dict produced by read_config() back out.

    Comments in the original file are not preserved (ElementTree drops them).
    That is deliberate: the file is machine-managed from here on, and the
    header comment in driver/vdd_settings.xml is the human reference.
    """
    lines = ["<?xml version='1.0' encoding='utf-8'?>", "<vdd_settings>",
             "    <monitors>",
             "        <count>%d</count>" % cfg.get("count", 1),
             "    </monitors>",
             "    <gpu>",
             "        <friendlyname>%s</friendlyname>" % cfg.get("gpu", "default"),
             "    </gpu>",
             "    <global>"]
    for rate in cfg.get("refresh_rates", []):
        lines.append("        <g_refresh_rate>%d</g_refresh_rate>" % rate)
    lines += ["    </global>", "    <resolutions>"]
    for w, h, hz in cfg.get("resolutions", []):
        lines += ["        <resolution>",
                  "            <width>%d</width>" % w,
                  "            <height>%d</height>" % h,
                  "            <refresh_rate>%d</refresh_rate>" % hz,
                  "        </resolution>"]
    lines += ["    </resolutions>", "    <options>"]
    for k, v in (cfg.get("options") or {}).items():
        lines.append("        <%s>%s</%s>" % (k, v, k))
    lines += ["    </options>", "</vdd_settings>", ""]

    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\r\n") as f:
        f.write("\n".join(lines))
    return path


# ---------------- driver / display state ----------------

def device_installed():
    """True if the MttVDD device exists and is started."""
    return find_device() is not None


def list_displays():
    r"""Every attached display: (device_name, adapter, w, h, hz, is_virtual).

    Reads real pixel modes via EnumDisplaySettings, so a HiDPI physical
    monitor reports 3840x2160 and not the DPI-scaled 1920x1080.

    Each entry also carries `number`: the number Windows' own display settings
    paints on that screen with 「标识」. It is the display source's enumeration
    position, renumbered from 1 - NOT the suffix of \\.\DISPLAYn. Measured on
    this box: the virtual screen is \\.\DISPLAY6 yet Windows labels it 3, and
    the panel has to say the same number or the two screens cannot be told
    apart when the user is standing at the desk.
    """
    out = []
    num = 0
    i = 0
    while True:
        ad = DISPLAY_DEVICEW()
        ad.cb = ctypes.sizeof(DISPLAY_DEVICEW)
        if not _user32.EnumDisplayDevicesW(None, i, ctypes.byref(ad), 0):
            break
        i += 1
        if i > 64:
            break
        name = ad.DeviceName
        if not name:
            continue
        mon = DISPLAY_DEVICEW()
        mon.cb = ctypes.sizeof(DISPLAY_DEVICEW)
        has_monitor = bool(_user32.EnumDisplayDevicesW(
            name, 0, ctypes.byref(mon), 0))
        dm = DEVMODEW()
        dm.dmSize = ctypes.sizeof(DEVMODEW)
        if not _user32.EnumDisplaySettingsW(name, ENUM_CURRENT_SETTINGS,
                                            ctypes.byref(dm)):
            continue
        attached = bool(ad.StateFlags & 0x1)
        # Windows labels the screens that are on, 1..N in enumeration order;
        # sources that are off still occupy an enumeration slot but get no
        # number, which is why DISPLAY6 here is labelled 3.
        if attached:
            num += 1
        out.append({
            "device": name,
            "adapter": ad.DeviceString or "",
            "monitor": mon.DeviceString if has_monitor else "",
            "width": dm.dmPelsWidth,
            "height": dm.dmPelsHeight,
            "hz": dm.dmDisplayFrequency,
            "x": dm.dmPositionX,
            "y": dm.dmPositionY,
            "attached": attached,
            "primary": bool(ad.StateFlags & 0x4),
            "virtual": DRIVER_MATCH in (ad.DeviceString or ""),
            "number": num if attached else 0,
        })
    return out


def virtual_displays():
    """Just the MttVDD displays."""
    return [d for d in list_displays() if d["virtual"]]


def available_modes(device):
    """All modes the driver offers for one display, as sorted (w,h,hz)."""
    modes = set()
    i = 0
    while True:
        dm = DEVMODEW()
        dm.dmSize = ctypes.sizeof(DEVMODEW)
        if not _user32.EnumDisplaySettingsW(device, i, ctypes.byref(dm)):
            break
        modes.add((dm.dmPelsWidth, dm.dmPelsHeight, dm.dmDisplayFrequency))
        i += 1
        if i > 2000:
            break
    return sorted(modes)


def set_mode(device, width, height, hz):
    """Switch one display to a specific mode. Persists across reboots.

    Refuses to touch a display that is not an MttVDD one, so a typo can never
    change the physical monitor's mode.
    """
    target = None
    for d in list_displays():
        if d["device"] == device and d["virtual"]:
            target = d
            break
    if target is None:
        return {"ok": False, "error": "%s is not a virtual display" % device}
    if (width, height, hz) not in available_modes(device):
        return {"ok": False,
                "error": "%dx%d@%d is not offered by the driver"
                         % (width, height, hz)}
    return _apply_mode(device, width, height, hz)


def set_display_mode(device, width, height, hz):
    """Switch any attached screen to one of the modes it reports.

    The layout card's per-screen picker uses this so the physical screen can be
    set from the panel too, exactly like Windows' own resolution list. Safety
    comes from the mode having to exist in EnumDisplaySettings' own list, and
    from Windows' own display-change protection.
    """
    target = next((d for d in list_displays()
                   if d["device"] == device and d["attached"]), None)
    if target is None:
        return {"ok": False, "error": "no such display: %s" % device}
    if (width, height, hz) not in available_modes(device):
        return {"ok": False,
                "error": "%dx%d@%d is not offered by %s"
                         % (width, height, hz, device)}
    return _apply_mode(device, width, height, hz)


def _apply_mode(device, width, height, hz):
    dm = DEVMODEW()
    dm.dmSize = ctypes.sizeof(DEVMODEW)
    _user32.EnumDisplaySettingsW(device, ENUM_CURRENT_SETTINGS, ctypes.byref(dm))
    dm.dmPelsWidth = width
    dm.dmPelsHeight = height
    dm.dmDisplayFrequency = hz
    dm.dmFields = 0x80000 | 0x100000 | 0x400000   # WIDTH|HEIGHT|FREQUENCY

    # test first so we never leave the display in a broken state
    rc = _user32.ChangeDisplaySettingsExW(
        device, ctypes.byref(dm), None, CDS_TEST, None)
    if rc != DISP_CHANGE_SUCCESSFUL:
        return {"ok": False, "error": "mode rejected (code %d)" % rc}

    rc = _user32.ChangeDisplaySettingsExW(
        device, ctypes.byref(dm), None, CDS_UPDATEREGISTRY, None)
    if rc != DISP_CHANGE_SUCCESSFUL:
        return {"ok": False, "error": "apply failed (code %d)" % rc}
    return {"ok": True, "out": "%s -> %dx%d@%d" % (device, width, height, hz)}


def reload_driver():
    """Disable + enable the device so config changes take effect. Needs admin."""
    dev = find_device()
    if not dev:
        return {"ok": False,
                "error": "no running MttVDD device found (is the driver installed?)"}
    rc1, _, e1 = _run(["pnputil", "/disable-device", dev])
    import time
    time.sleep(3)
    rc2, _, e2 = _run(["pnputil", "/enable-device", dev])
    time.sleep(5)
    if rc1 != 0 or rc2 != 0:
        return {"ok": False,
                "error": "reload needs administrator (disable rc=%d, enable rc=%d)"
                         % (rc1, rc2)}
    return {"ok": True, "out": "driver reloaded"}


def is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:                                          # noqa: BLE001
        return False


# ---------------- Sunshine (streaming host) ----------------

SUNSHINE_CONFIG_DIRS = [
    r"C:\Program Files\Sunshine\config",
    r"C:\Program Files (x86)\Sunshine\config",
    os.path.join(os.environ.get("LOCALAPPDATA", ""),
                 "LizardByte", "Sunshine"),
]


def sunshine_config_dir():
    for c in SUNSHINE_CONFIG_DIRS:
        if c and os.path.isdir(c):
            return c
    return None


def sunshine_installed():
    return sunshine_config_dir() is not None


def sunshine_conf_path():
    d = sunshine_config_dir()
    return os.path.join(d, "sunshine.conf") if d else None


def sunshine_log_path():
    d = sunshine_config_dir()
    return os.path.join(d, "sunshine.log") if d else None


def read_conf_pairs(path):
    """Parse a key = value config file into a dict (BOM tolerated)."""
    out = {}
    try:
        with open(path, encoding="utf-8-sig", errors="replace") as f:
            for line in f:
                m = re.match(r"^\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*(.*?)\s*$", line)
                if m:
                    out[m.group(1)] = m.group(2)
    except OSError:
        pass
    return out


def _log_text(limit=None):
    """Sunshine's log as text, optionally only the first `limit` bytes."""
    lp = sunshine_log_path()
    if not lp or not os.path.exists(lp):
        return ""
    try:
        with open(lp, "rb") as f:
            data = f.read(limit) if limit else f.read()
    except OSError:
        return ""
    return data.decode("utf-8", "replace")


def sunshine_displays():
    """Sunshine's own enumeration of the monitors (newest block in the log).

    Each entry carries device_id, display_name, friendly_name and the geometry
    it saw. This is the only place output_name can be resolved back to a screen
    Windows can name.

    Read the head, not the file: the block is printed once at startup, and this
    box's log is currently 1.7 GB of verbose encoder spam while the panel asks
    every 3 seconds. Measured: the marker sits at byte 44,490 of today's log.
    If the head has no complete block (a rotated log, or one truncated
    mid-write), fall back to reading the whole thing.
    """
    pat = re.compile(re.escape(MARK) + r"\s*(\[.*?\n\])", re.S)

    def last_block(txt):
        blocks = pat.findall(txt)
        if not blocks:
            return None
        try:
            return json.loads(blocks[-1])
        except ValueError:
            return None

    devs = last_block(_log_text(4_000_000))
    if devs is None:
        devs = last_block(_log_text())
    return devs or []


def sunshine_virtual_device_id():
    """The virtual display's device_id as Sunshine reports it.

    It can only come from Sunshine's own startup list (see the note on
    output_name above); the log is truncated on every start, so the last block
    in the current log is what matters.
    """
    for dv in sunshine_displays():
        ed = dv.get("edid") or {}
        if ed.get("manufacturer_id") == "MTT" or \
           "MTT" in (dv.get("friendly_name") or ""):
            return dv.get("device_id")
    return None


def display_kind(d):
    return "虚拟屏" if d.get("virtual") else "物理屏"


def describe_display(d):
    if not d:
        return "无"
    return "%s %s %dx%d%s" % (
        display_kind(d), d.get("device", "?"), d.get("width", 0),
        d.get("height", 0), "·主屏" if d.get("primary") else "")


def _sunshine_entry_screen(dv, attached):
    """Windows screen for one Sunshine enumeration entry, or None.

    display_name is the normal join, but the VDD entry comes back with an
    empty name when Sunshine started before the virtual screen was up - its
    EDID still says MTT, so fall back to the attached virtual screen. Without
    this fallback the panel called a perfectly pin-able virtual screen
    "not enumerated" and its config "stale", which is exactly how the virtual
    target ended up greyed out while its device_id was right there.
    """
    edid = dv.get("edid") or {}
    virtual = (edid.get("manufacturer_id") == "MTT"
               or "MTT" in (dv.get("friendly_name") or ""))
    name = dv.get("display_name")
    if name:
        d = next((x for x in attached if x["device"] == name), None)
        if d is not None:
            return d
    if virtual:
        return next((x for x in attached if x["virtual"]), None)
    return None


def sunshine_targets(displays=None):
    """Every attached screen, with Sunshine's device_id where it knows one.

    Listing only what Sunshine enumerated at *its* startup used to hide a
    screen that was plugged in (or woken) later: the extended physical monitor
    showed up in Windows and in the "phone cannot see" line, but the 「手机看
    哪块」row simply had no button for it. The row now follows Windows' own
    attached list and carries key = None for screens Sunshine has not seen yet;
    the caller restarts Sunshine, which re-enumerates, then pins the device_id.

    key  = output_name's value when Sunshine listed the screen, else None
    gdi  = the Windows display name - stable no matter what Sunshine saw
    """
    if displays is None:
        displays = list_displays()
    attached = [d for d in displays if d.get("attached")]
    by_gdi = {}
    for dv in sunshine_displays():
        d = _sunshine_entry_screen(dv, attached)
        if d is not None and d["device"] not in by_gdi:
            by_gdi[d["device"]] = dv
    targets = []
    for d in attached:
        dv = by_gdi.get(d["device"]) or {}
        targets.append({
            "key": dv.get("device_id"),
            "number": d.get("number") or 0,
            "kind": "virtual" if d["virtual"] else "physical",
            "name": dv.get("friendly_name") or d.get("monitor") or "",
            "gdi": d["device"],
            "primary": bool(d.get("primary")),
        })
    targets.sort(key=lambda t: (t["number"] or 99, t["gdi"]))
    return targets


def capture_target(settings=None, displays=None):
    """Which screen the phone actually sees.

    Sunshine duplicates exactly ONE display per session: the one output_name
    names, or - when output_name is empty - the primary. "跟随系统" therefore
    does not mean "the whole desktop": a window dragged onto the other screen
    stays off the phone. That gap is the most misunderstood part of this setup,
    so it gets stated as a fact naming the screen rather than as a mode.
    """
    if displays is None:
        displays = list_displays()
    attached = [d for d in displays if d.get("attached")]
    if not attached:
        return {"kind": "none", "display": None, "label": "没有接好的显示器",
                "note": "", "others": []}
    st = settings or {}
    out = (st.get("output_name") or "").strip()
    named = None
    if out:
        for dv in sunshine_displays():
            if dv.get("device_id") != out:
                continue
            named = _sunshine_entry_screen(dv, attached)
            break
        if named is None:
            return {"kind": "stale", "display": None,
                    "label": "output_name = %s" % out,
                    "note": "Sunshine 钉的那块屏当前不在位（重启过或换过分辨率），"
                            "串流可能黑屏或抓到别处",
                    "others": [describe_display(d) for d in attached]}
    target = named or next((d for d in attached if d["primary"]), attached[0])
    mode = (st.get("dd_configuration_option") or "disabled").strip()
    if named:
        blank = mode == "ensure_only_display"
        note = ("钉住这块屏，串流期间其他屏会黑（断开后恢复）" if blank
                else "钉住这块屏，其他屏照常可用，只是手机看不到它们")
    else:
        blank = False
        note = "「跟随系统」抓的是主显示器这一块，不是整个桌面"
    return {
        "kind": "named" if named else "primary",
        "display": target,
        "label": describe_display(target),
        "note": note,
        "dd_option": mode,
        "blanks_others": blank,
        "others": [describe_display(d) for d in attached if d is not target],
    }


STREAM_KEEP_OTHERS = "disabled"               # 另一块屏照常可用，只是手机看不到它
STREAM_BLANK_OTHERS = "ensure_only_display"   # 串流期间只留被钉那块，断开自动还原


def sunshine_display_ids(displays=None):
    """{'physical': id, 'virtual': id} - Sunshine's own device ids, either may be None.

    The ids only exist in Sunshine's startup enumeration (its log); the Windows
    side says which of those screens is attached and which one is the VDD.
    display_name is the normal join; the VDD entry falls back to its EDID when
    Sunshine could not read a GDI name for it (see _sunshine_entry_screen).
    """
    if displays is None:
        displays = list_displays()
    attached = [d for d in displays if d.get("attached")]
    ids = {"physical": None, "virtual": None}
    for dv in sunshine_displays():
        d = _sunshine_entry_screen(dv, attached)
        if d is None:
            continue
        kind = "virtual" if d["virtual"] else "physical"
        if ids[kind] is None:
            ids[kind] = dv.get("device_id")
    return ids


def set_stream_output(dev_id, dd_option=STREAM_KEEP_OTHERS):
    """Write the capture target and the other-screen policy as one atomic edit.

    ``dev_id=None`` removes output_name, which hands the choice back to Windows
    (Sunshine then duplicates the primary). ``dd_option`` is Sunshine's
    dd_configuration_option: 'disabled' leaves the topology alone,
    'ensure_only_display' keeps only the pinned screen active for the duration
    of the session and reverts when the last client leaves.

    The old pair of functions did this with two near-identical copies of the
    same writer, and only one of them self-checked the result - which is how
    「跟随系统」 once ended up writing a half-edited config. Assert first, write
    second, no BOM (Sunshine reads a BOM as part of the first key's name).
    """
    cp = sunshine_conf_path()
    if not cp:
        return {"ok": False, "error": "本机未安装 Sunshine"}
    with open(cp, encoding="utf-8-sig", errors="replace") as f:
        lines = f.read().split("\n")
    want = {"dd_configuration_option": dd_option}
    if dev_id:
        want["output_name"] = dev_id
    seen, out = set(), []
    for line in lines:
        m = re.match(r"^\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*=", line)
        key = m.group(1) if m else None
        if key == "output_name" and not dev_id:
            continue                       # drop it: no fixed capture target
        if key in want:
            seen.add(key)
            out.append("%s = %s" % (key, want[key]))
        else:
            out.append(line)
    for k, v in want.items():
        if k not in seen:
            out.append("%s = %s" % (k, v))
    txt = "\n".join(out)
    has_out = bool(re.search(r"^\s*output_name\s*=", txt, re.M))
    if has_out != bool(dev_id):
        return {"ok": False, "error": "改写后自检未通过（output_name），已放弃写入"}
    if txt.count("dd_configuration_option = %s" % dd_option) != 1:
        return {"ok": False, "error": "改写后自检未通过（dd_configuration_option），已放弃写入"}
    with open(cp, "w", encoding="utf-8", newline="\n") as f:
        f.write(txt)
    return {"ok": True,
            "out": "output_name = %s\ndd_configuration_option = %s"
                   % (dev_id or "（已移除，抓主显示器）", dd_option)}


def configure_sunshine_streaming():
    """Legacy entry point: pin the virtual screen and blank the others.

    ensure_only_display is a deliberate choice, not an oversight: in extend mode
    a window opened on the PC can land on the physical screen and then be
    invisible to the phone, so the desktop has to live on the virtual display
    alone, and the default revert brings the monitor back when the last session
    ends. Known cost: the topology is rewritten at session start and again ~3s
    after each disconnect, so a connect landing in that window can fail once and
    succeed on retry. The panel now offers 'keep the other screen' as the
    alternative (dd_configuration_option = disabled) instead of hard-coding this.
    """
    dev_id = sunshine_virtual_device_id()
    if not dev_id:
        return {"ok": False,
                "error": "Sunshine 日志里还没有虚拟屏的 device_id —— "
                         "先重启一次 Sunshine 再试"}
    return set_stream_output(dev_id, STREAM_BLANK_OTHERS)


def configure_sunshine_follow_display():
    """Hand the display choice back to Windows.

    Sunshine stops managing the topology entirely: output_name goes away and
    dd_configuration_option becomes disabled, which per Sunshine's own schema
    also neutralises the other dd_* keys. Whatever the user picks in Settings
    (extend / duplicate / second screen only) is then what the phone sees.
    """
    return set_stream_output(None, STREAM_KEEP_OTHERS)


def restart_sunshine():
    """Restart the Sunshine service (admin)."""
    rc, _o, _e = _run(["net", "stop", "SunshineService"])
    if rc != 0:
        return {"ok": False, "error": "net stop SunshineService 失败 (rc=%d)" % rc}
    rc, _o, _e = _run(["net", "start", "SunshineService"])
    if rc != 0:
        return {"ok": False, "error": "net start SunshineService 失败 (rc=%d)" % rc}
    return {"ok": True, "out": "Sunshine 已重启"}


# ---------------- driver install (portable, bundled in the panel exe) -----

BUNDLED_DRIVER_FILES = ("MttVDD.inf", "MttVDD.dll", "MttVDD.cat", "devcon.exe")


def driver_source_dir():
    """Directory holding the driver files: the project, or the exe bundle."""
    cands = [os.path.join(ROOT, "driver")]
    base = getattr(sys, "_MEIPASS", None)
    if base:
        cands.append(os.path.join(base, "driver"))
    for c in cands:
        if all(os.path.exists(os.path.join(c, f)) for f in BUNDLED_DRIVER_FILES):
            return c
    return None


def install_driver_bundled():
    r"""Install the driver from the files carried in the panel exe.

    Idempotent on purpose: re-running devcon install while the device is
    present creates a second instance (that is how this machine ended up with
    ROOT\DISPLAY\0001 and 0002 at the same time), so an existing running
    device is a no-op.

    The driver files are copied next to the config first and installed from
    there, so they outlive the exe's temporary unpack directory.
    """
    existing = find_device()
    if existing:
        return {"ok": True, "out": "驱动已安装（%s），无需重复安装" % existing}

    src = driver_source_dir()
    if not src:
        return {"ok": False,
                "error": "找不到驱动文件（需要 MttVDD.inf/dll/cat 和 devcon.exe）"}

    dst = os.path.join(os.path.dirname(CONFIG_PATH), "driver")
    os.makedirs(dst, exist_ok=True)
    for f in BUNDLED_DRIVER_FILES:
        shutil.copy2(os.path.join(src, f), os.path.join(dst, f))

    ensure_config()

    devcon = os.path.join(dst, "devcon.exe")
    rc, _out, _err = _run([devcon, "install",
                           os.path.join(dst, "MttVDD.inf"), "Root\\MttVDD"])
    _run([devcon, "rescan"])
    import time
    time.sleep(4)

    dev = find_device()
    if rc != 0 or not dev:
        return {"ok": False,
                "error": "devcon install 失败 (rc=%s)；"
                         "如果屏幕黑了按 Win+P 恢复" % rc}
    return {"ok": True, "out": "驱动已安装（%s）" % dev}


# ---------------- multi-monitor: topology, position, primary ----------------

_user32.SetDisplayConfig.argtypes = [wintypes.UINT, ctypes.c_void_p,
                                     wintypes.UINT, ctypes.c_void_p,
                                     wintypes.UINT]
_user32.SetDisplayConfig.restype = ctypes.c_long


def topology_valid(name):
    """True if Windows will accept this choice right now.

    "physical" is not a Windows topology any more: it means 只关虚拟屏
    (disconnect_virtual), so it is only offered while a virtual screen is on
    and at least one physical screen would stay lit.
    """
    if name not in TOPOLOGIES:
        return False
    if name == "physical":
        return virtual_off_possible()
    code = TOPOLOGIES[name][0]
    return _user32.SetDisplayConfig(0, None, 0, None, SDC_VALIDATE | code) == 0


def set_topology(name):
    """Switch between extend / only-virtual / virtual-off / clone.

    NOTE for callers: "virtual" turns the physical monitor OFF. If the user is
    looking at this panel on the physical monitor, their screen goes dark until
    it is switched back - the UI must warn before offering it.
    "physical" only turns the VIRTUAL screen off; the physical screens,
    including an extended second monitor, stay exactly where they are.
    """
    if name not in TOPOLOGIES:
        return {"ok": False, "error": "unknown topology: %s" % name}
    if name == "physical":
        return disconnect_virtual()
    code, _label = TOPOLOGIES[name]
    rc = _user32.SetDisplayConfig(0, None, 0, None, SDC_APPLY | code)
    if rc != 0:
        return {"ok": False, "error": "SetDisplayConfig failed (code %d)" % rc}
    return {"ok": True, "out": "已切换到「%s」" % TOPOLOGIES[name][1]}


def current_topology():
    """Infer the active topology from what is actually on the desktop."""
    attached = [d for d in list_displays() if d["attached"]]
    vds = [d for d in attached if d["virtual"]]
    phys = [d for d in attached if not d["virtual"]]
    if not attached:
        return None
    if vds and not phys:
        return "virtual"
    if phys and not vds:
        return "physical"
    if vds and phys:
        v, p = vds[0], phys[0]
        same_place = (v["x"] == p["x"] and v["y"] == p["y"])
        same_size = (v["width"] == p["width"] and v["height"] == p["height"])
        return "clone" if (same_place and same_size) else "extend"
    return None


def set_position(device, x, y):
    """Move an attached display to (x, y) in the virtual desktop.

    The primary display stays pinned at (0,0) by Windows' rule, so it is
    refused. Everything else - a physical second screen or a virtual one -
    can be moved. Windows also refuses overlap (measured: it returns success
    but clamps the overlapping axis), which is why the panel's drag preview
    pushes boxes apart before writing.
    """
    target = next((d for d in list_displays()
                   if d["device"] == device and d["attached"]), None)
    if target is None:
        return {"ok": False, "error": "no such display: %s" % device}
    if target["primary"]:
        return {"ok": False, "error": "主显示器固定在 (0,0)，不能直接移动"}

    dm = DEVMODEW()
    dm.dmSize = ctypes.sizeof(DEVMODEW)
    _user32.EnumDisplaySettingsW(device, ENUM_CURRENT_SETTINGS, ctypes.byref(dm))
    dm.dmPositionX = int(x)
    dm.dmPositionY = int(y)
    dm.dmFields = DM_POSITION | DM_PELSWIDTH | DM_PELSHEIGHT | DM_DISPLAYFREQUENCY
    rc = _user32.ChangeDisplaySettingsExW(
        device, ctypes.byref(dm), None, CDS_TEST, None)
    if rc != DISP_CHANGE_SUCCESSFUL:
        return {"ok": False, "error": "move rejected (code %d)" % rc}
    rc = _user32.ChangeDisplaySettingsExW(
        device, ctypes.byref(dm), None, CDS_UPDATEREGISTRY, None)
    if rc != DISP_CHANGE_SUCCESSFUL:
        return {"ok": False, "error": "move failed (code %d)" % rc}
    return {"ok": True, "out": "%s 移到 (%d, %d)" % (device, x, y)}


def side_position(virtual, ref, side):
    """Where (x, y) `virtual` must go to sit on `side` of `ref`.

    Shared by place_beside and the panel's schematic, so the ghost the user
    clicks and the coordinate Windows actually writes cannot drift apart.
    """
    if side == "right":
        return (ref["x"] + ref["width"], ref["y"])
    if side == "left":
        return (ref["x"] - virtual["width"], ref["y"])
    if side == "above":
        return (ref["x"], ref["y"] - virtual["height"])
    if side == "below":
        return (ref["x"], ref["y"] + ref["height"])
    return None


def place_beside(device, side):
    """Put the virtual display to the left/right/above/below the primary."""
    virtual = None
    for d in list_displays():
        if d["device"] == device and d["virtual"]:
            virtual = d
            break
    if virtual is None:
        return {"ok": False, "error": "%s is not a virtual display" % device}

    others = [d for d in list_displays() if d["attached"] and d["device"] != device]
    if not others:
        return {"ok": False, "error": "没有其它显示器可以参照"}
    ref = [d for d in others if d["primary"]] or others
    r = ref[0]

    pos = side_position(virtual, r, side)
    if pos is None:
        return {"ok": False, "error": "unknown side: %s" % side}
    return set_position(device, pos[0], pos[1])


SIDE_LABELS = {"left": "在左侧", "right": "在右侧",
               "above": "在上方", "below": "在下方"}


def reference_display(displays, virtual):
    """The screen `place_beside` measures from: the primary that is not the
    virtual one, else the first attached display that is not."""
    others = [d for d in displays
              if d["attached"] and d["device"] != virtual["device"]]
    if not others:
        return None
    return ([d for d in others if d["primary"]] or others)[0]


def virtual_side(displays=None):
    """(side, exact) for where the virtual screen sits, or (None, False).

    The inverse of place_beside. The panel has to light up the button that
    matches reality, and Windows happily keeps a half-dragged layout, so
    `exact` says whether it is actually on the snap position or merely leaning
    that way.
    """
    if displays is None:
        displays = list_displays()
    vd = next((d for d in displays if d["attached"] and d["virtual"]), None)
    if vd is None:
        return None, False
    ref = reference_display(displays, vd)
    if ref is None:
        return None, False
    for side in ("left", "right", "above", "below"):
        if (vd["x"], vd["y"]) == side_position(vd, ref, side):
            return side, True
    cx = (vd["x"] + vd["width"] / 2.0) - (ref["x"] + ref["width"] / 2.0)
    cy = (vd["y"] + vd["height"] / 2.0) - (ref["y"] + ref["height"] / 2.0)
    if abs(cx) >= abs(cy):
        return ("right" if cx > 0 else "left"), False
    return ("below" if cy > 0 else "above"), False


def make_primary(device):
    """Make a display the primary one.

    Measured on this box: a lone ChangeDisplaySettingsEx(CDS_SET_PRIMARY) for
    the second screen returns DISP_CHANGE_SUCCESSFUL and changes *nothing* -
    the current primary still occupies (0,0) and Windows refuses to move the
    primary by itself. That is why the panel's 「主显示器 -> 虚拟屏」 button
    reported success while the highlight jumped straight back. The two changes
    have to be staged with CDS_NORESET and applied together in one batch.

    The batch keeps the arrangement intact: every screen is translated by the
    same amount so the new primary lands on (0,0) and nothing else moves
    relative to anything else.
    """
    displays = list_displays()
    attached = [d for d in displays if d["attached"]]
    target = next((d for d in attached if d["device"] == device), None)
    if target is None:
        return {"ok": False, "error": "no such display: %s" % device}
    if target["primary"]:
        return {"ok": True, "out": "%s 已经是主显示器" % device}

    others = [d for d in attached if d["device"] != device]
    dx, dy = -target["x"], -target["y"]          # shift that puts target on (0,0)
    plan = [(target, 0, 0, CDS_SET_PRIMARY)]
    plan += [(d, d["x"] + dx, d["y"] + dy, 0) for d in others]

    staged = []
    for d, x, y, extra in plan:
        dm = DEVMODEW()
        dm.dmSize = ctypes.sizeof(dm)
        if not _user32.EnumDisplaySettingsW(d["device"], ENUM_CURRENT_SETTINGS,
                                            ctypes.byref(dm)):
            return {"ok": False,
                    "error": "读不到 %s 当前模式，未做任何改动" % d["device"]}
        dm.dmPositionX, dm.dmPositionY = int(x), int(y)
        dm.dmFields = (DM_POSITION | DM_PELSWIDTH | DM_PELSHEIGHT |
                       DM_DISPLAYFREQUENCY)
        rc = _user32.ChangeDisplaySettingsExW(
            d["device"], ctypes.byref(dm), None,
            CDS_UPDATEREGISTRY | CDS_NORESET | extra, None)
        if rc != DISP_CHANGE_SUCCESSFUL:
            # Nothing has been applied yet (every stage carried CDS_NORESET),
            # so bailing out here leaves the desktop exactly as it was.
            return {"ok": False,
                    "error": "预置 %s 失败（code %d），未应用任何改动" % (d["device"], rc)}
        staged.append((d["device"], x, y))

    rc = _user32.ChangeDisplaySettingsExW(None, None, None, 0, None)   # apply all
    if rc != DISP_CHANGE_SUCCESSFUL:
        return {"ok": False, "error": "应用失败（code %d）" % rc}
    return {"ok": True, "out": "%s 已设为主显示器" % device}


# ---------------- per-monitor scaling (read + write) ----------------

class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def get_scaling(device):
    """Effective DPI scale of a display, as a percentage (100, 125, 150...)."""
    target = None
    for d in list_displays():
        if d["device"] == device and d["attached"]:
            target = d
            break
    if target is None:
        return None
    try:
        shcore = ctypes.windll.shcore
        pt = _POINT(target["x"] + max(1, target["width"] // 2),
                    target["y"] + max(1, target["height"] // 2))
        MONITOR_DEFAULTTONEAREST = 2
        hmon = _user32.MonitorFromPoint(pt, MONITOR_DEFAULTTONEAREST)
        if not hmon:
            return None
        dx = wintypes.UINT()
        dy = wintypes.UINT()
        MDT_EFFECTIVE_DPI = 0
        if shcore.GetDpiForMonitor(hmon, MDT_EFFECTIVE_DPI,
                                   ctypes.byref(dx), ctypes.byref(dy)) != 0:
            return None
        return int(round(dx.value * 100.0 / 96.0))
    except Exception:                                          # noqa: BLE001
        return None


# DisplayConfig device-info packet types. The setter is defined in the SDK
# headers but omitted from the public enum docs; measured on Windows 10 19045
# it returns 0 and the new scale is live immediately (GetDpiForMonitor sees it
# on the next call). The registry route (PerMonitorSettings\DpiValue) did not
# take effect without a sign-out; this one does.
_DC_GET_SOURCE_NAME = 1
_DC_SET_DPI_SCALE = -4
_QDC_ONLY_ACTIVE_PATHS = 2
# Windows' scaling ladder; scaleRel counts steps on this ladder from the
# screen's recommended entry.
SCALE_PCTS = (100, 125, 150, 175, 200, 225, 250, 300, 350, 400, 450, 500)


class _LUID(ctypes.Structure):
    _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]


class _DCPathSource(ctypes.Structure):
    _fields_ = [("adapterId", _LUID), ("id", wintypes.UINT),
                ("modeInfoIdx", wintypes.UINT), ("statusFlags", wintypes.UINT)]


class _DCRational(ctypes.Structure):
    _fields_ = [("Numerator", wintypes.UINT), ("Denominator", wintypes.UINT)]


class _DCPathTarget(ctypes.Structure):
    _fields_ = [("adapterId", _LUID), ("id", wintypes.UINT),
                ("modeInfoIdx", wintypes.UINT),
                ("outputTechnology", ctypes.c_int),
                ("rotation", ctypes.c_int),
                ("scaling", ctypes.c_int),
                ("refreshRate", _DCRational),
                ("scanLineOrdering", ctypes.c_int),
                ("targetAvailable", wintypes.BOOL),
                ("statusFlags", wintypes.UINT)]


class _DCPathInfo(ctypes.Structure):
    _fields_ = [("sourceInfo", _DCPathSource),
                ("targetInfo", _DCPathTarget),
                ("flags", wintypes.UINT)]


class _DCModeInfo(ctypes.Structure):
    # 16 bytes of header + the 48-byte mode union (x64)
    _fields_ = [("infoType", ctypes.c_int), ("id", wintypes.UINT),
                ("adapterId", _LUID), ("blob", ctypes.c_byte * 48)]


class _DCDeviceInfoHeader(ctypes.Structure):
    _fields_ = [("type", ctypes.c_int), ("size", wintypes.UINT),
                ("adapterId", _LUID), ("id", wintypes.UINT)]


class _DCSourceName(ctypes.Structure):
    _fields_ = [("header", _DCDeviceInfoHeader),
                ("viewGdiDeviceName", wintypes.WCHAR * 32)]


class _DCScaleSet(ctypes.Structure):
    _fields_ = [("header", _DCDeviceInfoHeader), ("scaleRel", ctypes.c_int32)]


def _display_source(device):
    r"""(adapter LUID, source id) for a GDI display like \\.\DISPLAY6."""
    np = wintypes.UINT(32)
    nm = wintypes.UINT(64)
    if _user32.GetDisplayConfigBufferSizes(
            _QDC_ONLY_ACTIVE_PATHS, ctypes.byref(np), ctypes.byref(nm)) != 0:
        return None
    paths = (_DCPathInfo * max(1, np.value))()
    modes = (_DCModeInfo * max(1, nm.value))()
    if _user32.QueryDisplayConfig(
            _QDC_ONLY_ACTIVE_PATHS, ctypes.byref(np), paths,
            ctypes.byref(nm), modes, None) != 0:
        return None
    for i in range(np.value):
        src = paths[i].sourceInfo
        req = _DCSourceName()
        req.header.type = _DC_GET_SOURCE_NAME
        req.header.size = ctypes.sizeof(req)
        req.header.adapterId = src.adapterId
        req.header.id = src.id
        if (_user32.DisplayConfigGetDeviceInfo(ctypes.byref(req)) == 0
                and req.viewGdiDeviceName == device):
            return src.adapterId, src.id
    return None


def _set_scale_rel(adapter, sid, rel):
    pkt = _DCScaleSet()
    pkt.header.type = _DC_SET_DPI_SCALE
    pkt.header.size = ctypes.sizeof(pkt)
    pkt.header.adapterId = adapter
    pkt.header.id = sid
    pkt.scaleRel = int(rel)
    rc = _user32.DisplayConfigSetDeviceInfo(ctypes.byref(pkt))
    return rc == 0, rc


def _scale_index(percent):
    return min(range(len(SCALE_PCTS)),
               key=lambda i: abs(SCALE_PCTS[i] - int(percent)))


def _wait_scaling(device, before, timeout=0.9):
    """Read the scale until it leaves `before`, or the timeout runs out.

    The display service updates GetDpiForMonitor asynchronously; a fixed
    sleep of 0.18 s was enough for a plain scaling change but not right after
    a resolution switch, which made the calibration below read the old value
    and pick a relative step that landed one rung short (measured: asked for
    225%, got 175%).
    """
    import time
    t0 = time.time()
    value = get_scaling(device)
    while time.time() - t0 < timeout:
        value = get_scaling(device)
        if value is not None and value != before:
            return value
        time.sleep(0.04)
    return value if value is not None else before


def set_scaling(device, percent):
    """Set one screen's scaling and report the value Windows actually took.

    scaleRel counts steps of 25% from that screen's *recommended* scale, so 0
    is not 100% (measured: this virtual screen's recommended scale is 125%,
    and it tops out at 225%). The first set therefore asks for 0 and reads the
    base back; a screen that clamps reports the clamped value rather than
    pretending the request landed.
    """
    target = next((d for d in list_displays()
                   if d["device"] == device and d["attached"]), None)
    if target is None:
        return {"ok": False, "error": "no such display: %s" % device}
    src = _display_source(device)
    if src is None:
        return {"ok": False, "error": "找不到显示源：%s" % device}
    adapter, sid = src
    now = get_scaling(device)
    if now is None:
        return {"ok": False, "error": "读不到当前缩放：%s" % device}
    want = int(round(float(percent)))
    if now == want:
        return {"ok": True, "out": "%s 缩放已经是 %d%%" % (device, want)}

    ok, rc = _set_scale_rel(adapter, sid, 0)          # calibrate the base
    if not ok:
        return {"ok": False, "error": "缩放接口不可用（code %d）" % rc}
    base = _wait_scaling(device, now)
    if want == base:
        return {"ok": True, "out": "%s 缩放 -> %d%%" % (device, base)}
    rel = _scale_index(want) - _scale_index(base)
    ok, rc = _set_scale_rel(adapter, sid, rel)
    if not ok:
        _set_scale_rel(adapter, sid, _scale_index(now) - _scale_index(base))
        return {"ok": False, "error": "设置失败（code %d）" % rc}
    got = _wait_scaling(device, base)
    if got is None:
        return {"ok": False, "error": "设置后读不回缩放：%s" % device}
    if got != want:
        return {"ok": True,
                "out": "%s 缩放 -> %d%%（该屏只到 %d%%）" % (device, got, got)}
    return {"ok": True, "out": "%s 缩放 -> %d%%" % (device, got)}


# --------------------------------------------------------------------------- #
# 只关虚拟屏：Windows 的「断开这块显示器」，不是「仅电脑屏幕」
# --------------------------------------------------------------------------- #

SDC_USE_SUPPLIED_DISPLAY_CONFIG = 0x00000020
SDC_PATH_ACTIVE = 0x00000001

# 私有 WinDLL 实例：在共享的 ctypes.windll.user32 上再挂一套签名，会把别处
# 的调用约定顶掉（那是这个仓库踩过的坑），所以另开一个句柄。
_dc = ctypes.WinDLL("user32", use_last_error=True)
_dc.GetDisplayConfigBufferSizes.argtypes = [
    wintypes.UINT, ctypes.POINTER(wintypes.UINT), ctypes.POINTER(wintypes.UINT)]
_dc.GetDisplayConfigBufferSizes.restype = ctypes.c_long
_dc.QueryDisplayConfig.argtypes = [
    wintypes.UINT, ctypes.POINTER(wintypes.UINT), ctypes.POINTER(_DCPathInfo),
    ctypes.POINTER(wintypes.UINT), ctypes.POINTER(_DCModeInfo), ctypes.c_void_p]
_dc.QueryDisplayConfig.restype = ctypes.c_long
_dc.SetDisplayConfig.argtypes = [
    wintypes.UINT, ctypes.POINTER(_DCPathInfo),
    wintypes.UINT, ctypes.POINTER(_DCModeInfo), wintypes.UINT]
_dc.SetDisplayConfig.restype = ctypes.c_long
_dc.DisplayConfigGetDeviceInfo.argtypes = [ctypes.c_void_p]
_dc.DisplayConfigGetDeviceInfo.restype = ctypes.c_long


def _active_paths():
    """(n, pathArray, m, modeArray) - 当前活动的那些显示路径。"""
    np_, nm_ = wintypes.UINT(0), wintypes.UINT(0)
    if _dc.GetDisplayConfigBufferSizes(
            _QDC_ONLY_ACTIVE_PATHS, ctypes.byref(np_), ctypes.byref(nm_)) != 0:
        return 0, None, 0, None
    paths = (_DCPathInfo * max(1, np_.value))()
    modes = (_DCModeInfo * max(1, nm_.value))()
    if _dc.QueryDisplayConfig(_QDC_ONLY_ACTIVE_PATHS, ctypes.byref(np_), paths,
                              ctypes.byref(nm_), modes, None) != 0:
        return 0, None, 0, None
    return np_.value, paths, nm_.value, modes


def _path_source_name(path):
    r"""这条 path 对应的 GDI 名字（\\.\DISPLAY6 这种），读不到回 None。"""
    req = _DCSourceName()
    req.header.type = _DC_GET_SOURCE_NAME
    req.header.size = ctypes.sizeof(req)
    req.header.adapterId = path.sourceInfo.adapterId
    req.header.id = path.sourceInfo.id
    if _dc.DisplayConfigGetDeviceInfo(ctypes.byref(req)) != 0:
        return None
    return req.viewGdiDeviceName


def virtual_off_possible(displays=None):
    """能不能只关虚拟屏：得有虚拟屏可关，也得留着一块看得见的物理屏。"""
    attached = [d for d in (displays if displays is not None
                            else list_displays()) if d.get("attached")]
    return (any(d["virtual"] for d in attached)
            and any(not d["virtual"] for d in attached))


def disconnect_virtual():
    """把虚拟屏那一路从活动拓扑里摘掉；物理屏（含扩展出去的副屏）一块不动。

    为什么不走 SDC_TOPOLOGY_INTERNAL：那是 Windows 的「仅电脑屏幕」，会把
    外接的物理副屏一起关掉，而这里要的只是「别要虚拟屏」。做法按
    SetDisplayConfig 的文档：只有带 SDC_PATH_ACTIVE 的 path 会被应用，所以
    清掉虚拟屏那条的 ACTIVE 位，mode 数组原样带着，用
    SDC_APPLY | SDC_USE_SUPPLIED_DISPLAY_CONFIG（文档里「临时配置」那一档，
    不写数据库，免得把「扩展」的存档改掉）。

    实测（2026-11-01，本机 4K 主屏 + 2160x1440 扩展物理屏 + 2560x1440 虚拟屏，
    连关连开 3 轮）：关掉后两块物理屏的编号/坐标/分辨率/缩放逐位不变；
    接回只要点「扩展」（SDC_TOPOLOGY_EXTEND 用数据库里上次扩展的配置），
    虚拟屏回到 @(1277,-1440) 2560x1440@60 缩放 225%，也逐位不变 ——
    所以不需要自己存快照，面板重开、进程没了都还能接回来。
    """
    attached = [d for d in list_displays() if d["attached"]]
    vds = [d for d in attached if d["virtual"]]
    phys = [d for d in attached if not d["virtual"]]
    if not vds:
        return {"ok": False, "error": "现在没有挂着的虚拟屏，不用关"}
    if not phys:
        return {"ok": False,
                "error": "只剩虚拟屏，关了就没有看得见的屏 —— 先点「扩展」把物理屏叫回来"}
    n, paths, m, modes = _active_paths()
    if not n:
        return {"ok": False, "error": "读不到显示路径表"}
    names = {d["device"] for d in vds}
    hit = [i for i in range(n) if _path_source_name(paths[i]) in names]
    if not hit:
        return {"ok": False,
                "error": "活动显示路径里找不到虚拟屏（%s）" % "、".join(sorted(names))}
    for i in hit:
        paths[i].flags &= ~SDC_PATH_ACTIVE
    rc = _dc.SetDisplayConfig(n, paths, m, modes,
                              SDC_APPLY | SDC_USE_SUPPLIED_DISPLAY_CONFIG)
    if rc != 0:
        return {"ok": False, "error": "SetDisplayConfig failed (code %d)" % rc}
    return {"ok": True,
            "out": "虚拟屏已关闭；%d 块物理屏（含扩展副屏）没动 —— "
                   "要接回来点「扩展」" % len(phys)}


_last_device_installed = None


def status(light=False):
    """One call for the panel / CLI to render everything.

    light=True skips the pnputil subprocess, for UI polling loops where a
    ~200ms spawn every few seconds would show up as stutter. The driver
    presence flag is still reported, just taken from the cached last value.
    """
    global _last_device_installed
    if light and _last_device_installed is not None:
        # cached - the cheap path for the UI polling loop
        inst = _last_device_installed
    else:
        # cold cache: a light call must still answer correctly, otherwise the
        # panel would report "driver not installed" on its very first poll
        inst = device_installed()
        _last_device_installed = inst
    cfg = None
    cfg_error = ""
    try:
        cfg = read_config()
    except FileNotFoundError:
        cfg_error = "config not found: %s" % CONFIG_PATH
    except ET.ParseError as exc:
        cfg_error = "config parse error: %s" % exc
    except Exception as exc:                                   # noqa: BLE001
        cfg_error = str(exc)

    displays = list_displays()
    vd = None
    for d in displays:
        if d["virtual"] and d["attached"]:
            vd = d
            break

    side, side_exact = virtual_side(displays)

    phys = None
    for d in displays:
        if not d["virtual"] and d["attached"]:
            phys = d
            break

    return {
        "device_installed": inst,
        "device_id": find_device(),
        "config": cfg,
        "config_error": cfg_error,
        "config_path": CONFIG_PATH,
        "virtual": vd,
        "virtual_count": sum(1 for d in displays
                             if d["virtual"] and d["attached"]),
        "physical": phys,
        "displays": displays,
        "reference": reference_display(displays, vd) if vd else None,
        "virtual_side": side,
        "virtual_side_exact": side_exact,
        "virtual_side_label": SIDE_LABELS.get(side, "未知"),
        "modes": available_modes(vd["device"]) if vd else [],
        "topology": current_topology(),
        "topology_labels": {k: v[1] for k, v in TOPOLOGIES.items()},
        "topology_valid": {k: topology_valid(k) for k in TOPOLOGIES},
        "scaling": {d["device"]: get_scaling(d["device"])
                    for d in displays if d["attached"]},
        "admin": is_admin(),
    }
