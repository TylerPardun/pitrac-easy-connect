"""The real Raspberry Pi backend, built on nmcli, busctl, systemd and vcgencmd.

Two rules shape this file.

First, **netplan owns the profiles that shipped with the image.** On the target
Pi, ``/etc/NetworkManager/system-connections/`` is empty and the active Wi-Fi
profile is rendered by netplan at boot. Easy Connect therefore creates only its
own profiles, all prefixed with ``easyconnect-``, and never edits, deletes, or
re-renders a netplan profile. It may deactivate one while the setup hotspot runs
and bring it back afterwards.

Second, **no shell.** Every command is an argument list. SSIDs and passwords
routinely contain spaces, quotes, and non-ASCII characters, and they arrive from
a web form.
"""

import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from ..common.discovery import SERVICE_TYPE
from .backend import (
    ActiveConnection,
    BackendError,
    CameraInfo,
    PiBackend,
    ServiceStatus,
    SystemFacts,
    WifiNetwork,
    classify_security,
)

PROFILE_PREFIX = "easyconnect-"
#: On a profile that has not proved itself. See ``adopt``.
PROVISIONAL_SUFFIX = "-new"
#: On the second of two networks that share a name.
OTHER_SUFFIX = "-other"
HOTSPOT_PROFILE = PROFILE_PREFIX + "setup"
WIFI_DEVICE = "wlan0"
AVAHI_SERVICE_FILE = Path("/etc/avahi/services/pitrac-easy-connect.service")


#: Directories to search in addition to PATH. Tools like ``iw`` and
#: ``raspi-config`` live in sbin, which is not on an ordinary user's PATH and is
#: not guaranteed to be on a systemd unit's either. Missing one of these makes a
#: check silently report "not available" on a Pi where it is perfectly present.
_EXTRA_TOOL_DIRS = ("/usr/sbin", "/sbin", "/usr/local/sbin", "/usr/bin", "/bin")


def find_tool(name: str) -> Optional[str]:
    found = shutil.which(name)
    if found:
        return found
    for directory in _EXTRA_TOOL_DIRS:
        candidate = Path(directory) / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def _run(
    command: Sequence[str], timeout: float = 30.0, check: bool = True
) -> subprocess.CompletedProcess:
    try:
        completed = subprocess.run(
            list(command),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise BackendError("{} is not installed".format(command[0])) from exc
    except subprocess.TimeoutExpired as exc:
        raise BackendError("{} did not finish in {:.0f}s".format(command[0], timeout)) from exc
    if check and completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip().splitlines()
        raise BackendError(
            "{} failed: {}".format(" ".join(command[:3]), detail[-1] if detail else "no output")
        )
    return completed


def split_terse(line: str) -> List[str]:
    r"""Split one ``nmcli -t`` record.

    nmcli separates fields with ``:`` and escapes a literal colon or backslash
    inside a field as ``\:`` and ``\\``. Wi-Fi names legitimately contain
    colons, so a plain ``line.split(":")`` corrupts them.
    """

    fields: List[str] = []
    current: List[str] = []
    escaped = False
    for character in line:
        if escaped:
            current.append(character)
            escaped = False
        elif character == "\\":
            escaped = True
        elif character == ":":
            fields.append("".join(current))
            current = []
        else:
            current.append(character)
    fields.append("".join(current))
    return fields


def is_wpa3_only(nmcli_security: str) -> bool:
    modes = set((nmcli_security or "").upper().split())
    return "WPA3" in modes and not modes & {"WPA1", "WPA2", "WPA"}


def keyfile_escape(value: str) -> str:
    """Write a value the way a NetworkManager keyfile reads it back.

    Keyfiles give a backslash a meaning and drop leading spaces, and both are
    ordinary characters in a passphrase. Unescaped, such a password was saved
    as a different one and refused by a router it was right for.
    """

    escaped = value.replace("\\", "\\\\")
    spaces = len(escaped) - len(escaped.lstrip(" "))
    return "\\s" * spaces + escaped[spaces:]


def adopted_name(main: str, saved, replacing: str, keep: str) -> str:
    """Which of a network name's two places a proved profile goes into."""

    other = main + OTHER_SUFFIX
    if replacing in (main, other):
        return replacing
    for name in (main, other):
        if name not in saved:
            return name
    return other if keep == main else main


class NmcliBackend(PiBackend):
    def __init__(self, device: str = WIFI_DEVICE, sudo: bool = False):
        self.device = device
        self._sudo = sudo
        #: Short-lived answers to questions the service asks many times a
        #: second; see _remember and the wrappers at the end of this module.
        self._cache: Dict[str, tuple] = {}
        self._cache_lock = threading.Lock()

    def _remember(self, key: str, seconds: float, compute):
        now = time.monotonic()
        with self._cache_lock:
            hit = self._cache.get(key)
            if hit is not None and now - hit[0] < seconds:
                return hit[1]
        value = compute()
        with self._cache_lock:
            self._cache[key] = (time.monotonic(), value)
        return value

    def _forget(self, *keys: str) -> None:
        with self._cache_lock:
            for key in keys or list(self._cache):
                self._cache.pop(key, None)

    def _nmcli(self, *args: str, timeout: float = 30.0, check: bool = True):
        command = ["nmcli", *args]
        if self._sudo:
            command = ["sudo", "-n", *command]
        return _run(command, timeout=timeout, check=check)

    # --- Wireless ---------------------------------------------------------

    def wifi_country(self) -> str:
        iw = find_tool("iw")
        if iw is None:
            return ""
        result = _run([iw, "reg", "get"], timeout=5, check=False)
        match = re.search(r"country\s+([A-Z]{2})", result.stdout or "")
        if match and match.group(1) != "00":
            return match.group(1)
        return ""

    def set_wifi_country(self, country: str) -> None:
        code = str(country).strip().upper()
        if not re.fullmatch(r"[A-Z]{2}", code):
            raise BackendError("A country is written as two letters, such as US")
        # raspi-config persists the regulatory domain across reboots, which a
        # bare "iw reg set" does not. Fall back to iw when it is absent.
        raspi_config = find_tool("raspi-config")
        iw = find_tool("iw")
        if raspi_config:
            _run([raspi_config, "nonint", "do_wifi_country", code], timeout=30)
        elif iw:
            _run([iw, "reg", "set", code], timeout=10)
        else:
            raise BackendError("This system has no way to set the wireless country")

    def scan(self, rescan: bool = True) -> List[WifiNetwork]:
        result = self._nmcli(
            "-t",
            "-f",
            "SSID,SIGNAL,SECURITY,IN-USE,FREQ",
            "dev",
            "wifi",
            "list",
            "--rescan",
            "yes" if rescan else "no",
            timeout=45,
        )
        strongest: Dict[str, WifiNetwork] = {}
        for line in result.stdout.splitlines():
            if not line.strip():
                continue
            fields = split_terse(line)
            if len(fields) < 5:
                continue
            ssid = fields[0]
            if not ssid:
                continue  # a hidden network; it has to be typed in by name
            try:
                signal = int(fields[1])
            except ValueError:
                signal = 0
            frequency = 0
            match = re.search(r"(\d+)", fields[4])
            if match:
                frequency = int(match.group(1))
            network = WifiNetwork(
                ssid=ssid,
                signal=signal,
                security=classify_security(fields[2]),
                in_use=fields[3].strip() == "*",
                frequency_mhz=frequency,
                wpa3_only=is_wpa3_only(fields[2]),
            )
            # A router broadcasting on both bands appears twice. Show the
            # strongest, and keep the in-use flag from whichever entry has it.
            existing = strongest.get(ssid)
            if existing is None or network.signal > existing.signal:
                strongest[ssid] = network
            if existing is not None and existing.in_use and not strongest[ssid].in_use:
                strongest[ssid] = WifiNetwork(
                    strongest[ssid].ssid,
                    strongest[ssid].signal,
                    strongest[ssid].security,
                    True,
                    strongest[ssid].frequency_mhz,
                    wpa3_only=strongest[ssid].wpa3_only,
                )
        return sorted(strongest.values(), key=lambda item: item.signal, reverse=True)

    def active_connection(self) -> Optional[ActiveConnection]:
        result = self._nmcli(
            "-t", "-f", "NAME,TYPE,DEVICE", "con", "show", "--active", timeout=15
        )
        profile = ""
        for line in result.stdout.splitlines():
            fields = split_terse(line)
            if len(fields) >= 3 and fields[1] == "802-11-wireless" and fields[2] == self.device:
                profile = fields[0]
                break
        if not profile:
            return None

        details = self._nmcli(
            "-t",
            "-f",
            "IP4.ADDRESS,IP4.GATEWAY,GENERAL.CONNECTION",
            "dev",
            "show",
            self.device,
            timeout=15,
            check=False,
        )
        address = ""
        gateway = ""
        for line in details.stdout.splitlines():
            fields = split_terse(line)
            if len(fields) < 2:
                continue
            if fields[0].startswith("IP4.ADDRESS") and not address:
                address = fields[1]
            elif fields[0] == "IP4.GATEWAY":
                gateway = fields[1] if fields[1] != "--" else ""

        ssid = self._profile_ssid(profile)
        return ActiveConnection(
            profile=profile,
            ssid=ssid,
            ipv4=address,
            gateway=gateway,
            device=self.device,
            is_hotspot=profile == HOTSPOT_PROFILE,
        )

    def _profile_ssid(self, profile: str) -> str:
        result = self._nmcli(
            "-t", "-f", "802-11-wireless.ssid", "con", "show", profile, timeout=15, check=False
        )
        for line in result.stdout.splitlines():
            fields = split_terse(line)
            if len(fields) >= 2 and fields[0] == "802-11-wireless.ssid":
                return fields[1]
        return ""

    def saved_profiles(self) -> List[str]:
        result = self._nmcli("-t", "-f", "NAME", "con", "show", timeout=15)
        return [
            name
            for name in (split_terse(line)[0] for line in result.stdout.splitlines() if line.strip())
            if name.startswith(PROFILE_PREFIX) and name != HOTSPOT_PROFILE
        ]

    def all_wifi_profiles(self) -> List[str]:
        result = self._nmcli("-t", "-f", "NAME,TYPE", "con", "show", timeout=15)
        found: List[str] = []
        for line in result.stdout.splitlines():
            fields = split_terse(line)
            if len(fields) >= 2 and fields[1] == "802-11-wireless" and fields[0] != HOTSPOT_PROFILE:
                found.append(fields[0])
        return found

    def known_ssids(self) -> List[str]:
        result = self._nmcli("-t", "-f", "NAME,TYPE", "con", "show", timeout=15)
        found: List[str] = []
        for line in result.stdout.splitlines():
            fields = split_terse(line)
            if len(fields) < 2 or fields[1] != "802-11-wireless":
                continue
            name = fields[0]
            if name == HOTSPOT_PROFILE:
                continue
            try:
                # -g still escapes colons and backslashes, so a saved
                # "Bob:s Wi-Fi" came back as "Bob\:s Wi-Fi" and never matched
                # the scanned name, which meant it was never shown as known.
                raw = self._nmcli(
                    "-g", "802-11-wireless.ssid", "con", "show", name, timeout=10
                ).stdout.strip()
                ssid = split_terse(raw)[0] if raw else ""
            except Exception:
                # One unreadable profile must not cost the whole list.
                continue
            if ssid:
                found.append(ssid)
        return found

    def profile_name_for(self, ssid: str) -> str:
        """A profile name that is readable, safe, and unique to this SSID.

        The readable part strips anything awkward in a filename or on a command
        line, which means "Home WiFi" and "Home_WiFi" reduce to the same thing,
        as do two networks whose names differ only outside ASCII. Those would
        have shared one profile and overwritten each other's password. The
        suffix is a short digest of the original name, so distinct networks
        always get distinct profiles.
        """

        import hashlib

        slug = re.sub(r"[^A-Za-z0-9._-]", "_", ssid)[:40] or "network"
        digest = hashlib.sha256(ssid.encode("utf-8")).hexdigest()[:8]
        return "{}{}-{}".format(PROFILE_PREFIX, slug, digest)

    def connect(
        self,
        ssid: str,
        password: Optional[str],
        hidden: bool = False,
        timeout: float = 45.0,
        wpa3_only: bool = False,
    ) -> ActiveConnection:
        if not ssid:
            raise BackendError("A network name is required")
        # Beside whatever is saved, never over it. Deleting the old profile
        # first meant one mistyped password threw away the one that worked.
        profile = self.profile_name_for(ssid) + PROVISIONAL_SUFFIX
        self._nmcli("con", "delete", profile, timeout=15, check=False)

        add = [
            "con", "add",
            "type", "wifi",
            "con-name", profile,
            "ifname", self.device,
            "ssid", ssid,
            # Not yet. If the power goes now, the next boot must not come back
            # on a network nobody has been able to reach it on.
            "connection.autoconnect", "no",
            # A residence network should win over the setup hotspot, which is
            # only ever brought up deliberately.
            "connection.autoconnect-priority", "10",
        ]
        if hidden:
            add += ["802-11-wireless.hidden", "yes"]
        if password:
            # Note what is *not* here: the passphrase. Everything nmcli is
            # given lands in the process list, readable by anyone who can see
            # /proc. The key management is declared now and the secret is put
            # straight into the profile's own file below, which NetworkManager
            # creates as root-only.
            add += ["wifi-sec.key-mgmt", "sae" if wpa3_only else "wpa-psk"]
        self._nmcli(*add, timeout=20)
        try:
            if password:
                self._store_passphrase(profile, password)
            self._nmcli("con", "up", profile, timeout=timeout)
        except BackendError:
            self._nmcli("con", "delete", profile, timeout=15, check=False)
            raise

        connection = self._wait_for_address(profile, timeout=timeout)
        if connection is None:
            self._nmcli("con", "down", profile, timeout=15, check=False)
            self._nmcli("con", "delete", profile, timeout=15, check=False)
            raise BackendError("no address was assigned")
        return connection

    def adopt(self, ssid: str, replacing: str = "", keep: str = "") -> str:
        main = self.profile_name_for(ssid)
        provisional = main + PROVISIONAL_SUFFIX
        saved = set(self.saved_profiles())
        if provisional not in saved:
            # Already done, by an attempt that was interrupted afterwards.
            return main if main in saved else replacing or main
        target = adopted_name(main, saved, replacing, keep)
        # Reconnecting by itself comes first: from here on, whatever happens,
        # a network that has been proved is one the enclosure returns to.
        self._nmcli("con", "modify", provisional, "connection.autoconnect", "yes", timeout=15)
        if target in saved:
            self._nmcli("con", "delete", target, timeout=15, check=False)
        self._nmcli("con", "modify", provisional, "connection.id", target, timeout=15)
        return target

    def discard(self, ssid: str) -> None:
        self._nmcli(
            "con", "delete", self.profile_name_for(ssid) + PROVISIONAL_SUFFIX,
            timeout=15, check=False,
        )

    def ssid_of(self, profile: str) -> str:
        return self._profile_ssid(profile)

    def saved_credentials(self, profile: str) -> Optional[Dict[str, object]]:
        security = "802-11-wireless-security."
        try:
            # One field to a line and nothing escaped, so a password is read
            # exactly as it is. It comes back over a pipe: only what nmcli is
            # *given* can be read by anyone else.
            result = self._nmcli(
                "-e", "no", "-m", "multiline", "-t", "-s",
                "-f", ",".join([
                    "802-11-wireless.ssid", "802-11-wireless.hidden", "802-11-wireless.mode",
                    security + "key-mgmt", security + "psk",
                ]),
                "con", "show", profile, timeout=15,
            )
        except BackendError:
            return None
        values: Dict[str, str] = {}
        for line in (result.stdout or "").splitlines():
            name, _, value = line.partition(":")
            values[name] = value
        ssid = values.get("802-11-wireless.ssid", "")
        management = values.get(security + "key-mgmt", "")
        password = values.get(security + "psk", "")
        if not ssid or values.get("802-11-wireless.mode") == "ap":
            return None
        if management not in ("", "wpa-psk", "sae") or bool(management) != bool(password):
            return None
        return {
            "ssid": ssid, "password": password,
            "hidden": values.get("802-11-wireless.hidden") == "yes",
            "wpa3": management == "sae",
        }

    def flush(self) -> None:
        # NetworkManager and netplan write their files without waiting for the
        # card. Power lost in the next half minute left them empty, and an
        # enclosure that had been online for months with no Wi-Fi at all.
        os.sync()

    def hotspot_clients(self) -> Optional[int]:
        iw = find_tool("iw")
        if iw is None:
            return None
        result = _run([iw, "dev", self.device, "station", "dump"], timeout=5, check=False)
        if result.returncode != 0:
            return None
        return len(re.findall(r"^Station ", result.stdout or "", re.M))

    def _store_passphrase(self, profile: str, password: str) -> None:
        """Put the passphrase in the profile rather than on a command line.

        NetworkManager keeps each profile in a file owned by root and readable
        only by root, which is a better place for a Wi-Fi passphrase than an
        argument list every local account can read out of /proc.

        Only ever this program's own profiles: the file is the one nmcli just
        created for the profile named here. Netplan's profiles are never
        touched.
        """

        path = self._profile_file(profile)
        if path is None:
            # No file to write. Connecting matters more than the exposure, so
            # fall back to the way that always works.
            self._nmcli("con", "modify", profile, "wifi-sec.psk", password, timeout=15)
            return
        try:
            self._write_passphrase(path, password)
            self._nmcli("con", "load", str(path), timeout=15)
        except (OSError, BackendError):
            self._nmcli("con", "modify", profile, "wifi-sec.psk", password, timeout=15)

    def _profile_file(self, profile: str) -> Optional[Path]:
        """Where NetworkManager keeps the named profile, if it says."""

        try:
            result = self._nmcli("-t", "-f", "NAME,FILENAME", "con", "show", timeout=15)
        except BackendError:
            return None
        for line in (result.stdout or "").splitlines():
            fields = split_terse(line)
            if len(fields) >= 2 and fields[0] == profile and fields[1]:
                path = Path(fields[1])
                return path if path.exists() else None
        return None

    @staticmethod
    def _write_passphrase(path: Path, password: str) -> None:
        """Set ``psk`` in a keyfile, replacing any that is already there."""

        text = path.read_text(encoding="utf-8")
        lines = [line for line in text.splitlines() if not line.startswith("psk=")]
        if "[wifi-security]" in lines:
            at = lines.index("[wifi-security]") + 1
        else:
            lines.append("[wifi-security]")
            at = len(lines)
        lines.insert(at, "psk={}".format(keyfile_escape(password)))
        payload = ("\n".join(lines) + "\n").encode("utf-8")

        # Written beside the original so the replace is atomic, and never
        # readable by anyone else even for the instant it exists.
        handle, temporary = tempfile.mkstemp(dir=str(path.parent))
        try:
            os.write(handle, payload)
            os.close(handle)
            handle = None
            os.chmod(temporary, 0o600)
            os.replace(temporary, path)
        finally:
            if handle is not None:
                os.close(handle)
            if os.path.exists(temporary):
                os.unlink(temporary)

    def _wait_for_address(self, profile: str, timeout: float) -> Optional[ActiveConnection]:
        deadline = time.monotonic() + min(timeout, 30.0)
        while time.monotonic() < deadline:
            connection = self.active_connection()
            if connection and connection.profile == profile and connection.ipv4:
                return connection
            time.sleep(1.0)
        return None

    def activate_profile(self, profile: str, timeout: float = 45.0) -> ActiveConnection:
        self._nmcli("con", "up", profile, timeout=timeout)
        connection = self.active_connection()
        if connection is None:
            raise BackendError("{} did not come up".format(profile))
        return connection

    def forget_profile(self, profile: str) -> None:
        if not profile.startswith(PROFILE_PREFIX):
            # Refusing here is the guard that keeps a "reset network" action
            # from deleting the netplan profile the image shipped with.
            raise BackendError("Easy-Connect only removes profiles it created")
        self._nmcli("con", "delete", profile, timeout=15)

    def start_hotspot(self, ssid: str, password: str, timeout: float = 30.0) -> ActiveConnection:
        if len(password) < 8:
            raise BackendError("A hotspot password must be at least 8 characters")
        self._nmcli("con", "delete", HOTSPOT_PROFILE, timeout=15, check=False)
        self._nmcli(
            "con", "add",
            "type", "wifi",
            "con-name", HOTSPOT_PROFILE,
            "ifname", self.device,
            "ssid", ssid,
            "connection.autoconnect", "no",
            "802-11-wireless.mode", "ap",
            # 2.4 GHz reaches further and every PC and phone supports it. The
            # setup network only carries a web form.
            "802-11-wireless.band", "bg",
            "ipv4.method", "shared",
            "ipv6.method", "ignore",
            "wifi-sec.key-mgmt", "wpa-psk",
            "wifi-sec.proto", "rsn",
            "wifi-sec.pairwise", "ccmp",
            "wifi-sec.group", "ccmp",
            "wifi-sec.psk", password,
            timeout=20,
        )
        self._nmcli("con", "up", HOTSPOT_PROFILE, timeout=timeout)
        connection = self.active_connection()
        if connection is None:
            raise BackendError("the setup hotspot did not start")
        return connection

    def stop_hotspot(self) -> None:
        self._nmcli("con", "down", HOTSPOT_PROFILE, timeout=20, check=False)

    # --- NetworkManager checkpoints --------------------------------------

    def create_checkpoint(self, rollback_seconds: int) -> Optional[str]:
        if find_tool("busctl") is None:
            return None
        # An empty device array means "every device". Flag 0x1 asks
        # NetworkManager to destroy the checkpoint automatically once it rolls
        # back, so a crashed Easy Connect still leaves a clean system.
        result = _run(
            [
                find_tool("busctl") or "busctl", "call",
                "org.freedesktop.NetworkManager",
                "/org/freedesktop/NetworkManager",
                "org.freedesktop.NetworkManager",
                "CheckpointCreate", "aouu", "0", str(int(rollback_seconds)), "1",
            ],
            timeout=15,
            check=False,
        )
        if result.returncode != 0:
            return None
        match = re.search(r'"(/org/freedesktop/NetworkManager/Checkpoint/\d+)"', result.stdout)
        return match.group(1) if match else None

    def rollback_checkpoint(self, token: str) -> None:
        _run(
            [
                find_tool("busctl") or "busctl", "call",
                "org.freedesktop.NetworkManager",
                "/org/freedesktop/NetworkManager",
                "org.freedesktop.NetworkManager",
                "CheckpointRollback", "o", token,
            ],
            timeout=60,
            check=False,
        )

    def destroy_checkpoint(self, token: str) -> None:
        _run(
            [
                find_tool("busctl") or "busctl", "call",
                "org.freedesktop.NetworkManager",
                "/org/freedesktop/NetworkManager",
                "org.freedesktop.NetworkManager",
                "CheckpointDestroy", "o", token,
            ],
            timeout=15,
            check=False,
        )

    def can_reach_gateway(self) -> Optional[bool]:
        connection = self.active_connection()
        gateway = connection.gateway if connection else ""
        if not gateway:
            return None
        # A refused or reset connection still proves the router answered, which
        # is the only thing being asked here.
        import socket

        try:
            with socket.create_connection((gateway, 80), timeout=2.0):
                return True
        except (ConnectionRefusedError, ConnectionResetError):
            return True
        except OSError:
            return False

    # --- The rest of the machine -----------------------------------------

    def board_serial(self) -> str:
        serial = _read_text("/proc/device-tree/serial-number").replace("\x00", "").strip()
        # All zeros is what a board with no serial says.
        return serial if serial.strip("0") else ""

    def system_facts(self) -> SystemFacts:
        model = _read_text("/proc/device-tree/model").replace("\x00", "").strip()
        os_name = ""
        for line in _read_text("/etc/os-release").splitlines():
            if line.startswith("PRETTY_NAME="):
                os_name = line.split("=", 1)[1].strip().strip('"')
                break

        temperature = None
        raw_temperature = _read_text("/sys/class/thermal/thermal_zone0/temp").strip()
        if raw_temperature.isdigit():
            temperature = int(raw_temperature) / 1000.0

        throttled = None
        vcgencmd = find_tool("vcgencmd")
        if vcgencmd:
            result = _run([vcgencmd, "get_throttled"], timeout=5, check=False)
            match = re.search(r"0x([0-9a-fA-F]+)", result.stdout or "")
            if match:
                throttled = int(match.group(1), 16)

        try:
            usage = shutil.disk_usage("/")
            free_bytes, total_bytes = usage.free, usage.total
        except OSError:
            free_bytes = total_bytes = 0

        uptime = 0.0
        raw_uptime = _read_text("/proc/uptime").split()
        if raw_uptime:
            try:
                uptime = float(raw_uptime[0])
            except ValueError:
                pass

        synchronized = True
        if find_tool("timedatectl"):
            result = _run(["timedatectl", "show", "-p", "NTPSynchronized"], timeout=5, check=False)
            synchronized = "yes" in (result.stdout or "").lower()

        return SystemFacts(
            model=model,
            os_name=os_name,
            architecture=os.uname().machine,
            kernel=os.uname().release,
            temperature_c=temperature,
            throttled_flags=throttled,
            free_bytes=free_bytes,
            total_bytes=total_bytes,
            uptime_seconds=uptime,
            clock_synchronized=synchronized,
        )

    def cameras(self) -> List[CameraInfo]:
        rpicam = find_tool("rpicam-hello")
        if rpicam is None:
            return []
        result = _run([rpicam, "--list-cameras"], timeout=20, check=False)
        cameras: List[CameraInfo] = []
        for line in (result.stdout or "").splitlines():
            match = re.match(r"\s*(\d+)\s*:\s*(\S+)", line)
            if match:
                cameras.append(CameraInfo(index=int(match.group(1)), model=match.group(2)))
        return cameras

    #: Reading the kernel log on every self-test is wasteful; a missing camera
    #: does not change its story in half a minute.
    CAMERA_EVIDENCE_SECONDS = 30.0

    def camera_evidence(self, listed: int, required: int):
        from . import camera_diagnosis

        cached = getattr(self, "_camera_evidence", None)
        if cached and cached[0] == (listed, required) and time.monotonic() - cached[1] < self.CAMERA_EVIDENCE_SECONDS:
            return cached[2]

        def run(command, timeout):
            done = _run(command, timeout=timeout, check=False)
            return done.returncode, done.stdout or "", done.stderr or ""

        evidence = camera_diagnosis.gather(run, find_tool, listed=listed, required=required)
        self._camera_evidence = ((listed, required), time.monotonic(), evidence)
        return evidence

    def service_status(self, name: str) -> ServiceStatus:
        present = _run(
            ["systemctl", "list-unit-files", name], timeout=10, check=False
        ).stdout.count(name) > 0
        state = _run(["systemctl", "is-active", name], timeout=10, check=False).stdout.strip()
        return ServiceStatus(name=name, present=present, active=state == "active", detail=state)

    def restart_service(self, name: str, wait: bool = True) -> None:
        # --no-block when a service restarts itself: waiting means waiting for
        # its own shutdown, which ends the systemctl it is waiting on too, and
        # that looked like a failed restart -- the updater then undid every
        # update on a real enclosure the moment it restarted into it.
        command = ["systemctl", "restart", name] if wait else [
            "systemctl", "restart", "--no-block", name]
        if self._sudo:
            command = ["sudo", "-n", *command]
        _run(command, timeout=60)

    def process_running(self, pattern: str) -> bool:
        return _run(["pgrep", "-f", pattern], timeout=10, check=False).returncode == 0

    def hostname(self) -> str:
        return _run(["hostnamectl", "--static"], timeout=10, check=False).stdout.strip()

    def set_hostname(self, hostname: str) -> None:
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", hostname):
            raise BackendError("That hostname is not valid")
        command = ["hostnamectl", "set-hostname", hostname]
        if self._sudo:
            command = ["sudo", "-n", *command]
        _run(command, timeout=20)

    def publish_mdns_service(self, name: str, port: int, records: Dict[str, str]) -> None:
        """Advertise over mDNS by writing a static avahi service file.

        The target Pi runs avahi-daemon but does not have ``avahi-publish``
        installed. A file in ``/etc/avahi/services`` is picked up by the daemon
        without any extra package, and it survives a restart of Easy Connect.
        """

        entries = "".join(
            "\n      <txt-record>{}={}</txt-record>".format(_xml(key), _xml(value))
            for key, value in sorted(records.items())
        )
        document = (
            '<?xml version="1.0" standalone="no"?>\n'
            '<!DOCTYPE service-group SYSTEM "avahi-service.dtd">\n'
            "<service-group>\n"
            "  <name replace-wildcards=\"no\">{name}</name>\n"
            "  <service>\n"
            "    <type>{service_type}</type>\n"
            "    <port>{port}</port>{records}\n"
            "  </service>\n"
            "</service-group>\n"
        ).format(
            name=_xml(name), service_type=SERVICE_TYPE, port=int(port), records=entries
        )
        try:
            AVAHI_SERVICE_FILE.parent.mkdir(parents=True, exist_ok=True)
            AVAHI_SERVICE_FILE.write_text(document, encoding="utf-8")
        except OSError as exc:
            raise BackendError("could not publish the mDNS service: {}".format(exc)) from exc

    def shutdown(self) -> None:
        command = ["systemctl", "poweroff"]
        if self._sudo:
            command = ["sudo", "-n", *command]
        _run(command, timeout=20, check=False)

    def reboot(self) -> None:
        command = ["systemctl", "reboot"]
        if self._sudo:
            command = ["sudo", "-n", *command]
        _run(command, timeout=20, check=False)


def _read_text(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _xml(value: str) -> str:
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


# --- Asking the system less often ------------------------------------------
#
# The service refreshes every few seconds, and a refresh asked NetworkManager
# about the active connection around fifteen times, ran vcgencmd and
# timedatectl five times each, and opened the camera stack with rpicam-hello
# -- which can contend with PiTrac for the cameras it is measuring with.
# Answers that cannot change without this service changing them, or that do
# not change in seconds, are now kept briefly; anything that changes the
# network forgets them at once.

#: Network answers: long enough to cover one refresh, short enough that a
#: change made by somebody else is seen within a poll.
NETWORK_SECONDS = 3.0
#: Throttling, voltage and clock sync.
FACTS_SECONDS = 5.0
#: Camera detection, by what was found last time.
CAMERAS_MISSING_SECONDS = 20.0
CAMERAS_FOUND_SECONDS = 60.0
#: While PiTrac is measuring, asking would mean opening cameras it is using.
CAMERAS_IN_USE_SECONDS = 300.0
PITRAC_PROCESS = "pitrac_lm"


def _remembered(name: str, seconds: float):
    compute = getattr(NmcliBackend, name)

    def remembered(self, *args, **kwargs):
        if args or kwargs:
            return compute(self, *args, **kwargs)
        value = self._remember(name, seconds, lambda: compute(self))
        return list(value) if isinstance(value, list) else value

    remembered.__name__ = name
    remembered.__doc__ = compute.__doc__
    return remembered


def _forgetting(name: str):
    change = getattr(NmcliBackend, name)

    def forgetting(self, *args, **kwargs):
        self._forget()
        try:
            return change(self, *args, **kwargs)
        finally:
            self._forget()

    forgetting.__name__ = name
    forgetting.__doc__ = change.__doc__
    return forgetting


_cameras_uncached = NmcliBackend.cameras


def _cameras(self):
    now = time.monotonic()
    with self._cache_lock:
        hit = self._cache.get("cameras")
    if hit is not None:
        age, found = now - hit[0], hit[1]
        fresh = CAMERAS_FOUND_SECONDS if len(found) >= 2 else CAMERAS_MISSING_SECONDS
        if age < fresh:
            return list(found)
        if found and age < CAMERAS_IN_USE_SECONDS and self.process_running(PITRAC_PROCESS):
            return list(found)
    found = _cameras_uncached(self)
    with self._cache_lock:
        self._cache["cameras"] = (time.monotonic(), found)
    return list(found)


for _name in ("active_connection", "saved_profiles", "all_wifi_profiles", "known_ssids"):
    setattr(NmcliBackend, _name, _remembered(_name, NETWORK_SECONDS))
NmcliBackend.system_facts = _remembered("system_facts", FACTS_SECONDS)
NmcliBackend.cameras = _cameras
for _name in ("connect", "adopt", "discard", "activate_profile", "forget_profile",
              "start_hotspot", "stop_hotspot", "set_wifi_country", "create_checkpoint",
              "rollback_checkpoint", "destroy_checkpoint"):
    setattr(NmcliBackend, _name, _forgetting(_name))
