"""A silent enclosure is a gone enclosure.

Seen on a real one: it was switched off and on again, which closes nothing,
and the app went on showing it as "connected now" -- with its old checks and
"synchronized" -- because an idle link only listens, and never noticed the
once-a-second pings had stopped.
"""

import threading
import time

import pytest

from pitrac_easy_connect.common import link
from pitrac_easy_connect.companion.link_client import CompanionLinkClient


class SilentStream:
    """A connection whose far end has gone: nothing ever arrives."""

    def receive(self, timeout=None):
        time.sleep(min(timeout or 0.05, 0.05))
        raise TimeoutError

    def send(self, frame):
        pass


def client():
    made = CompanionLinkClient("127.0.0.1", 9, "pairing", "secret", "0.10.6", "Den PC",
                               on_shot=lambda *a: {})
    made.silence_seconds = 0.3
    return made


def test_a_link_that_goes_silent_is_dropped():
    c = client()
    began = time.monotonic()
    with pytest.raises(link.LinkError):
        c._pump(SilentStream())
    assert time.monotonic() - began < 2


def test_silence_while_a_command_is_answered_is_not_a_dead_link():
    c = client()
    c._pending_commands[1] = (threading.Event(), [])
    outcome = {}

    def pump():
        try:
            c._pump(SilentStream())
        except link.LinkError as exc:
            outcome["dropped"] = exc

    worker = threading.Thread(target=pump, daemon=True)
    worker.start()
    time.sleep(0.8)
    assert "dropped" not in outcome, "a busy enclosure was taken for a gone one"
    c._pending_commands.clear()
    worker.join(2)
    assert "dropped" in outcome


def test_a_quiet_link_is_kept_while_pings_arrive():
    c = client()
    pings = iter([{"type": "ping", "at": 1.0}] * 12)

    class Pinging(SilentStream):
        def receive(self, timeout=None):
            time.sleep(0.1)
            try:
                return next(pings)
            except StopIteration:
                c._stop.set()
                raise TimeoutError

    c._pump(Pinging())  # returns because of _stop, not a LinkError


def test_silence_while_joining_a_network_means_it_has_moved():
    """Waiting the command out took as long as PiTrac waits to be followed."""

    c = client()
    c.connected, c._stream = True, SilentStream()
    outcome = {}

    def ask():
        outcome["answer"] = c.call("joinNetwork", {}, timeout=30)

    asking = threading.Thread(target=ask, daemon=True)
    asking.start()
    while not c._pending_commands:
        time.sleep(0.01)
    began = time.monotonic()
    with pytest.raises(link.LinkError):
        c._pump(c._stream)
    c._mark_disconnected()
    asking.join(2)
    assert outcome == {"answer": None} and time.monotonic() - began < 2


def test_only_what_pitrac_answers_pings_through_may_be_cut_short():
    from pitrac_easy_connect.companion.link_client import MOVES_AWAY
    from pitrac_easy_connect.pi.service import SLOW_COMMANDS

    assert MOVES_AWAY <= SLOW_COMMANDS
