"""Starting PiTrac from Home.

PiTrac does not measure until it is told to, each time it is switched on. The
only button for it was on PiTrac's dashboard, which stays hidden until setup is
finished -- and setup could not finish until PiTrac was measuring. The advice on
screen, Restart PiTrac, restarts only its web service.
"""

import pytest

from test_calibration import Pitrac, _calibration as calibration, service  # noqa: F401  (service: fixture)

from pitrac_easy_connect.common.errors import EasyConnectError
from pitrac_easy_connect.companion.page import PAGE

STOPPED = {"key": "pitracMeasurement", "status": "fail", "critical": True,
           "detail": "The measurement program is not running",
           # What an enclosure on 0.10.9 or older still says.
           "error": {"nextStep": "Press Restart PiTrac on the maintenance screen."}}
NO_CAMERAS = {"key": "cameras", "status": "fail", "critical": True, "detail": "0 of 2 cameras"}
FINE = {"key": "strobe", "status": "pass", "critical": True}


def report(*checks):
    return {"selfTest": {"checks": list(checks)}}


# --- PiTrac's answers ------------------------------------------------------


@pytest.mark.parametrize("status", ["started", "already_running"])
def test_pitrac_is_started(status):
    pitrac = Pitrac({("POST", "/api/pitrac/start"): {"status": status}})
    assert calibration(pitrac).start_measuring()["status"] == status
    assert len(pitrac.called("POST", "/api/pitrac/start")) == 1


@pytest.mark.parametrize("status", ["error", "failed"])
def test_a_pitrac_that_did_not_start_says_why(status):
    """Both arrive with a 200, so neither may pass for a start."""

    pitrac = Pitrac({("POST", "/api/pitrac/start"): {"status": status, "message": "Strobe first"}})
    with pytest.raises(ValueError, match="Strobe first"):
        calibration(pitrac).start_measuring()


# --- when it is offered ----------------------------------------------------


def test_it_is_offered_when_starting_is_all_that_is_left(service):
    assert service._only_needs_starting(True, report(FINE, STOPPED)) is True


def test_it_is_not_offered_while_something_ahead_of_it_is_wrong(service):
    assert service._only_needs_starting(True, report(NO_CAMERAS, STOPPED)) is False


@pytest.mark.parametrize("linked,status", [(False, report(STOPPED)), (True, {}), (True, report(FINE))])
def test_it_is_not_offered_when_unknown_or_already_running(service, linked, status):
    assert service._only_needs_starting(linked, status) is False


def test_an_older_enclosures_advice_to_restart_is_not_repeated(service):
    ok, detail, next_step = service._enclosure_measuring(True, report(STOPPED))
    assert ok is False
    assert "Restart" not in detail + next_step
    assert "Start PiTrac" in next_step


# --- starting it -----------------------------------------------------------


def test_starting_frees_the_cameras_first_and_then_looks_again(service, monkeypatch):
    order = []
    monkeypatch.setattr(service, "_linked_dashboard_url", lambda: "http://pitrac:8080")
    monkeypatch.setattr(service, "stop_camera_view", lambda: order.append("cameras"))
    monkeypatch.setattr(service.calibration, "start_measuring", lambda: order.append("start"))
    monkeypatch.setattr(service, "command", lambda name: order.append(name))
    monkeypatch.setattr(service, "enclosure_status", lambda refresh: order.append("status"))
    assert service.start_pitrac() == {"started": True}
    assert order == ["cameras", "start", "selfTest", "status"]


def test_a_link_that_drops_after_the_start_is_not_a_failed_start(service, monkeypatch):
    from pitrac_easy_connect.common.errors import LINK_NOT_FOUND

    def dropped(name):
        raise EasyConnectError(LINK_NOT_FOUND, "gone")

    monkeypatch.setattr(service, "_linked_dashboard_url", lambda: "http://pitrac:8080")
    monkeypatch.setattr(service, "stop_camera_view", lambda: None)
    monkeypatch.setattr(service.calibration, "start_measuring", lambda: {})
    monkeypatch.setattr(service, "command", dropped)
    assert service.start_pitrac() == {"started": True}


def test_with_no_pitrac_connected_nothing_is_started(service, monkeypatch):
    started = []
    monkeypatch.setattr(service.calibration, "start_measuring", lambda: started.append(1))
    with pytest.raises(EasyConnectError):
        service.start_pitrac()
    assert not started


# --- the page --------------------------------------------------------------


@pytest.mark.parametrize("view,after", [("wizardView", "function renderWizard("),
                                        ("present", "function render(")])
def test_home_offers_it_during_setup_and_afterwards(view, after):
    """Ahead of "needs attention", which would otherwise answer first."""

    source = PAGE.split("function {}(data){{".format(view), 1)[1].split(after, 1)[0]
    assert source.index("steps.pitrac.canStart") < source.index("PiTrac needs attention")


def test_the_button_starts_it():
    assert 'label:"Start PiTrac", id:"startPitrac"' in PAGE
    assert 'if(id==="startPitrac") return run(button, ()=>api("/api/start-pitrac",{}))' in PAGE
