"""Reading PiTrac's ball check from its log (PitracInstallation.ball_check_result).

The lines are copied from a real enclosure's check: a ball teed about 53 cm in
front of camera 1, found five times a second, which PiTrac's own check
reported as "Calibration timed out after 30 seconds".
"""

import os
import time

import pytest

from pitrac_easy_connect.pi.pitrac import PitracInstallation

HEADER = (
    "[2026-11-28 16:17:48.990175] (0x00007fff7570baa0) [info] "
    "Running in kCamera1BallLocation or kCamera2BallLocation mode.\n"
    "[2026-11-28 16:17:48.995209] (0x00007fff7570baa0) [info] Club type set to Driver\n"
)
FOUND = [
    "[2026-11-28 16:18:18.259615] (0x00007fff7570baa0) [info] Found Ball - (X, Y, Z) (in cm): "
    "0.015566, -0.251004, 0.534781. Radius: 60.750000\n",
    "[2026-11-28 16:18:18.684876] (0x00007fff7570baa0) [info] Found Ball - (X, Y, Z) (in cm): "
    "0.015635, -0.251723, 0.537140. Radius: 60.500000\n",
]
TILES = "\tmax_tile_size (640, 3072)\n[2026-11-28 16:18:18.812544] [info] tile_pipeline: Made 3x1 tiles\n"


@pytest.fixture
def pitrac(tmp_path):
    config = tmp_path / ".pitrac" / "config"
    config.mkdir(parents=True)
    (tmp_path / ".pitrac" / "logs").mkdir()
    return PitracInstallation(api=object(), config_dir=config, images_dir=tmp_path / "images")


def _log(pitrac, name, text, age=5.0):
    path = pitrac.config_dir.parent / "logs" / name
    path.write_text(text)
    stamp = time.time() - age
    os.utime(path, (stamp, stamp))
    return path


def test_a_ball_seen_by_the_check_is_found_with_its_position(pitrac):
    _log(pitrac, "test_2026-11-28_16-17-48.0.log", HEADER + TILES + FOUND[0] + TILES + FOUND[1])
    result = pitrac.ball_check_result()
    assert result["checked"] is True and result["found"] is True and result["seen"] == 2
    # The last sighting; the values are metres whatever PiTrac's label says.
    assert result["position"] == {"x": 0.015635, "y": -0.251723, "z": 0.53714}
    assert result["radiusPixels"] == 60.5


def test_a_check_that_saw_nothing_says_so(pitrac):
    _log(pitrac, "test_2026-11-28_16-16-28.0.log", HEADER + TILES * 50)
    assert pitrac.ball_check_result() == {
        "checked": True, "found": False, "seen": 0, "log": "test_2026-11-28_16-16-28.0.log"}


def test_only_a_ball_checks_log_is_read(pitrac):
    """A shot or a calibration also writes test_*.log; their sightings are not
    an answer to "can it see the ball"."""

    _log(pitrac, "test_2026-11-28_16-20-00.0.log", "[info] Running in kCamera1AutoCalibrate mode\n" + FOUND[0], age=1)
    _log(pitrac, "test_2026-11-28_16-17-48.0.log", HEADER + TILES, age=10)
    result = pitrac.ball_check_result()
    assert result["log"] == "test_2026-11-28_16-17-48.0.log" and result["found"] is False


def test_an_old_check_is_not_taken_for_this_one(pitrac):
    _log(pitrac, "test_2026-11-28_10-00-00.0.log", HEADER + FOUND[0], age=3600)
    assert pitrac.ball_check_result() == {"checked": False}


def test_no_logs_at_all(tmp_path):
    pitrac = PitracInstallation(api=object(), config_dir=tmp_path / "nowhere" / "config",
                                images_dir=tmp_path)
    assert pitrac.ball_check_result() == {"checked": False}


def test_the_enclosure_answers_the_command():
    import inspect

    from pitrac_easy_connect.pi.service import PiService

    source = inspect.getsource(PiService._commands)
    assert '"ballCheckResult": lambda a: self.pitrac.ball_check_result()' in source
