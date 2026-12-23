"""Is PiTrac's own setup Wi-Fi in the air near this computer?

An enclosure that cannot join the home Wi-Fi puts up its own, and is then on,
well, and unreachable: from here it looks exactly like one that is switched
off. Asking the radio for that one name tells the two apart.

A hint and nothing more. Any failure, and any platform not covered, answers
``None``, and the app says what it always did.
"""

import subprocess
import sys
from typing import Optional


def network_in_range(name: str) -> Optional[bool]:
    """Whether a Wi-Fi network called ``name`` can be seen, or ``None``.

    Can take several seconds, so never call it from anything that is waiting.
    """

    try:
        if sys.platform == "darwin":
            return _on_macos(name)
        if sys.platform == "win32":
            return _on_windows(name)
    except Exception:
        pass
    return None


def _on_macos(name: str) -> Optional[bool]:
    # Asking for one network by name. Listing them all gives no names without
    # Location permission, and this is not worth asking anybody for that.
    import ctypes
    import ctypes.util

    objc = ctypes.CDLL(ctypes.util.find_library("objc"))
    ctypes.CDLL("/System/Library/Frameworks/CoreWLAN.framework/CoreWLAN")
    pointer = ctypes.c_void_p
    objc.objc_getClass.restype = objc.sel_registerName.restype = pointer
    objc.objc_getClass.argtypes = objc.sel_registerName.argtypes = [ctypes.c_char_p]
    address = ctypes.cast(objc.objc_msgSend, pointer).value

    def send(target, selector, *arguments, takes=(), gives=pointer):
        call = ctypes.CFUNCTYPE(gives, pointer, pointer, *takes)(address)
        return call(target, objc.sel_registerName(selector), *arguments)

    pool = send(send(objc.objc_getClass(b"NSAutoreleasePool"), b"alloc"), b"init")
    try:
        client = send(objc.objc_getClass(b"CWWiFiClient"), b"sharedWiFiClient")
        radio = send(client, b"interface")
        wanted = send(objc.objc_getClass(b"NSString"), b"stringWithUTF8String:",
                      name.encode("utf-8"), takes=(ctypes.c_char_p,))
        if not radio or not wanted:
            return None
        error = pointer()
        found = send(radio, b"scanForNetworksWithName:error:", wanted, ctypes.byref(error),
                     takes=(pointer, pointer))
        if not found:
            return None  # switched off, or busy with a scan of its own
        return send(found, b"count", gives=ctypes.c_ulong) > 0
    finally:
        send(pool, b"drain")


def _on_windows(name: str) -> Optional[bool]:
    result = subprocess.run(
        ["netsh", "wlan", "show", "networks"], capture_output=True, timeout=15,
        encoding="utf-8", errors="replace", creationflags=0x08000000,  # no console window
    )
    return None if result.returncode else _listed_by_netsh(result.stdout, name)


def _listed_by_netsh(text: str, name: str) -> bool:
    return any(
        line.strip().startswith("SSID ") and line.partition(":")[2].strip() == name
        for line in text.splitlines()
    )
