import ctypes
import json
import os
import re
import struct
import subprocess
import sys
import time

try:
    import hid
except ImportError:  # lets the GUI still open for editing without hidapi
    hid = None

VID = 0x0738
PID = 0x1112
USAGE_PAGE = 0x0009  # Button page

MODE_NAMES = {0x10: "red", 0x20: "blue", 0x40: "green"}
HEX_COLOR = re.compile(r"#[0-9A-Fa-f]{6}")
MODES = ["red", "blue", "green"]
BUTTONS = ["C1", "C2", "C3", "C4", "C5", "M1", "M2", "M3", "M4", "M5", "M6", "M7"]

# Actions are stored in actions.json next to this file.
# Edit them with macro_gui.py, or by hand. Each value can be:
#   - a program or shortcut path:      C:\Users\you\Desktop\app.lnk
#   - a quoted program plus arguments: "C:\...\brave.exe" --incognito "https://example.com"
#   - a website:                       https://www.youtube.com
#   - empty "" to do nothing
def app_dir():
    """Folder for actions.json and other settings: next to the .exe when built, else next to this file."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


CONFIG_PATH = os.path.join(app_dir(), "actions.json")

# Used to create actions.json the first time.
DEFAULT_ACTIONS = {
    "red": {
        "C1": r"C:\ProgramData\Microsoft\Windows\Start Menu\Programs\PuTTY (64-bit)\PuTTY.lnk",
        "C2": r'"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe" --incognito "https://example.com"',
        "M1": "https://www.youtube.com",
    },
    "blue": {},
    "green": {},
}


def complete_colors(colors):
    """Return {"red": "#RRGGBB" or None, ...}. None means "not set by this app"."""
    colors = colors if isinstance(colors, dict) else {}
    result = {}
    for mode in MODES:
        value = colors.get(mode)
        result[mode] = value.upper() if isinstance(value, str) and HEX_COLOR.fullmatch(value) else None
    return result


def complete_actions(actions):
    """Return a dict with every mode and button present (missing ones become ""),
    plus "colors" with the backlight colour of each mode (None when not set)."""
    result = {
        mode: {btn: str(actions.get(mode, {}).get(btn, "") or "") for btn in BUTTONS}
        for mode in MODES
    }
    result["colors"] = complete_colors(actions.get("colors"))
    return result


def load_actions():
    if not os.path.exists(CONFIG_PATH):
        actions = complete_actions(DEFAULT_ACTIONS)
        save_actions(actions)
        return actions
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return complete_actions(json.load(f))


def save_actions(actions):
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(complete_actions(actions), f, indent=2)
    os.replace(tmp, CONFIG_PATH)


def find_device():
    if hid is None:
        return None
    for d in hid.enumerate(VID, PID):
        if d["usage_page"] == USAGE_PAGE:
            return d
    return None


# ---------- backlight colour ----------
# The keyboard stores one colour per mode. The colour is set with a USB vendor
# control request (found by capturing the old Mad Catz software):
#   bRequest 0x91, wValue = mode (1 red, 2 blue, 3 green), wIndex 0x00B8, data R G B
#   bRequest 0x91, wValue 0x0051, wIndex 0x0070, no data     -> apply
# Each colour needs its own apply, with a short pause between transfers,
# otherwise the keyboard drops some of them.
# Windows only lets a driver send vendor requests. The Saitek driver SaiK1112.sys,
# which Windows still loads for this keyboard, passes them on through its
# device interface with IOCTL 0x222BCC; the input buffer is
# [bRequest][wValue LE][wIndex LE][data...].
SAITEK_INTERFACE = (0x1493BA78, 0x4807, 0x418C, (0xA8, 0xCA, 0xBA, 0xB2, 0xFE, 0x9E, 0xB2, 0x8A))
IOCTL_SAITEK_VENDOR_OUT = 0x222BCC
COLOR_REQUEST = 0x91
COLOR_INDEX = 0x00B8
APPLY_VALUE, APPLY_INDEX = 0x0051, 0x0070
MODE_NUMBERS = {"red": 1, "blue": 2, "green": 3}
COLOR_DELAY = 0.05  # seconds between transfers


class BacklightError(Exception):
    pass


def _saitek_interface_paths():
    """Device paths of the Saitek driver's interface, for this keyboard first."""
    from ctypes import wintypes

    class GUID(ctypes.Structure):
        _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                    ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]

    class SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("InterfaceClassGuid", GUID),
                    ("Flags", wintypes.DWORD), ("Reserved", ctypes.c_void_p)]

    d1, d2, d3, d4 = SAITEK_INTERFACE
    guid = GUID(d1, d2, d3, (ctypes.c_ubyte * 8)(*d4))
    setupapi = ctypes.WinDLL("setupapi", use_last_error=True)
    setupapi.SetupDiGetClassDevsW.restype = ctypes.c_void_p
    setupapi.SetupDiGetClassDevsW.argtypes = [ctypes.POINTER(GUID), wintypes.LPCWSTR,
                                              wintypes.HWND, wintypes.DWORD]
    setupapi.SetupDiEnumDeviceInterfaces.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(GUID),
                                                     wintypes.DWORD, ctypes.POINTER(SP_DEVICE_INTERFACE_DATA)]
    setupapi.SetupDiGetDeviceInterfaceDetailW.argtypes = [ctypes.c_void_p, ctypes.POINTER(SP_DEVICE_INTERFACE_DATA),
                                                          ctypes.c_void_p, wintypes.DWORD,
                                                          ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    setupapi.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]

    DIGCF_PRESENT, DIGCF_DEVICEINTERFACE = 0x2, 0x10
    info = setupapi.SetupDiGetClassDevsW(ctypes.byref(guid), None, None, DIGCF_PRESENT | DIGCF_DEVICEINTERFACE)
    if info in (None, ctypes.c_void_p(-1).value):
        raise BacklightError(f"Windows could not list devices ({ctypes.get_last_error()}).")
    paths = []
    try:
        index = 0
        while True:
            data = SP_DEVICE_INTERFACE_DATA()
            data.cbSize = ctypes.sizeof(data)
            if not setupapi.SetupDiEnumDeviceInterfaces(info, None, ctypes.byref(guid), index, ctypes.byref(data)):
                break
            size = wintypes.DWORD()
            setupapi.SetupDiGetDeviceInterfaceDetailW(info, ctypes.byref(data), None, 0, ctypes.byref(size), None)
            buf = ctypes.create_string_buffer(size.value)
            # cbSize of SP_DEVICE_INTERFACE_DETAIL_DATA_W: 8 on 64-bit Python, 6 on 32-bit
            struct.pack_into("<I", buf, 0, 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6)
            if setupapi.SetupDiGetDeviceInterfaceDetailW(info, ctypes.byref(data), buf, size, None, None):
                paths.append(ctypes.wstring_at(ctypes.addressof(buf) + 4))
            index += 1
    finally:
        setupapi.SetupDiDestroyDeviceInfoList(info)
    ours = f"pid_{PID:04x}"
    return sorted(paths, key=lambda p: ours not in p.lower())


def set_colors(colors):
    """Send backlight colours to the keyboard: {"red": "#RRGGBB", ...}.
    Only the modes given are changed. Raises BacklightError on failure."""
    if sys.platform != "win32":
        raise BacklightError("Setting the backlight colour only works on Windows.")
    jobs = []
    for mode, value in colors.items():
        if mode not in MODE_NUMBERS or not (isinstance(value, str) and HEX_COLOR.fullmatch(value)):
            raise BacklightError(f"Not a valid colour for {mode}: {value!r}")
        jobs.append((MODE_NUMBERS[mode], bytes.fromhex(value[1:])))
    if not jobs:
        return

    from ctypes import wintypes
    paths = _saitek_interface_paths()
    if not paths:
        raise BacklightError("The Mad Catz (Saitek) keyboard driver SaiK1112 was not found. "
                             "Is the keyboard plugged in? See the README, \"Backlight colours\".")
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = ctypes.c_void_p
    kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                     wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
    kernel32.DeviceIoControl.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                         ctypes.c_void_p, wintypes.DWORD,
                                         ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]

    GENERIC_READ_WRITE = 0x80000000 | 0x40000000
    SHARE_READ_WRITE = 0x1 | 0x2
    OPEN_EXISTING = 3
    handle = kernel32.CreateFileW(paths[0], GENERIC_READ_WRITE, SHARE_READ_WRITE, None, OPEN_EXISTING, 0, None)
    if handle in (None, ctypes.c_void_p(-1).value):
        raise BacklightError(f"Could not open the keyboard driver ({ctypes.WinError(ctypes.get_last_error())}).")

    def vendor_out(value, index, data=b""):
        packet = struct.pack("<BHH", COLOR_REQUEST, value, index) + data
        buf = ctypes.create_string_buffer(packet, len(packet))
        returned = wintypes.DWORD()
        if not kernel32.DeviceIoControl(handle, IOCTL_SAITEK_VENDOR_OUT, buf, len(packet),
                                        None, 0, ctypes.byref(returned), None):
            raise BacklightError(f"The keyboard did not accept the colour "
                                 f"({ctypes.WinError(ctypes.get_last_error())}).")
        time.sleep(COLOR_DELAY)

    try:
        for mode_number, rgb in jobs:
            vendor_out(mode_number, COLOR_INDEX, rgb)
            vendor_out(APPLY_VALUE, APPLY_INDEX)
    finally:
        kernel32.CloseHandle(handle)


def decode(data):
    a, b = data[0], data[1]
    mode = MODE_NAMES.get(b & 0xF0, f"unknown({b & 0xF0:02X})")
    pressed = set()
    for i in range(7):
        if a & (1 << i):
            pressed.add(f"M{i + 1}")
    if a & 0x80:
        pressed.add("C1")
    for i, name in enumerate(["C2", "C3", "C4", "C5"]):
        if b & (1 << i):
            pressed.add(name)
    return mode, pressed


def launch(target):
    target = target.strip()
    if not target:
        return
    # Wrap the target in quotes unless it already starts with one.
    # Entries with arguments, like "brave.exe" --incognito ..., are already quoted.
    if not target.startswith('"'):
        target = f'"{target}"'
    # "start" opens shortcuts, programs with arguments, and web addresses.
    # The "" after start is the window title it requires when the target is quoted.
    # CREATE_NO_WINDOW stops a cmd window flashing up when run from the GUI / .exe.
    subprocess.Popen(f'start "" {target}', shell=True,
                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def main():
    if hid is None:
        print("hidapi is not installed. Run: pip install hidapi")
        return
    info = find_device()
    if info is None:
        print("Button interface not found.")
        return

    actions = load_actions()
    mtime = os.path.getmtime(CONFIG_PATH)

    dev = hid.device()
    dev.open_path(info["path"])
    prev = set()
    print("Running. Press Ctrl+C to stop.")
    try:
        while True:
            data = dev.read(64, 100)
            if not data:
                continue
            # Pick up changes saved from the GUI without restarting.
            try:
                new_mtime = os.path.getmtime(CONFIG_PATH)
                if new_mtime != mtime:
                    actions, mtime = load_actions(), new_mtime
                    print("Reloaded actions.json")
            except (OSError, ValueError) as e:
                print("Could not reload actions.json:", e)
            mode, pressed = decode(data)
            # Act only on buttons that just went down, not on release
            for button in pressed - prev:
                target = actions.get(mode, {}).get(button, "")
                if target:
                    print(mode, button, "->", target)
                    launch(target)
            prev = pressed
    except KeyboardInterrupt:
        pass
    finally:
        dev.close()


if __name__ == "__main__":
    main()
