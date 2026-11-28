"""PiTrac's calibration, run from the app (companion/calibration.py).

The PiTrac here answers the way the real one did on the enclosure, including
the strobe calibration that said "complete" at 0.2 A of a 10 A target.
"""

import threading
import time

import pytest

from pitrac_easy_connect.companion import calibration as cal
from pitrac_easy_connect.companion.calibration import PitracCalibration, strobe_verdict
from pitrac_easy_connect.companion.page import PAGE

BASE = "http://10.0.0.201:8080"


def _setup(safe=False, lens=(False, False), position=(False, False)):
    return {
        "board_version": 3,
        "strobe": {"required": True, "safe": safe,
                   "reason": "" if safe else "V3 board requires strobe calibration before use.",
                   "updated_at": None},
        "cameras": {
            "camera{}".format(n): {"type": "5", "lens_calibrated": lens[n - 1],
                                   "position_calibrated": position[n - 1],
                                   "lens_updated_at": None, "position_updated_at": None}
            for n in (1, 2)
        },
        "complete": False,
    }


IDLE_LENS = {"status": "idle", "message": "", "progress": 0, "images_captured": 0,
             "target_images": 40}


class Pitrac:
    """Scripted answers by (method, path); records every call."""

    def __init__(self, answers=None):
        self.calls = []
        self.answers = {
            ("GET", "/api/setup/status"): _setup(),
            ("GET", "/api/calibration/status"): {
                "camera1": {"status": "idle"}, "camera2": {"status": "idle"},
                "distortion": {"camera1": dict(IDLE_LENS), "camera2": dict(IDLE_LENS)},
            },
            ("GET", "/api/strobe-calibration/status"): {"state": "idle", "progress": 0, "message": ""},
            ("GET", "/api/pitrac/status"): {"is_running": False},
            ("GET", "/api/strobe-calibration/diagnostics"): {"ldo_voltage": 4.5, "led_current": 0.39},
            ("POST", "/api/strobe-calibration/start"): {"status": "started"},
            ("POST", "/api/calibration/stop"): {"status": "stopping"},
            ("POST", "/api/pitrac/stop"): {"status": "stopped"},
        }
        self.answers.update(answers or {})

    def __call__(self, method, url, body=None, timeout=8.0):
        assert url.startswith(BASE)
        path = url[len(BASE):]
        self.calls.append((method, path, body))
        answer = self.answers.get((method, path))
        if callable(answer):
            answer = answer(body)
        if isinstance(answer, Exception):
            raise answer
        if answer is None:
            raise AssertionError("PiTrac was not expecting {} {}".format(method, path))
        return answer

    def called(self, method, path):
        return [c for c in self.calls if c[:2] == (method, path)]


def _calibration(pitrac, base=BASE):
    return PitracCalibration(lambda: base, request=pitrac)


# --- the strobe: trusted only when it draws its current -------------------


def test_the_false_pass_seen_on_the_enclosure_is_not_called_calibrated():
    verdict = strobe_verdict(0.2, "v3")
    assert verdict["ok"] is False
    assert "0.2 A" in verdict["text"] and "about 10 A" in verdict["text"]
    assert "LED power supply" in verdict["text"]


def test_a_strobe_near_its_target_is_calibrated():
    assert strobe_verdict(9.8, "v3")["ok"] is True
    assert strobe_verdict(8.5, "legacy")["ok"] is True
    assert strobe_verdict(None, "v3")["ok"] is None


def test_a_run_started_here_is_judged_by_the_current_it_measured():
    pitrac = Pitrac()
    calibration = _calibration(pitrac)
    calibration.start_strobe("v3")
    assert pitrac.called("POST", "/api/strobe-calibration/start")[0][2] == {
        "led_type": "v3", "overwrite": True}
    pitrac.answers[("GET", "/api/setup/status")] = _setup(safe=True)
    pitrac.answers[("GET", "/api/strobe-calibration/status")] = {
        "state": "complete", "progress": 100, "message": "DAC=0xEE, current=0.20A",
        "dac_setting": 238, "led_current": 0.2, "ldo_voltage": 4.5}
    strobe = calibration.status()["strobe"]
    assert strobe["safe"] is True, "PiTrac's own word is kept, and shown"
    assert strobe["calibrated"] is False
    assert strobe["verdict"]["ok"] is False


def test_a_strobe_calibrated_elsewhere_is_checked_once_a_session():
    """PiTrac says "safe" whenever a setting is saved -- which the false pass
    also did. One reading says whether the LEDs really draw current."""

    pitrac = Pitrac({("GET", "/api/setup/status"): _setup(safe=True)})
    calibration = _calibration(pitrac)
    first = calibration.status()
    assert first["strobe"]["calibrated"] is False
    assert first["strobe"]["verdict"]["current"] == 0.39
    calibration.status()
    calibration.status()
    assert len(pitrac.called("GET", "/api/strobe-calibration/diagnostics")) == 1


def test_the_strobe_is_not_pulsed_while_pitrac_is_measuring():
    pitrac = Pitrac({("GET", "/api/setup/status"): _setup(safe=True),
                       ("GET", "/api/pitrac/status"): {"is_running": True}})
    status = _calibration(pitrac).status()
    assert not pitrac.called("GET", "/api/strobe-calibration/diagnostics")
    assert status["measuring"] is True


def test_a_skipped_reading_is_tried_again():
    answers = iter([
        {"ldo_voltage": 4.49, "led_current": None, "warning": "LDO unsafe (4.49V)"},
        {"ldo_voltage": 4.5, "led_current": 9.7},
    ])
    pitrac = Pitrac({("GET", "/api/strobe-calibration/diagnostics"): lambda body: next(answers)})
    verdict = _calibration(pitrac).measure_strobe()
    assert verdict["ok"] is True and verdict["current"] == 9.7


def test_an_unknown_led_is_refused_before_anything_flashes():
    pitrac = Pitrac()
    with pytest.raises(ValueError):
        _calibration(pitrac).start_strobe("200W")
    assert not pitrac.calls


# --- lens and ball ---------------------------------------------------------


def test_lens_calibration_is_pitracs_own_and_its_refusals_are_said():
    pitrac = Pitrac({("POST", "/api/calibration/distortion/camera2"): {
        "status": "error", "message": "Stop PiTrac before running distortion calibration"}})
    with pytest.raises(ValueError, match="Stop PiTrac"):
        _calibration(pitrac).start_lens(2)
    assert pitrac.called("POST", "/api/calibration/distortion/camera2")


def test_a_lens_run_in_progress_is_reported_as_running():
    status = {
        "camera1": {"status": "idle"}, "camera2": {"status": "idle"},
        "distortion": {"camera1": dict(IDLE_LENS, status="distortion_calibrating",
                                       images_captured=12, hint="Tilt the board"),
                       "camera2": dict(IDLE_LENS)},
    }
    pitrac = Pitrac({("GET", "/api/calibration/status"): status})
    cameras = _calibration(pitrac).status()["cameras"]
    assert cameras["camera1"]["lens"]["running"] is True
    assert cameras["camera1"]["lens"]["run"]["hint"] == "Tilt the board"
    assert cameras["camera2"]["lens"]["running"] is False


def test_stopping_names_the_camera_and_the_kind():
    pitrac = Pitrac()
    _calibration(pitrac).stop(1, "distortion")
    assert pitrac.called("POST", "/api/calibration/stop")[0][2] == {
        "camera": "camera1", "kind": "distortion"}
    with pytest.raises(ValueError):
        _calibration(pitrac).stop(1, "everything")


def test_a_ball_run_waits_in_the_background_and_keeps_its_result(monkeypatch):
    release = threading.Event()

    def auto(body):
        release.wait(5)
        return {"status": "failed", "message": "The ball was not found."}

    pitrac = Pitrac({("POST", "/api/calibration/auto/camera2"): auto})
    calibration = _calibration(pitrac)
    assert calibration.start_ball(2) == {"started": True}
    # Asked again while it runs: not started twice.
    assert calibration.start_ball(2)["started"] is False
    assert calibration.status()["cameras"]["camera2"]["position"]["running"] is True
    release.set()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        result = calibration.status()["cameras"]["camera2"]["position"]["result"]
        if result:
            break
        time.sleep(0.02)
    assert result == {"ok": False, "message": "The ball was not found."}
    assert len(pitrac.called("POST", "/api/calibration/auto/camera2")) == 1


def test_a_ball_check_says_whether_it_was_found():
    pitrac = Pitrac({("POST", "/api/calibration/ball-location/camera1"): {
        "status": "success", "ball_found": True, "ball_info": {"x": 1}}})
    assert _calibration(pitrac).check_ball(1) == {"found": True, "info": {"x": 1}}


@pytest.mark.parametrize("camera", [0, 3, "x", None])
def test_only_cameras_one_and_two(camera):
    with pytest.raises(ValueError):
        _calibration(Pitrac()).start_lens(camera)


def test_without_a_connected_pitrac_nothing_is_asked():
    pitrac = Pitrac()
    calibration = PitracCalibration(lambda: "", request=pitrac)
    assert calibration.status() == {"available": False,
                                    "message": "Connect to PiTrac to calibrate it."}
    with pytest.raises(ValueError, match="Connect to PiTrac"):
        calibration.start_strobe("v3")
    assert not pitrac.calls


def test_an_unreachable_pitrac_is_said_not_raised():
    pitrac = Pitrac({("GET", "/api/setup/status"): ValueError("PiTrac did not answer: timed out")})
    assert _calibration(pitrac).status() == {"available": False,
                                             "message": "PiTrac did not answer: timed out"}


def test_everything_done_is_complete():
    pitrac = Pitrac({
        ("GET", "/api/setup/status"): _setup(safe=True, lens=(True, True), position=(True, True)),
        ("GET", "/api/strobe-calibration/diagnostics"): {"led_current": 9.9},
    })
    assert _calibration(pitrac).status()["complete"] is True


# --- the service: the camera feed around each step ------------------------


@pytest.fixture
def service(tmp_path):
    from pitrac_easy_connect.companion.service import CompanionService

    made = CompanionService(config_path=tmp_path / "c.json", discovery_port=0,
                            startup_update_check=False)
    yield made
    made.close()


def test_lens_calibration_starts_only_once_the_camera_is_showing(service, monkeypatch):
    order = []
    states = iter(["opening", "opening", "live"])
    monkeypatch.setattr(service, "camera_view",
                        lambda camera: order.append(("view", camera)) or {"state": "opening"})
    monkeypatch.setattr(service, "camera_frame",
                        lambda after: (None, {"state": next(states)}))
    monkeypatch.setattr(service.calibration, "start_lens",
                        lambda camera: order.append(("lens", camera)) or {"status": "started"})
    assert service.calibrate({"action": "lens", "camera": 2}) == {"status": "started"}
    assert order == [("view", 2), ("lens", 2)]


def test_lens_calibration_does_not_start_on_a_camera_that_failed(service, monkeypatch):
    monkeypatch.setattr(service, "camera_view",
                        lambda camera: {"state": "failed", "error": "Camera 1 could not be opened."})
    started = []
    monkeypatch.setattr(service.calibration, "start_lens", started.append)
    with pytest.raises(ValueError, match="could not be opened"):
        service.calibrate({"action": "lens", "camera": 1})
    assert not started


@pytest.mark.parametrize("action", ["check-ball", "ball"])
def test_ball_steps_give_the_camera_back_to_pitrac_first(service, monkeypatch, action):
    order = []
    monkeypatch.setattr(service, "stop_camera_view", lambda: order.append("released"))
    monkeypatch.setattr(service.calibration, "check_ball", lambda c: order.append("check") or {})
    monkeypatch.setattr(service.calibration, "start_ball", lambda c: order.append("ball") or {})
    service.calibrate({"action": action, "camera": 1})
    assert order[0] == "released"


def test_unknown_steps_are_refused(service):
    with pytest.raises(ValueError):
        service.calibrate({"action": "format-the-disk"})


# --- the page --------------------------------------------------------------


def _script():
    return PAGE.split("<script>", 1)[1]


def test_the_calibration_section_is_on_the_cameras_tab():
    cameras = PAGE.split('id="pane-cameras"', 1)[1].split('<div class="pane', 1)[0]
    assert 'id="calSteps"' in cameras and ">Calibration</h3>" in cameras


def test_the_page_follows_pitracs_order_and_says_what_each_step_needs():
    script = _script()
    for words in ("1 · Strobe", "2 · Lens", "3 · Ball position",
                  "take its infrared filter off first", "infrared filter back on",
                  "23 mm"):
        assert words in script, words


def test_only_camera_2s_ball_calibration_waits_for_the_strobe():
    """PiTrac pulses the strobe only for camera 2's ball steps (pulse_strobe.cpp:
    kCamera2AutoCalibrate, kCamera2BallLocation); camera 1 sees by room light."""

    script = _script()
    assert "data.measuring || (n===2 && !strobe.calibrated)" in script
    assert "data.measuring || !strobe.calibrated" not in script


def test_the_strobe_asks_before_it_flashes():
    assert "The strobe will flash for under a minute" in _script()


def test_pitracs_words_are_escaped_before_they_are_shown():
    script = _script()
    for field in ("run.message", "run.hint", "sr.message", "v.text", "result.message"):
        assert "esc(" + field in script, field


def test_a_message_is_shown_in_the_step_that_produced_it():
    """On the enclosure a ball check's "timed out" appeared above the strobe."""

    script = _script()
    assert "CAL.noteFor===step" in script
    assert 'withNote(ballHtml,"ball")' in script


def test_while_pitrac_works_out_a_lens_it_is_said_to_be_busy_not_gone():
    """Found on the enclosure: PiTrac answers nothing for minutes while it
    computes a lens calibration, and the steps vanished behind an error."""

    running = {
        "camera1": {"status": "idle"}, "camera2": {"status": "idle"},
        "distortion": {"camera1": dict(IDLE_LENS, status="distortion_calibrating",
                                       message="Processing calibration...", progress=85),
                       "camera2": dict(IDLE_LENS)},
    }
    pitrac = Pitrac({("GET", "/api/calibration/status"): running})
    calibration = _calibration(pitrac)
    first = calibration.status()
    pitrac.answers[("GET", "/api/setup/status")] = ValueError("PiTrac did not answer: timed out")
    quiet = calibration.status()
    assert quiet["available"] is True
    assert "working out the lens calibration" in quiet["quiet"]
    assert quiet["cameras"] == first["cameras"]


def test_a_quiet_pitrac_with_nothing_running_is_just_unreachable():
    pitrac = Pitrac()
    calibration = _calibration(pitrac)
    calibration.status()
    pitrac.answers[("GET", "/api/setup/status")] = ValueError("PiTrac did not answer: timed out")
    assert calibration.status() == {"available": False,
                                    "message": "PiTrac did not answer: timed out"}


def test_the_page_asks_one_question_at_a_time():
    script = _script()
    assert "CAL.asking" in script and "finally{ CAL.asking=false; }" in script
    assert "data.quiet" in script


def test_a_rejected_retry_says_the_earlier_calibration_is_kept():
    """On the enclosure camera 1's retry was rejected (1.34 px) and PiTrac kept
    the first result; "Calibrated" beside "quality too low" read as both."""

    assert "the earlier calibration is still in use" in _script()


# --- the ball check, read from the enclosure ------------------------------

TIMED_OUT = ValueError("Calibration timed out after 30 seconds")


def _checking(pitrac_answer, enclosure_answer):
    pitrac = Pitrac({("POST", "/api/calibration/ball-location/camera1"): pitrac_answer})
    asked = []

    def enclosure(name, arguments):
        asked.append(name)
        if isinstance(enclosure_answer, Exception):
            raise enclosure_answer
        return enclosure_answer

    return PitracCalibration(lambda: BASE, request=pitrac, enclosure=enclosure), asked


def test_a_timed_out_check_is_answered_from_pitracs_log():
    """The real enclosure: found five times a second, reported as a timeout."""

    calibration, asked = _checking(
        {"status": "error", "message": "Calibration timed out after 30 seconds"},
        {"checked": True, "found": True, "seen": 137,
         "position": {"x": 0.0156, "y": -0.2517, "z": 0.5371}, "radiusPixels": 60.5})
    result = calibration.check_ball(1)
    assert asked == ["ballCheckResult"]
    assert result["found"] is True and result["seen"] == 137
    assert result["position"] == {"forwardCm": 53.7, "sideCm": 1.6, "belowCm": 25.2}


def test_a_check_that_saw_nothing_is_not_found():
    calibration, _ = _checking(
        {"status": "error", "message": "Calibration timed out after 30 seconds"},
        {"checked": True, "found": False, "seen": 0})
    assert calibration.check_ball(1) == {"found": False, "seen": 0}


def test_an_enclosure_that_cannot_read_the_log_leaves_pitracs_answer():
    """An enclosure before 0.10.8 does not know the command."""

    calibration, _ = _checking(
        {"status": "error", "message": "Calibration timed out after 30 seconds"},
        RuntimeError("Unknown request: ballCheckResult"))
    with pytest.raises(ValueError, match="timed out"):
        calibration.check_ball(1)


def test_a_real_refusal_is_not_papered_over_by_an_old_log():
    calibration, asked = _checking(
        {"status": "error", "message": "Stop PiTrac before calibrating"},
        {"checked": True, "found": True, "seen": 5})
    with pytest.raises(ValueError, match="Stop PiTrac"):
        calibration.check_ball(1)
    assert asked == []


def test_the_page_says_where_the_ball_was_seen():
    script = _script()
    assert "cm in front of it" in script and "result.position.forwardCm" in script
