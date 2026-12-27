"""PiTrac's calibration, run from the app.

PiTrac does the calibrating; this drives its own web API in the order its
Calibration page asks for, and says what it found in plain terms:

1. Strobe. Sets the current through the strobe LEDs. Done electrically on the
   V3 connector board, so the cameras play no part.
2. Lens (per camera). PiTrac captures pictures of a printed ChArUco board from
   its camera feed -- the same feed the Cameras tab relays -- until it has
   enough angles, distances and coverage, then straightens the lens from them.
3. Ball (per camera). With balls on the calibration rig, PiTrac works out
   where each camera points. It opens the cameras itself, so nothing else may
   hold them.

One thing is checked here rather than taken from PiTrac. On the real
enclosure its strobe calibration reported "complete" after one glitched
reading, at 0.2 A of a 10 A target, and then said the strobe was safe; run
again, it swept to full drive without ever reaching the target, because the
LEDs had no power. So a strobe result is only called calibrated here when the
current it measured is near the target.
"""

import json
import threading
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, Optional

from ..common import jsontext

#: What PiTrac aims for, by LED (strobe_calibration_manager.py).
STROBE_TARGETS = {"v3": 10.0, "legacy": 9.0}
#: PiTrac settles just under the target. Well below it is not a calibration:
#: the LEDs are unpowered, disconnected or failing.
STROBE_TRUSTED_SHARE = 0.75

#: PiTrac's own limits are 40 s for camera 1 and 140 s for camera 2.
BALL_TIMEOUT_SECONDS = 200.0
BALL_CHECK_TIMEOUT_SECONDS = 45.0

LENS_RUNNING = ("distortion_calibrating", "stopping")
BALL_RUNNING = ("calibrating", "checking_ball")


def _request(method: str, url: str, body: Optional[Dict[str, Any]] = None,
             timeout: float = 8.0) -> Dict[str, Any]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            answer = jsontext.loads(response.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as error:
        try:
            answer = jsontext.loads(error.read().decode("utf-8") or "{}")
        except ValueError:
            answer = {}
        raise ValueError(str(answer.get("error") or answer.get("message")
                             or "PiTrac refused that ({})".format(error.code))) from error
    except (urllib.error.URLError, OSError) as error:
        raise ValueError("PiTrac did not answer: {}".format(
            getattr(error, "reason", error))) from error
    except ValueError as error:
        raise ValueError("PiTrac's answer was not readable") from error
    return answer if isinstance(answer, dict) else {"result": answer}


def _refused(answer: Dict[str, Any]) -> Dict[str, Any]:
    """PiTrac reports most refusals as {"status": "error"} with a 200."""

    if answer.get("status") == "error":
        raise ValueError(str(answer.get("message") or "PiTrac refused that"))
    return answer


def _camera(camera: Any) -> int:
    try:
        number = int(camera)
    except (TypeError, ValueError):
        number = 0
    if number not in (1, 2):
        raise ValueError("PiTrac has camera 1 and camera 2")
    return number


def strobe_verdict(current: Optional[float], led_type: str) -> Dict[str, Any]:
    """Whether a measured strobe current is a calibrated strobe."""

    target = STROBE_TARGETS.get(led_type, STROBE_TARGETS["v3"])
    if current is None:
        return {"ok": None, "target": target, "current": None}
    ok = current >= STROBE_TRUSTED_SHARE * target
    verdict = {"ok": ok, "target": target, "current": round(float(current), 2)}
    if not ok:
        verdict["text"] = (
            "The strobe LEDs drew {:.1f} A; they should draw about {:.0f} A. They are "
            "not getting power: check the LED power supply is on and connected to the "
            "V3 board, and that the LED array is plugged in, then calibrate again."
        ).format(current, target)
    return verdict


class PitracCalibration:
    """Calibration for whichever PiTrac the app is connected to."""

    def __init__(self, base_url: Callable[[], str],
                 request: Callable[..., Dict[str, Any]] = _request,
                 enclosure: Optional[Callable[[str, Dict[str, Any]], Dict[str, Any]]] = None) -> None:
        self._base_url = base_url
        self._request = request
        #: Asks Easy-Connect on the enclosure; see check_ball().
        self._enclosure = enclosure
        self._lock = threading.Lock()
        self._led_type = "v3"
        #: The last strobe reading taken from here, this session.
        self._measured: Optional[Dict[str, Any]] = None
        #: Whether a strobe run was started from here, so its result is ours
        #: to judge (PiTrac keeps the last run's status until it restarts).
        self._strobe_started = False
        #: Whether this session has already checked a strobe it did not
        #: calibrate itself; see status().
        self._checked_inherited = False
        self._ball_runs: Dict[int, threading.Thread] = {}
        self._ball_results: Dict[int, Dict[str, Any]] = {}
        self._ball_checks: Dict[int, Dict[str, Any]] = {}
        #: The last full answer, kept for the one time PiTrac goes quiet on
        #: purpose: see status().
        self._last: Optional[Dict[str, Any]] = None

    def _base(self) -> str:
        base = self._base_url()
        if not base:
            raise ValueError("Connect to PiTrac to calibrate it.")
        return base

    def _get(self, path: str, timeout: float = 8.0) -> Dict[str, Any]:
        return self._request("GET", self._base() + path, timeout=timeout)

    def _post(self, path: str, body: Optional[Dict[str, Any]] = None,
              timeout: float = 8.0) -> Dict[str, Any]:
        return self._request("POST", self._base() + path, body if body is not None else {},
                             timeout=timeout)

    # --- reading -----------------------------------------------------------

    def status(self) -> Dict[str, Any]:
        base = self._base_url()
        if not base:
            return {"available": False, "message": "Connect to PiTrac to calibrate it."}
        try:
            setup = self._get("/api/setup/status")
            runs = self._get("/api/calibration/status")
            strobe_run = self._get("/api/strobe-calibration/status")
            measuring = bool(self._get("/api/pitrac/status").get("is_running"))
        except ValueError as error:
            # Working out a lens calibration takes PiTrac minutes, and its web
            # server answers nothing until it is done. Found on the enclosure:
            # the steps vanished behind "PiTrac did not answer" for all of it.
            # What PiTrac last said is still true; say why it is quiet.
            with self._lock:
                last = self._last
            if last is not None and any(
                c["lens"]["running"] for c in last["cameras"].values()
            ):
                return dict(last, quiet=(
                    "PiTrac is working out the lens calibration from its pictures. "
                    "It answers nothing else until it finishes, which takes a few minutes."))
            return {"available": False, "message": str(error)}

        strobe_setup = setup.get("strobe") or {}
        with self._lock:
            check_inherited = (
                strobe_setup.get("safe") and not self._strobe_started
                and self._measured is None and not self._checked_inherited and not measuring
            )
            if check_inherited:
                self._checked_inherited = True
        if check_inherited:
            # PiTrac calls the strobe safe whenever a setting is saved, which
            # a false pass also does. One reading, once a session, says
            # whether the LEDs actually draw current at that setting.
            try:
                self.measure_strobe()
            except ValueError:
                pass
        with self._lock:
            led_type, measured = self._led_type, self._measured
            started = self._strobe_started
            ball_results = dict(self._ball_results)
            ball_checks = dict(self._ball_checks)
            ball_running = {n for n, t in self._ball_runs.items() if t.is_alive()}

        verdict = {"ok": None}
        if started and strobe_run.get("state") == "complete":
            verdict = strobe_verdict(strobe_run.get("led_current"), led_type)
        if measured is not None:
            verdict = measured
        strobe = {
            "required": bool(strobe_setup.get("required", True)),
            "safe": bool(strobe_setup.get("safe")),
            "reason": strobe_setup.get("reason") or "",
            "updatedAt": strobe_setup.get("updated_at"),
            "run": strobe_run,
            "ledType": led_type,
            "verdict": verdict,
        }
        strobe["calibrated"] = strobe["safe"] and verdict.get("ok") is not False

        cameras = {}
        for number in (1, 2):
            key = "camera{}".format(number)
            camera = (setup.get("cameras") or {}).get(key) or {}
            lens_run = (runs.get("distortion") or {}).get(key) or {}
            ball_run = dict(runs.get(key) or {})
            if number in ball_running and ball_run.get("status") not in BALL_RUNNING:
                ball_run["status"] = "calibrating"
            cameras[key] = {
                "lens": {
                    "calibrated": bool(camera.get("lens_calibrated")),
                    "updatedAt": camera.get("lens_updated_at"),
                    "run": lens_run,
                    "running": lens_run.get("status") in LENS_RUNNING,
                },
                "position": {
                    "calibrated": bool(camera.get("position_calibrated")),
                    "updatedAt": camera.get("position_updated_at"),
                    "run": ball_run,
                    "running": ball_run.get("status") in BALL_RUNNING,
                    "result": ball_results.get(number),
                    "check": ball_checks.get(number),
                },
            }
        lenses = all(c["lens"]["calibrated"] for c in cameras.values())
        positions = all(c["position"]["calibrated"] for c in cameras.values())
        answer = {
            "available": True,
            "measuring": measuring,
            "strobe": strobe,
            "cameras": cameras,
            "complete": strobe["calibrated"] and lenses and positions,
        }
        with self._lock:
            self._last = answer
        return answer

    # --- strobe --------------------------------------------------------------

    def start_strobe(self, led_type: str) -> Dict[str, Any]:
        if led_type not in STROBE_TARGETS:
            raise ValueError("Choose the V3 LED board or the legacy 100 W LED")
        # Replacing what is saved is the point: a run started from here is a
        # recalibration, and the one it replaces may be the false pass above.
        _refused(self._post("/api/strobe-calibration/start",
                            {"led_type": led_type, "overwrite": True}))
        with self._lock:
            self._led_type, self._measured, self._strobe_started = led_type, None, True
        return {"started": True}

    def measure_strobe(self) -> Dict[str, Any]:
        """One reading of the LED current at the saved setting.

        PiTrac pulses the strobe once to take it, and only when a setting is
        saved; with none, it reads nothing and says so.
        """

        # Near the bottom of its range PiTrac sometimes declines a reading
        # (its regulator sits right at the 4.5 V floor); a moment later it
        # takes one, so a few tries.
        for _ in range(3):
            reading = self._get("/api/strobe-calibration/diagnostics", timeout=15)
            _refused(reading)
            current = reading.get("led_current")
            if current is not None:
                break
        with self._lock:
            led_type = self._led_type
        verdict = strobe_verdict(current, led_type)
        if current is None:
            verdict["text"] = str(reading.get("warning") or "PiTrac did not measure the LEDs.")
        with self._lock:
            self._measured = verdict
        return verdict

    # --- lens ---------------------------------------------------------------

    def start_lens(self, camera: Any) -> Dict[str, Any]:
        number = _camera(camera)
        return _refused(self._post("/api/calibration/distortion/camera{}".format(number), {}))

    def stop(self, camera: Any, kind: str) -> Dict[str, Any]:
        number = _camera(camera)
        if kind not in ("distortion", "ball"):
            raise ValueError("Nothing of that kind to stop")
        return _refused(self._post("/api/calibration/stop",
                                   {"camera": "camera{}".format(number), "kind": kind}))

    # --- ball ---------------------------------------------------------------

    def check_ball(self, camera: Any) -> Dict[str, Any]:
        """Whether PiTrac can see a ball with this camera, and where.

        PiTrac's own answer cannot be relied on: its check looks until it is
        stopped (at 30 seconds, reported as a timeout), and its reader looks
        for wording the program does not write. The enclosure reads the check's
        log instead (PitracInstallation.ball_check_result). An enclosure too
        old to do that leaves PiTrac's own answer, as before.
        """

        number = _camera(camera)
        refusal: Optional[ValueError] = None
        try:
            answer = _refused(self._post("/api/calibration/ball-location/camera{}".format(number),
                                         {}, timeout=BALL_CHECK_TIMEOUT_SECONDS))
        except ValueError as error:
            answer, refusal = {}, error
        found: Optional[Dict[str, Any]] = None
        if self._enclosure is not None and not (refusal and "timed out" not in str(refusal)):
            try:
                seen = self._enclosure("ballCheckResult", {})
            except Exception:
                seen = {}
            if seen.get("checked"):
                found = {"found": bool(seen.get("found")), "seen": int(seen.get("seen") or 0)}
                position = seen.get("position") or {}
                if found["found"] and position:
                    found["position"] = {
                        "forwardCm": round(100 * float(position.get("z", 0)), 1),
                        "sideCm": round(100 * float(position.get("x", 0)), 1),
                        "belowCm": round(-100 * float(position.get("y", 0)), 1),
                    }
                    found["radiusPixels"] = seen.get("radiusPixels")
        if found is None:
            if refusal is not None:
                raise refusal
            found = {"found": bool(answer.get("ball_found")), "info": answer.get("ball_info")}
        with self._lock:
            self._ball_checks[number] = found
        return found

    def start_ball(self, camera: Any) -> Dict[str, Any]:
        number = _camera(camera)
        with self._lock:
            running = self._ball_runs.get(number)
            if running is not None and running.is_alive():
                return {"started": False, "running": True}
            self._ball_results.pop(number, None)
            path = "/api/calibration/auto/camera{}".format(number)
            base = self._base()

        def run() -> None:
            # PiTrac answers this only when the run ends, a minute or two
            # later; its progress meanwhile is read from its status.
            try:
                answer = self._request("POST", base + path, {}, timeout=BALL_TIMEOUT_SECONDS)
                result = {"ok": answer.get("status") == "success",
                          "message": str(answer.get("message") or "")}
            except ValueError as error:
                result = {"ok": False, "message": str(error)}
            with self._lock:
                self._ball_results[number] = result

        thread = threading.Thread(target=run, name="ball-calibration-{}".format(number), daemon=True)
        with self._lock:
            self._ball_runs[number] = thread
        thread.start()
        return {"started": True}

    def stop_measuring(self) -> Dict[str, Any]:
        """Stop PiTrac's measuring program, which calibration needs stopped."""

        return _refused(self._post("/api/pitrac/stop", {}, timeout=20))

    def start_measuring(self) -> Dict[str, Any]:
        """Start PiTrac's measuring program, which nothing else starts.

        PiTrac does not start it at power-on, and restarting its web service
        does not either. A program that exits at once is "failed", with a 200.
        """

        answer = _refused(self._post("/api/pitrac/start", {}, timeout=20))
        if answer.get("status") not in ("started", "already_running"):
            raise ValueError(str(answer.get("message") or "PiTrac did not start."))
        return answer
