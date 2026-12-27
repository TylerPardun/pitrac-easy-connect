"""An enclosure on its own Wi-Fi is on and well, and the app says so."""

import time

import pytest

from pitrac_easy_connect.companion import nearby, service
from pitrac_easy_connect.companion.page import PAGE

from test_companion import Rig


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "LOOK_NEARBY_AFTER", 0.0)
    monkeypatch.setattr(service, "LOOK_NEARBY_EVERY", 0.05)
    built = Rig(tmp_path)
    built.companion.select_simulator("local")
    built.pair()
    assert built.wait_linked() is True
    yield built
    built.close()


def seen(rig, seconds=3.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if rig.companion.status()["onSetupWifi"]:
            return True
        time.sleep(0.02)
    return False


def test_it_is_looked_for_by_name_and_only_while_missing(rig):
    asked = []
    rig.companion._wifi_in_range = lambda name: asked.append(name) or True
    assert seen(rig, 0.3) is False and asked == [], "it is connected"
    rig.companion.disconnect()
    assert seen(rig)
    assert set(asked) == {rig.pi.identity.setup_ssid}
    rig.companion.connect(rig.pi.identity.device_id)
    assert rig.wait_linked(timeout=10)
    assert rig.companion.status()["onSetupWifi"] is False


@pytest.mark.parametrize("answer", [False, None])
def test_nothing_is_claimed_without_seeing_it(rig, answer):
    rig.companion._wifi_in_range = lambda _name: answer
    rig.companion.disconnect()
    assert seen(rig, 0.4) is False


def test_a_look_that_could_not_be_made_changes_nothing(rig):
    answers = [True]
    rig.companion._wifi_in_range = lambda _name: answers.pop() if answers else None
    rig.companion.disconnect()
    assert seen(rig)
    time.sleep(0.2)
    assert rig.companion.status()["onSetupWifi"] is True


def test_asking_never_waits_for_the_radio(rig):
    rig.companion._wifi_in_range = lambda _name: time.sleep(1.0)
    rig.companion.disconnect()
    began = time.monotonic()
    rig.companion.status()
    assert time.monotonic() - began < 0.5


def test_a_radio_that_cannot_be_asked_is_not_an_answer(monkeypatch):
    def broken(_name):
        raise OSError("no such framework")

    monkeypatch.setattr(nearby, "_on_macos", broken)
    monkeypatch.setattr(nearby, "_on_windows", broken)
    assert nearby.network_in_range("PiTrac-X") is None


def test_the_name_has_to_be_the_whole_name():
    said = "\r\n".join(["Interface name : Wi-Fi", "SSID 1 : PiTrac-ABCDEFGH2",
                         "    Network type : Infrastructure", "SSID 2 : Home: upstairs"])
    assert nearby._listed_by_netsh(said, "PiTrac-ABCDEFGH") is False
    assert nearby._listed_by_netsh(said, "PiTrac-ABCDEFGH2") is True
    assert nearby._listed_by_netsh(said, "Home: upstairs") is True


def test_both_views_say_it():
    for view in ("function wizardView(data){", "function present(data){"):
        body = PAGE.split(view)[1].split("\nfunction ")[0]
        assert body.index("data.onSetupWifi") < body.index("if(!linked) return {")
