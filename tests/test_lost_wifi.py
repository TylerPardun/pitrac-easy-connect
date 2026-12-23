"""The saved Wi-Fi itself can be lost, and the enclosure has to get over it.

Seen on a real one: power was cut soon after it started, the operating
system's files for both saved networks were left empty, and it came back on
its own setup signal as if it had never been set up.
"""

import json
import stat
import sys

import pytest

from pitrac_easy_connect.pi.nmcli_backend import NmcliBackend
from pitrac_easy_connect.pi.simulated import FakeAccessPoint

from test_two_houses import HOUSE_A, HOUSE_B, Enclosure

HIDDEN = FakeAccessPoint("Hidden House", password="password-h", hidden=True)


def copies(enclosure):
    return enclosure.path.with_name("wifi-copies.json")


def lose_power_and_files(enclosure):
    enclosure.radio.power_cycle(rejoins=False)
    enclosure.radio.lose_saved_networks()
    return enclosure.start()


def test_a_lost_network_is_put_back_at_the_next_start(tmp_path):
    enclosure = Enclosure(tmp_path, HOUSE_A)
    enclosure.join("House A", "password-a")
    before = enclosure.clock.now
    result = lose_power_and_files(enclosure)
    assert enclosure.on == "House A"
    assert "put back" in result.message
    assert enclosure.clock.now - before < 10, "there was nothing to wait for"
    # And it is properly saved again, not only joined.
    enclosure.restart()
    assert enclosure.on == "House A"


def test_a_network_set_up_before_this_version_is_copied_too(tmp_path):
    enclosure = Enclosure(tmp_path, HOUSE_A)
    enclosure.radio.save_network("House A", "password-a")
    enclosure.restart()
    assert not copies(enclosure).exists()
    enclosure.wait(30)
    lose_power_and_files(enclosure)
    assert enclosure.on == "House A"


def test_both_houses_are_put_back_each_where_it_is(tmp_path):
    enclosure = Enclosure(tmp_path, HOUSE_A)
    enclosure.join("House A", "password-a")
    enclosure.go_to(HOUSE_B)
    enclosure.join("House B", "password-b")
    enclosure.go_to(HOUSE_A)
    lose_power_and_files(enclosure)
    assert enclosure.on == "House A"
    enclosure.go_to(HOUSE_B)
    enclosure.restart()
    assert enclosure.on == "House B", "its saved House A is no use here"


def test_a_hidden_network_is_put_back(tmp_path):
    enclosure = Enclosure(tmp_path, HIDDEN)
    enclosure.wifi.join("Hidden House", "password-h", hidden=True)
    enclosure.wifi.confirm()
    enclosure.go_to(HIDDEN, HOUSE_B)
    lose_power_and_files(enclosure)
    assert enclosure.on == "Hidden House"


def test_a_router_that_starts_later_is_still_found(tmp_path):
    enclosure = Enclosure(tmp_path, HOUSE_A)
    enclosure.join("House A", "password-a")
    enclosure.go_to()
    lose_power_and_files(enclosure)
    assert enclosure.on == "hotspot"
    enclosure.go_to(HOUSE_A)
    enclosure.wait(11 * 60)
    assert enclosure.on == "House A"


def test_one_scan_that_misses_the_router_is_not_believed(tmp_path, monkeypatch):
    enclosure = Enclosure(tmp_path, HOUSE_A)
    enclosure.join("House A", "password-a")
    enclosure.go_to(HOUSE_A, HOUSE_B)
    real, looks = enclosure.radio.scan, []

    def scan(rescan=True):
        looks.append(1)
        found = real(rescan)
        return found if len(looks) > 1 else [n for n in found if n.ssid != "House A"]

    monkeypatch.setattr(enclosure.radio, "scan", scan)
    lose_power_and_files(enclosure)
    assert enclosure.on == "House A"


def test_power_lost_again_while_putting_it_back(tmp_path):
    enclosure = Enclosure(tmp_path, HOUSE_A)
    enclosure.join("House A", "password-a")
    enclosure.radio.fail_next_operation = "adopt"
    lose_power_and_files(enclosure)
    enclosure.restart()
    assert enclosure.on == "House A"


def test_a_password_changed_since_does_not_strand_it(tmp_path):
    enclosure = Enclosure(tmp_path, HOUSE_A)
    enclosure.join("House A", "password-a")
    enclosure.go_to(FakeAccessPoint("House A", password="a-new-password"))
    lose_power_and_files(enclosure)
    assert enclosure.on == "hotspot"


def test_an_unproved_network_is_never_copied(tmp_path):
    enclosure = Enclosure(tmp_path, HOUSE_A)
    enclosure.wifi.join("House A", "password-a")
    assert not copies(enclosure).exists()


def test_forgetting_the_networks_forgets_the_copies(tmp_path):
    enclosure = Enclosure(tmp_path, HOUSE_A, HOUSE_B)
    enclosure.join("House A", "password-a")
    enclosure.join("House B", "password-b")
    enclosure.wifi.forget_all_networks()
    for file in tmp_path.iterdir():
        assert "password-" not in file.read_text(), file.name
    enclosure.restart()
    assert enclosure.on == "hotspot"


@pytest.mark.skipif(sys.platform == "win32", reason="the enclosure is Linux")
def test_the_copies_are_private(tmp_path):
    enclosure = Enclosure(tmp_path, HOUSE_A)
    enclosure.join("House A", "password-a")
    assert stat.S_IMODE(copies(enclosure).stat().st_mode) == 0o600
    assert json.loads(copies(enclosure).read_text())["data"]["networks"]
    assert "password-a" not in json.dumps(enclosure.wifi.status())


def test_a_copy_that_cannot_be_made_costs_nothing(tmp_path, monkeypatch):
    enclosure = Enclosure(tmp_path, HOUSE_A)

    def refuse(_values):
        raise OSError("the card is full")

    monkeypatch.setattr(enclosure.wifi._copies, "update", refuse)
    assert enclosure.join("House A", "password-a").ok
    assert enclosure.on == "House A"


# --- Reading them from NetworkManager ------------------------------------------


class Said:
    returncode = 0

    def __init__(self, *lines):
        self.stdout = "\n".join(lines) + "\n"


def reading(monkeypatch, ssid="Bob:s", mode="infrastructure", management="wpa-psk", psk=""):
    backend, asked = NmcliBackend(), []

    def nmcli(*args, **_kwargs):
        asked.append(args)
        return Said("802-11-wireless.ssid:" + ssid, "802-11-wireless.hidden:no",
                    "802-11-wireless.mode:" + mode,
                    "802-11-wireless-security.key-mgmt:" + management,
                    "802-11-wireless-security.psk:" + psk)

    monkeypatch.setattr(backend, "_nmcli", nmcli)
    return backend.saved_credentials("easyconnect-x"), asked


def test_a_password_is_read_exactly_as_it_is(monkeypatch):
    found, asked = reading(monkeypatch, psk=r"a:b\c d:")
    assert found == {"ssid": "Bob:s", "password": r"a:b\c d:", "hidden": False, "wpa3": False}
    assert asked[0][:2] == ("-e", "no")


@pytest.mark.parametrize("said", [
    {"mode": "ap", "psk": "setup-password"},
    {"management": "wpa-eap", "psk": "x"},
    {"management": "wpa-psk", "psk": ""},
])
def test_what_could_not_be_put_back_is_not_copied(monkeypatch, said):
    assert reading(monkeypatch, **said)[0] is None
