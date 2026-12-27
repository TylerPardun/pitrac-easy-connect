"""A fake Raspberry Pi, good enough to test every way Wi-Fi setup can go wrong.

The failures that matter most in this product are the ones that leave a
nontechnical user with an unreachable enclosure: a mistyped password, a router
that never hands out an address, a guest network that blocks the PC, and the
power being pulled in the middle of the change. Reproducing those on real
hardware is slow and unreliable, so they are modelled here instead and driven
from the tests.

This backend is also what lets the whole Pi service run on a Mac during
development.
"""

import copy
import threading
from dataclasses import dataclass, field, replace
from typing import Any, Dict, List, Optional

from .backend import (
    SECURITY_ENTERPRISE,
    SECURITY_OPEN,
    SECURITY_PERSONAL,
    ActiveConnection,
    BackendError,
    CameraInfo,
    PiBackend,
    ServiceStatus,
    SystemFacts,
    WifiNetwork,
)
from .nmcli_backend import HOTSPOT_PROFILE, PROFILE_PREFIX, PROVISIONAL_SUFFIX, adopted_name
from .pitrac_api import PitracRefused, PitracUnreachable


@dataclass
class FakeAccessPoint:
    """One network in the air around the fake enclosure."""

    ssid: str
    password: str = "correct-horse"
    security: str = SECURITY_PERSONAL
    signal: int = 70
    frequency_mhz: int = 2437
    hidden: bool = False
    #: The router associates the client but never completes DHCP.
    withhold_address: bool = False
    #: A guest network that blocks client-to-client traffic. The join succeeds;
    #: the Companion just never sees the enclosure.
    isolates_clients: bool = False
    #: A hotel-style network that wants a browser sign-in.
    captive_portal: bool = False


@dataclass
class SimulatedPi(PiBackend):
    simulated = True

    access_points: List[FakeAccessPoint] = field(default_factory=list)
    country: str = ""
    model: str = "Raspberry Pi 5 Model B Rev 1.1"
    architecture: str = "aarch64"
    os_name: str = "Debian GNU/Linux 13 (trixie)"
    camera_count: int = 2
    temperature_c: float = 44.0
    throttled_flags: int = 0
    free_bytes: int = 45 * 1024**3
    total_bytes: int = 58 * 1024**3
    clock_synchronized: bool = True
    services: Dict[str, bool] = field(default_factory=lambda: {"pitrac-web.service": True})
    running_processes: List[str] = field(default_factory=lambda: ["pitrac_lm"])
    host_name: str = "pitrac"
    serial: str = "10000000abcdef01"
    supports_checkpoints: bool = True
    scans_while_hotspot: bool = False
    #: Set by a test to make the next network operation raise, standing in for
    #: the power being removed part way through.
    fail_next_operation: Optional[str] = None

    def __post_init__(self) -> None:
        self._lock = threading.RLock()
        self._profiles: Dict[str, FakeAccessPoint] = {}
        #: The password each profile was saved with, which is not necessarily
        #: the one the router in range wants today.
        self._secrets: Dict[str, Optional[str]] = {}
        #: Devices on the setup hotspot, for the code that avoids taking it
        #: away from somebody.
        self.stations: Optional[int] = 0
        #: Networks the Pi already knew before Easy Connect existed — what
        #: netplan set up on a real machine. Easy Connect must never change
        #: these, but it does list them.
        self._preexisting_ssids: List[str] = []
        self._hotspot: Optional[ActiveConnection] = None
        self._active: Optional[ActiveConnection] = None
        self._checkpoints: Dict[str, Optional[ActiveConnection]] = {}
        self._checkpoint_counter = 0
        self.published_mdns: Optional[Dict[str, object]] = None
        self.shutdown_called = False
        self.reboot_called = False
        self.restarted_services: List[str] = []

    # --- helpers used by tests -------------------------------------------

    def add_network(self, *args, **kwargs) -> FakeAccessPoint:
        access_point = FakeAccessPoint(*args, **kwargs)
        self.access_points.append(access_point)
        return access_point

    def _find(self, ssid: str) -> Optional[FakeAccessPoint]:
        for access_point in self.access_points:
            if access_point.ssid == ssid:
                return access_point
        return None

    def _trip(self, operation: str) -> None:
        if self.fail_next_operation == operation:
            self.fail_next_operation = None
            raise BackendError("simulated interruption during {}".format(operation))

    # --- Wireless ---------------------------------------------------------

    def wifi_country(self) -> str:
        return self.country

    def set_wifi_country(self, country: str) -> None:
        code = str(country).strip().upper()
        if len(code) != 2 or not code.isalpha():
            raise BackendError("A country is written as two letters, such as US")
        self.country = code

    def scan(self, rescan: bool = True) -> List[WifiNetwork]:
        self._trip("scan")
        with self._lock:
            if self._hotspot is not None and not self.scans_while_hotspot:
                # The one radio is busy being an access point. This is what a
                # real Pi answers, and it is when somebody most wants a list.
                return []
            active_ssid = self._active.ssid if self._active else ""
            return sorted(
                (
                    WifiNetwork(
                        ssid=access_point.ssid,
                        signal=access_point.signal,
                        security=access_point.security,
                        in_use=access_point.ssid == active_ssid,
                        frequency_mhz=access_point.frequency_mhz,
                    )
                    for access_point in self.access_points
                    if not access_point.hidden
                ),
                key=lambda item: item.signal,
                reverse=True,
            )

    def active_connection(self) -> Optional[ActiveConnection]:
        with self._lock:
            return self._hotspot or self._active

    def saved_profiles(self) -> List[str]:
        with self._lock:
            return sorted(self._profiles)

    def all_wifi_profiles(self) -> List[str]:
        with self._lock:
            ours = [p for p in self._profiles if p != HOTSPOT_PROFILE]
        # Stand in for netplan's, which a real Pi has and we did not create.
        return sorted(ours) + ["netplan-wlan0-{}".format(s) for s in self._preexisting_ssids]

    def known_ssids(self) -> List[str]:
        with self._lock:
            return sorted(
                access_point.ssid
                for profile, access_point in self._profiles.items()
                if profile != HOTSPOT_PROFILE
            ) + sorted(self._preexisting_ssids)

    def profile_name_for(self, ssid: str) -> str:
        # Matches the real backend, including its collision-proof suffix, so a
        # test cannot pass on naming the real Pi would get wrong.
        from .nmcli_backend import NmcliBackend

        return NmcliBackend.profile_name_for(self, ssid)

    def _associate(self, profile: str, ssid: str, password: Optional[str]) -> ActiveConnection:
        access_point = self._find(ssid)
        # Trying at all takes the radio off whatever it was doing.
        with self._lock:
            self._hotspot = None
            self._active = None
        if access_point is None:
            raise BackendError("network not found")
        if access_point.security == SECURITY_ENTERPRISE:
            raise BackendError("802.1X networks are not supported")
        if access_point.security != SECURITY_OPEN and password != access_point.password:
            raise BackendError("Secrets were required, but not provided")
        if access_point.withhold_address:
            raise BackendError("no address was assigned")
        with self._lock:
            self._active = ActiveConnection(
                profile=profile,
                ssid=ssid,
                ipv4="10.0.0.201/24",
                gateway="10.0.0.1",
                is_hotspot=False,
            )
            return self._active

    def connect(
        self,
        ssid: str,
        password: Optional[str],
        hidden: bool = False,
        timeout: float = 45.0,
        wpa3_only: bool = False,
    ) -> ActiveConnection:
        self._trip("connect")
        profile = self.profile_name_for(ssid) + PROVISIONAL_SUFFIX
        connection = self._associate(profile, ssid, password)
        with self._lock:
            self._profiles[profile] = self._find(ssid)
            self._secrets[profile] = password
        return connection

    def adopt(self, ssid: str, replacing: str = "", keep: str = "") -> str:
        self._trip("adopt")
        with self._lock:
            main = self.profile_name_for(ssid)
            provisional = main + PROVISIONAL_SUFFIX
            if provisional not in self._profiles:
                return main if main in self._profiles else replacing or main
            target = adopted_name(main, set(self._profiles), replacing, keep)
            self._profiles[target] = self._profiles.pop(provisional)
            self._secrets[target] = self._secrets.pop(provisional)
            if self._active and self._active.profile == provisional:
                self._active = replace(self._active, profile=target)
            return target

    def discard(self, ssid: str) -> None:
        with self._lock:
            profile = self.profile_name_for(ssid) + PROVISIONAL_SUFFIX
            self._profiles.pop(profile, None)
            self._secrets.pop(profile, None)
            if self._active and self._active.profile == profile:
                self._active = None

    def ssid_of(self, profile: str) -> str:
        with self._lock:
            found = self._profiles.get(profile)
        if found is not None:
            return found.ssid
        prefix = "netplan-wlan0-"
        return profile[len(prefix):] if profile.startswith(prefix) else ""

    def saved_credentials(self, profile: str) -> Optional[Dict[str, object]]:
        ssid = self.ssid_of(profile)
        access_point = self._find(ssid)
        with self._lock:
            ours = self._profiles.get(profile)
            secret = self._secrets.get(profile)
        if ours is None:
            if not ssid or access_point is None:
                return None
            ours, secret = access_point, access_point.password
        return {"ssid": ssid, "password": secret or "", "hidden": ours.hidden, "wpa3": False}

    def lose_saved_networks(self) -> None:
        """What a power cut does to files that had not reached the card."""

        with self._lock:
            self._profiles.clear()
            self._secrets.clear()
            self._preexisting_ssids.clear()

    def hotspot_clients(self) -> Optional[int]:
        return self.stations

    def save_network(self, ssid: str, password: str) -> str:
        """Join a network and settle on it, for tests that begin there."""

        self.connect(ssid, password)
        return self.adopt(ssid)

    def power_cycle(self, rejoins: bool = True) -> None:
        """Lose power and come back, with or without the radio associating."""

        with self._lock:
            self._hotspot = None
            self._active = None
            self._checkpoints.clear()
            profiles = [p for p in self._profiles if not p.endswith(PROVISIONAL_SUFFIX)]
        if rejoins:
            for profile in profiles:
                try:
                    self.activate_profile(profile)
                    return
                except BackendError:
                    continue

    def activate_profile(self, profile: str, timeout: float = 45.0) -> ActiveConnection:
        self._trip("activate")
        with self._lock:
            access_point = self._profiles.get(profile)
            secret = self._secrets.get(profile)
        if access_point is None and profile.startswith("netplan-wlan0-"):
            # A profile the Pi came with. Easy-Connect may join it but never
            # change it, which is the whole point of keeping the two lists apart.
            ssid = profile[len("netplan-wlan0-"):]
            if ssid in self._preexisting_ssids:
                found = self._find(ssid)
                if found is not None:
                    return self._associate(profile, ssid, found.password)
        if access_point is None:
            raise BackendError("no such profile")
        return self._associate(profile, access_point.ssid, secret)

    def forget_profile(self, profile: str) -> None:
        if not profile.startswith(PROFILE_PREFIX):
            raise BackendError("Easy-Connect only removes profiles it created")
        with self._lock:
            self._profiles.pop(profile, None)
            self._secrets.pop(profile, None)
            if self._active and self._active.profile == profile:
                self._active = None

    def start_hotspot(self, ssid: str, password: str, timeout: float = 30.0) -> ActiveConnection:
        self._trip("hotspot")
        if len(password) < 8:
            raise BackendError("A hotspot password must be at least 8 characters")
        with self._lock:
            self._active = None
            self._hotspot = ActiveConnection(
                profile=HOTSPOT_PROFILE,
                ssid=ssid,
                ipv4="10.42.0.1/24",
                gateway="",
                is_hotspot=True,
            )
            return self._hotspot

    def stop_hotspot(self) -> None:
        with self._lock:
            self._hotspot = None

    # --- Checkpoints ------------------------------------------------------

    def create_checkpoint(self, rollback_seconds: int) -> Optional[str]:
        if not self.supports_checkpoints:
            return None
        with self._lock:
            self._checkpoint_counter += 1
            token = "/org/freedesktop/NetworkManager/Checkpoint/{}".format(self._checkpoint_counter)
            self._checkpoints[token] = self._hotspot or self._active
            return token

    def rollback_checkpoint(self, token: str) -> None:
        with self._lock:
            if token not in self._checkpoints:
                return
            restored = self._checkpoints.pop(token)
            if restored is None:
                self._active = None
                self._hotspot = None
            elif restored.is_hotspot:
                self._hotspot, self._active = restored, None
            else:
                self._active, self._hotspot = restored, None

    def destroy_checkpoint(self, token: str) -> None:
        with self._lock:
            self._checkpoints.pop(token, None)

    @property
    def open_checkpoints(self) -> List[str]:
        with self._lock:
            return sorted(self._checkpoints)

    def can_reach_gateway(self) -> Optional[bool]:
        with self._lock:
            active = self._active
        if active is None:
            return None
        access_point = self._find(active.ssid)
        if access_point is None:
            return None
        # An isolating network is perfectly healthy from the enclosure's side;
        # it just will not carry traffic between two devices on it.
        return True if access_point.isolates_clients else bool(active.gateway)

    # --- The rest of the machine -----------------------------------------

    def board_serial(self) -> str:
        return self.serial

    def system_facts(self) -> SystemFacts:
        return SystemFacts(
            model=self.model,
            os_name=self.os_name,
            architecture=self.architecture,
            kernel="6.18.39+rpt-rpi-2712",
            temperature_c=self.temperature_c,
            throttled_flags=self.throttled_flags,
            free_bytes=self.free_bytes,
            total_bytes=self.total_bytes,
            uptime_seconds=180.0,
            clock_synchronized=self.clock_synchronized,
        )

    def cameras(self) -> List[CameraInfo]:
        return [CameraInfo(index=i, model="imx296") for i in range(self.camera_count)]

    def camera_evidence(self, listed: int, required: int):
        """A Pi whose missing cameras never answered at power-on, as unplugged ones do."""

        from .camera_diagnosis import CameraEvidence

        present = ["imx296"] * min(self.camera_count, required)
        return CameraEvidence(
            required=required, listed=listed, config_found=True, auto_detect=True,
            expected_sensors=list(present), bound_sensors=list(present),
        )

    def service_status(self, name: str) -> ServiceStatus:
        active = self.services.get(name)
        return ServiceStatus(
            name=name,
            present=active is not None,
            active=bool(active),
            detail="active" if active else "inactive",
        )

    def restart_service(self, name: str, wait: bool = True) -> None:
        self.restarted_services.append(name)
        self.services[name] = True

    def process_running(self, pattern: str) -> bool:
        return any(pattern in process for process in self.running_processes)

    def hostname(self) -> str:
        return self.host_name

    def set_hostname(self, hostname: str) -> None:
        self.host_name = hostname

    def publish_mdns_service(self, name: str, port: int, records: Dict[str, str]) -> None:
        self.published_mdns = {"name": name, "port": port, "records": dict(records)}

    def shutdown(self) -> None:
        self.shutdown_called = True

    def reboot(self) -> None:
        self.reboot_called = True


def home_network_pi(**kwargs) -> SimulatedPi:
    """A fake Pi surrounded by the mix of networks a real house has."""

    backend = SimulatedPi(**kwargs)
    backend.add_network("Ferndale", password="GoodPassword1", signal=82, frequency_mhz=5180)
    backend.add_network("Ferndale-Guest", password="guest-password", signal=74, isolates_clients=True)
    backend.add_network("Neighbour-2G", password="unknown-password", signal=41)
    backend.add_network("CoffeeShop", security=SECURITY_OPEN, signal=30, captive_portal=True)
    backend.add_network("Campus", security=SECURITY_ENTERPRISE, signal=55)
    backend.add_network("HiddenLab", password="secretlab", signal=60, hidden=True)
    return backend


class SimulatedPitracApi:
    """PiTrac's web server, held in memory.

    Answers in the shapes ``tests/test_pitrac_contract.py`` checks against the
    real one, so a change upstream shows up there rather than on the enclosure.
    """

    def __init__(self, calibrated: bool = False):
        self.reachable = True
        #: Anything raised here stands in for a PiTrac that answers differently.
        self.error: Optional[Exception] = None
        self.user_settings: Dict[str, Any] = {}
        self.calibration: Dict[str, Any] = {}
        self.strobe: Dict[str, Any] = {"required": False, "safe": True, "reason": ""}
        #: Keys this stand-in will not accept in an import, as PiTrac refuses
        #: values it considers invalid.
        self.rejects: Dict[str, str] = {}
        self._sims: List[Dict[str, Any]] = []
        self._next = 1
        if calibrated:
            self.calibrate()

    def calibrate(self) -> None:
        self.calibration = {"gs_config": {"cameras": {
            "kCamera{}{}".format(number, key): [[1.0]]
            for number in (1, 2)
            for key in ("CalibrationMatrix", "FocalLength", "Angles")
        }}}

    def _answering(self) -> None:
        if not self.reachable:
            raise PitracUnreachable("simulated: not answering")
        if self.error is not None:
            raise self.error

    def add_sim(self, sim_type: str, host: str, port: int, name: str = "", on: bool = True):
        sim = {
            "id": "sim-{}".format(self._next),
            "type": sim_type,
            "name": name or sim_type,
            "on": on,
            "settings": {"host": host, "port": port},
        }
        self._next += 1
        self._sims.append(sim)
        return sim

    def remove_sims(self) -> None:
        self._sims = []

    @staticmethod
    def _described(sim: Dict[str, Any]) -> Dict[str, Any]:
        target = "{}:{}".format(sim["settings"]["host"], sim["settings"]["port"])
        return dict(
            copy.deepcopy(sim),
            status=sim.get("status") or ("connected" if sim["on"] else "off"),
            detail="",
            target=target,
        )

    def sims(self) -> List[Dict[str, Any]]:
        self._answering()
        return [self._described(sim) for sim in self._sims]

    def create_sim(self, body: Dict[str, Any]) -> Dict[str, Any]:
        self._answering()
        sim = self.add_sim(
            body["type"], body["settings"]["host"], body["settings"]["port"],
            body.get("name", ""), body.get("on", True),
        )
        return self._described(sim)

    def update_sim(self, sim_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
        self._answering()
        for sim in self._sims:
            if sim["id"] == sim_id:
                sim["settings"].update(body.get("settings", {}))
                sim["on"] = body.get("on", sim["on"])
                return self._described(sim)
        raise PitracRefused("Unknown simulator")

    def setup_status(self) -> Dict[str, Any]:
        self._answering()
        saved = (self.calibration.get("gs_config") or {}).get("cameras") or {}
        return {
            "strobe": dict(self.strobe),
            "cameras": {
                "camera{}".format(number): {
                    "lens_calibrated": "kCamera{}CalibrationMatrix".format(number) in saved,
                    "position_calibrated": "kCamera{}FocalLength".format(number) in saved
                    and "kCamera{}Angles".format(number) in saved,
                }
                for number in (1, 2)
            },
        }

    def export_config(self) -> Dict[str, Any]:
        self._answering()
        return {
            "user_settings": copy.deepcopy(self.user_settings),
            "calibration_data": copy.deepcopy(self.calibration),
        }

    def import_config(self, document: Dict[str, Any]) -> Dict[str, str]:
        self._answering()
        if isinstance(document.get("user_settings"), dict):
            self.user_settings = copy.deepcopy(document["user_settings"])
        if isinstance(document.get("calibration_data"), dict):
            self.calibration = copy.deepcopy(document["calibration_data"])
        return dict(self.rejects)
