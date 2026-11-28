"""Looking through PiTrac's cameras from the app.

The app relays PiTrac's own lens-calibration feed (/ws/distortion-feed). What
matters most is that the camera goes back to PiTrac: camera 2 is off the
strobe's trigger while a feed is open, so a feed left open is a PiTrac that
cannot measure. These run against a real websocket server playing PiTrac.
"""

import base64
import hashlib
import json
import socket
import struct
import threading
import time
from http import HTTPStatus
from pathlib import Path
from urllib.request import Request, urlopen

import pytest

from pitrac_easy_connect.companion import camera_feed
from pitrac_easy_connect.companion.camera_feed import CameraFeed, FeedClosed, WebSocket
from pitrac_easy_connect.companion.page import PAGE

JPEG_A = b"\xff\xd8camera-one-frame-a\xff\xd9"
JPEG_B = b"\xff\xd8" + b"x" * 70000 + b"\xff\xd9"   # needs the 64-bit length form


def _frame(opcode, payload, final=True):
    head = bytes([(0x80 if final else 0) | opcode])
    n = len(payload)
    if n < 126:
        head += bytes([n])
    elif n < 65536:
        head += bytes([126]) + struct.pack(">H", n)
    else:
        head += bytes([127]) + struct.pack(">Q", n)
    return head + payload


def _read_client_frame(conn):
    """One masked frame from the client, unmasked: (opcode, payload)."""

    def exact(n):
        data = b""
        while len(data) < n:
            chunk = conn.recv(n - len(data))
            if not chunk:
                raise ConnectionError("client went away")
            data += chunk
        return data

    first, second = exact(2)
    assert second & 0x80, "a client must mask what it sends"
    n = second & 0x7F
    if n == 126:
        n = struct.unpack(">H", exact(2))[0]
    elif n == 127:
        n = struct.unpack(">Q", exact(8))[0]
    mask = exact(4)
    payload = bytes(b ^ mask[i % 4] for i, b in enumerate(exact(n)))
    return first & 0x0F, payload


class FakePitrac:
    """A websocket server shaped like PiTrac's camera feed.

    `script(conn, request)` plays PiTrac's part after the handshake; what the
    client asked for and whether it closed are recorded.
    """

    def __init__(self, script, path="/ws/distortion-feed", accept=True):
        self.script = script
        self.path = path
        self.accept = accept
        self.requests = []
        self.closed = threading.Event()
        self.paths = []
        self._server = socket.socket()
        self._server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._server.bind(("127.0.0.1", 0))
        self._server.listen(4)
        self.port = self._server.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    @property
    def dashboard(self):
        return "http://127.0.0.1:{}".format(self.port)

    def _serve(self):
        while True:
            try:
                conn, _ = self._server.accept()
            except OSError:
                return
            threading.Thread(target=self._one, args=(conn,), daemon=True).start()

    def _one(self, conn):
        try:
            head = b""
            while b"\r\n\r\n" not in head:
                head += conn.recv(4096)
            lines = head.decode("latin-1").split("\r\n")
            self.paths.append(lines[0].split(" ")[1])
            headers = {k.strip().lower(): v.strip() for k, _, v in
                       (line.partition(":") for line in lines[1:] if line)}
            if not self.accept:
                conn.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
                return
            accept = base64.b64encode(hashlib.sha1(
                (headers["sec-websocket-key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()
            ).digest()).decode()
            conn.sendall((
                "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                "Connection: Upgrade\r\nSec-WebSocket-Accept: {}\r\n\r\n".format(accept)
            ).encode())
            opcode, payload = _read_client_frame(conn)
            assert opcode == 0x1
            self.requests.append(json.loads(payload))
            self.script(conn, self.requests[-1])
            # Whatever the script did, wait for the client to hang up: that
            # is PiTrac's cue to release the camera.
            conn.settimeout(10)
            while True:
                opcode, _ = _read_client_frame(conn)
                if opcode == 0x8:
                    break
        except (ConnectionError, OSError, socket.timeout):
            pass
        finally:
            self.closed.set()
            conn.close()

    def stop(self):
        self._server.close()


def _streaming(conn, request, frames=(JPEG_A, JPEG_B), forever=True):
    conn.sendall(_frame(0x1, json.dumps({"type": "metrics", "corners": 0, "blur": 0,
                                          "is_good": False}).encode()))
    for jpeg in frames:
        conn.sendall(_frame(0x2, jpeg))
    if forever:
        conn.settimeout(0.05)
        while True:
            try:
                opcode, _ = _read_client_frame(conn)
                if opcode == 0x8:
                    conn.sendall(_frame(0x8, b"\x03\xe8"))
                    raise ConnectionError("closed")
            except socket.timeout:
                conn.sendall(_frame(0x2, JPEG_A))
                time.sleep(0.03)


def _wait(predicate, seconds=5.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


# --- the websocket client --------------------------------------------------


def test_the_client_reads_pictures_of_every_size_and_asks_for_the_right_camera():
    pitrac = FakePitrac(lambda c, r: _streaming(c, r, forever=False))
    try:
        ws = WebSocket("ws://127.0.0.1:{}/ws/distortion-feed".format(pitrac.port))
        ws.send_text(json.dumps({"camera": "camera2"}))
        assert ws.receive()[0] == 0x1
        assert ws.receive() == (0x2, JPEG_A)
        assert ws.receive() == (0x2, JPEG_B)
        ws.close()
        assert pitrac.closed.wait(3)
        assert pitrac.requests == [{"camera": "camera2"}]
        assert pitrac.paths == ["/ws/distortion-feed"]
    finally:
        pitrac.stop()


def test_a_picture_split_across_frames_is_put_back_together_and_pings_answered():
    def script(conn, request):
        conn.sendall(_frame(0x2, JPEG_A[:5], final=False))
        conn.sendall(_frame(0x9, b"hi"))
        conn.sendall(_frame(0x0, JPEG_A[5:]))
        opcode, payload = _read_client_frame(conn)
        assert (opcode, payload) == (0xA, b"hi")
        conn.sendall(_frame(0x2, b"after-pong"))

    pitrac = FakePitrac(script)
    try:
        ws = WebSocket("ws://127.0.0.1:{}/x".format(pitrac.port))
        ws.send_text("{}")
        assert ws.receive() == (0x2, JPEG_A)
        assert ws.receive() == (0x2, b"after-pong")
        ws.close()
    finally:
        pitrac.stop()


def test_an_older_pitrac_without_the_feed_is_said_plainly():
    pitrac = FakePitrac(lambda c, r: None, accept=False)
    try:
        with pytest.raises(FeedClosed, match="does not offer a camera feed"):
            WebSocket("ws://127.0.0.1:{}/ws/distortion-feed".format(pitrac.port))
    finally:
        pitrac.stop()


def test_an_oversized_message_is_refused_rather_than_buffered(monkeypatch):
    monkeypatch.setattr(camera_feed, "MAX_MESSAGE_BYTES", 1000)

    def script(conn, request):
        conn.sendall(bytes([0x82, 127]) + struct.pack(">Q", 10 ** 9))

    pitrac = FakePitrac(script)
    try:
        ws = WebSocket("ws://127.0.0.1:{}/x".format(pitrac.port))
        ws.send_text("{}")
        with pytest.raises(FeedClosed, match="too large"):
            ws.receive()
        ws.close()
    finally:
        pitrac.stop()


def test_the_feed_address_is_pitracs_own_server():
    assert camera_feed.feed_url("http://10.0.0.201:8080") == "ws://10.0.0.201:8080/ws/distortion-feed"
    with pytest.raises(ValueError):
        camera_feed.feed_url("")


# --- the feed: open only while someone looks -------------------------------


def test_pictures_arrive_and_the_feed_is_live():
    pitrac = FakePitrac(_streaming)
    feed = CameraFeed(pitrac.dashboard, 1).start()
    try:
        assert _wait(lambda: feed.latest()[0] is not None)
        jpeg, info = feed.latest()
        assert info["state"] == "live" and info["camera"] == 1 and info["frame"] >= 1
        assert pitrac.requests == [{"camera": "camera1"}]
        # Nothing newer than what the page already has: no picture, just state.
        assert feed.latest(after=10 ** 6)[0] is None
    finally:
        feed.stop()
        pitrac.stop()
    assert pitrac.closed.wait(3), "the camera was not handed back to PiTrac"


def test_the_camera_goes_back_to_pitrac_when_nobody_asks_for_pictures():
    pitrac = FakePitrac(_streaming)
    feed = CameraFeed(pitrac.dashboard, 2, idle_seconds=0.4).start()
    try:
        assert _wait(lambda: feed.info()["state"] == "live")
        # No more asking: a closed window, another tab, a sleeping computer.
        assert pitrac.closed.wait(4), "the feed stayed open with nobody looking"
        assert _wait(lambda: not feed.running)
        assert feed.info()["state"] == "stopped"
    finally:
        feed.stop()
        pitrac.stop()


def test_pitracs_refusal_is_said_in_terms_of_the_chosen_camera():
    def busy(conn, request):
        conn.sendall(_frame(0x1, json.dumps(
            {"error": "Camera 1 is already in use by lens calibration feed"}).encode()))

    pitrac = FakePitrac(busy)
    feed = CameraFeed(pitrac.dashboard, 2).start()
    try:
        assert _wait(lambda: feed.info()["state"] == "failed")
        error = feed.info()["error"]
        assert "Camera 2 is in use" in error and "lens calibration feed" in error
    finally:
        feed.stop()
        pitrac.stop()


def test_a_camera_pitrac_cannot_open_names_the_likely_reason():
    def cannot(conn, request):
        conn.sendall(_frame(0x1, json.dumps({"error": "Cannot open camera 0"}).encode()))

    pitrac = FakePitrac(cannot)
    feed = CameraFeed(pitrac.dashboard, 1).start()
    try:
        assert _wait(lambda: feed.info()["state"] == "failed")
        error = feed.info()["error"]
        assert error.startswith("Camera 1 could not be opened")
        assert "measuring shots" in error
    finally:
        feed.stop()
        pitrac.stop()


def test_a_camera_that_never_sends_a_picture_fails_instead_of_spinning():
    pitrac = FakePitrac(lambda conn, request: time.sleep(5))
    feed = CameraFeed(pitrac.dashboard, 1, first_frame_seconds=0.5).start()
    try:
        assert _wait(lambda: feed.info()["state"] == "failed", 4)
        assert "did not send a picture" in feed.info()["error"]
    finally:
        feed.stop()
        pitrac.stop()


def test_no_pitrac_at_all_fails_plainly():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    feed = CameraFeed("http://127.0.0.1:{}".format(port), 1).start()
    try:
        assert _wait(lambda: feed.info()["state"] == "failed")
        assert "did not answer" in feed.info()["error"]
    finally:
        feed.stop()


def test_only_cameras_one_and_two_exist():
    with pytest.raises(ValueError):
        CameraFeed("http://127.0.0.1:1", 3)


# --- the service: one camera at a time, closed on disconnect --------------


class _Link:
    connected = True
    host = "127.0.0.1"

    def stop(self):
        pass


@pytest.fixture
def service(tmp_path):
    from pitrac_easy_connect.companion.service import CompanionService

    made = CompanionService(config_path=tmp_path / "c.json", discovery_port=0,
                            startup_update_check=False)
    yield made
    made.close()


def _linked(service, pitrac):
    service._link = _Link()
    service._pi_status = {"dashboardUrl": pitrac.dashboard}


def test_nothing_is_opened_without_a_connected_pitrac(service):
    with pytest.raises(ValueError, match="Connect to PiTrac"):
        service.camera_view(1)
    assert service.camera_frame(0) == (None, {"state": "stopped", "camera": None, "frame": 0})


def test_switching_cameras_hands_the_first_back_before_the_second(service):
    first, second = FakePitrac(_streaming), FakePitrac(_streaming)
    try:
        _linked(service, first)
        assert service.camera_view(1)["camera"] == 1
        assert _wait(lambda: service.camera_frame(0)[0] is not None)
        # Same camera again: kept, not reopened.
        service.camera_view("1")
        assert len(first.requests) == 1
        _linked(service, second)
        service.camera_view(2)
        assert first.closed.wait(3), "camera 1 stayed open after switching"
        assert _wait(lambda: service.camera_frame(0)[1].get("camera") == 2)
        assert second.requests == [{"camera": "camera2"}]
    finally:
        service.stop_camera_view()
        first.stop()
        second.stop()


def test_stopping_and_disconnecting_both_hand_the_camera_back(service):
    pitrac = FakePitrac(_streaming)
    try:
        _linked(service, pitrac)
        service.camera_view(2)
        assert _wait(lambda: service.camera_frame(0)[0] is not None)
        assert service.camera_view(None) == {"state": "stopped", "camera": None}
        assert pitrac.closed.wait(3)

        pitrac.closed.clear()
        _linked(service, pitrac)
        service.camera_view(1)
        assert _wait(lambda: service.camera_frame(0)[0] is not None)
        service.disconnect()
        assert pitrac.closed.wait(3), "disconnecting left a camera open"
    finally:
        pitrac.stop()


def test_a_switch_opens_the_new_camera_once_however_often_it_is_asked(service):
    """Found on the real enclosure: while camera 2 was closing, the page asked
    for a picture, heard "stopped", and asked for camera 1 again -- two feeds
    for camera 1, and PiTrac could open only one of them."""

    first, second = FakePitrac(_streaming), FakePitrac(_streaming)
    try:
        _linked(service, first)
        service.camera_view(2)
        assert _wait(lambda: service.camera_frame(0)[0] is not None)
        _linked(service, second)
        heard = []
        asking = threading.Event()

        def page_polling():
            while not asking.is_set():
                heard.append(service.camera_frame(0)[1])
                time.sleep(0.005)

        poller = threading.Thread(target=page_polling)
        poller.start()
        requests = [threading.Thread(target=service.camera_view, args=(1,)) for _ in range(3)]
        for thread in requests:
            thread.start()
        for thread in requests:
            thread.join(10)
        assert _wait(lambda: service.camera_frame(0)[0] is not None)
        asking.set()
        poller.join(5)
        time.sleep(0.3)
        assert second.requests == [{"camera": "camera1"}], "camera 1 was opened more than once"
        during = [h for h in heard if h.get("camera") != 2]
        assert all(h["state"] != "stopped" for h in during), during
        # The "opening" window can be a few milliseconds on a fast machine,
        # shorter than this polls; what matters is above, and that nothing
        # heard about camera 1 said it had stopped.
        assert any(h.get("camera") == 1 and h["state"] in ("opening", "live") for h in heard)
    finally:
        service.stop_camera_view()
        first.stop()
        second.stop()


@pytest.mark.parametrize("camera", [3, "two", -1])
def test_unknown_cameras_are_refused(service, camera):
    with pytest.raises(ValueError, match="camera 1 and camera 2"):
        service.camera_view(camera)


# --- the local server ------------------------------------------------------


@pytest.fixture
def server(service):
    from pitrac_easy_connect.companion.web import CompanionHTTPServer

    httpd = CompanionHTTPServer(("127.0.0.1", 0), service)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield "http://127.0.0.1:{}".format(httpd.server_address[1])
    httpd.shutdown()
    httpd.server_close()


def _get(url, guarded=True):
    request = Request(url, headers={"X-PiTrac-App": "1"} if guarded else {})
    try:
        with urlopen(request, timeout=5) as response:
            return response.status, dict(response.headers), response.read()
    except Exception as error:
        return error.code, dict(error.headers), error.read()


def test_pictures_are_not_given_to_other_websites(server):
    status, _, _ = _get(server + "/api/camera-frame", guarded=False)
    assert status == HTTPStatus.FORBIDDEN


def test_a_picture_comes_back_as_jpeg_with_its_number(service, server):
    pitrac = FakePitrac(_streaming)
    try:
        _linked(service, pitrac)
        service.camera_view(1)
        assert _wait(lambda: service.camera_frame(0)[0] is not None)
        status, headers, body = _get(server + "/api/camera-frame?after=0")
        assert status == 200 and headers["Content-Type"] == "image/jpeg"
        assert body.startswith(b"\xff\xd8")
        assert headers["X-Camera-Number"] == "1"
        number = int(headers["X-Camera-Frame"])
        assert number >= 1
        # Nothing newer: the view's state, as JSON.
        status, headers, body = _get(server + "/api/camera-frame?after=999999")
        assert headers["Content-Type"].startswith("application/json")
        assert json.loads(body)["state"] == "live"
        status, _, _ = _get(server + "/api/camera-frame?after=nonsense")
        assert status == 200
    finally:
        service.stop_camera_view()
        pitrac.stop()


# --- the page --------------------------------------------------------------


def _script():
    return PAGE.split("<script>", 1)[1]


def test_the_cameras_tab_exists_and_offers_both_cameras():
    assert '<button data-pane="cameras">Cameras</button>' in PAGE
    assert 'id="pane-cameras"' in PAGE
    assert 'data-cam="1"' in PAGE and 'data-cam="2"' in PAGE


def test_the_page_lets_the_camera_go_when_it_stops_looking():
    script = _script()
    # Leaving the tab closes the camera at once rather than waiting it out.
    assert 'if(leaving==="cameras" && name!=="cameras") camRelease();' in script
    assert 'api("/api/camera-view",{camera:null})' in script
    # Asking only while the tab shows in a visible window is what lets the
    # feed close itself when the window is hidden or the computer sleeps.
    assert 'pane==="cameras" && !document.hidden' in script
    assert "if(document.hidden) camRelease(); else camOpen(CAM.camera);" in script


def test_pictures_are_fetched_through_the_guarded_api_not_from_the_enclosure():
    script = _script()
    assert 'fetch("/api/camera-frame?after="+CAM.frame, apiOptions())' in script
    # Drawn on a canvas: the page's image policy is not loosened for it.
    assert "createImageBitmap" in script and "camCanvas" in PAGE


def test_a_failed_camera_stops_asking_until_chosen_again():
    script = _script()
    assert "CAM.camera && !CAM.failed" in script
    assert 'if(info.state==="failed") camFail(info.error);' in script


def test_the_page_says_why_a_camera_looks_black():
    assert "infrared filter sees only the strobe" in _script()
