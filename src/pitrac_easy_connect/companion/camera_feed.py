"""A live picture from one of PiTrac's cameras, for aiming and focusing them.

PiTrac's own web server already streams a camera for its lens calibration, at
/ws/distortion-feed: one JPEG per websocket message, about fifteen a second,
taken at the exposure PiTrac measures with. Using that feed rather than
running the camera from here matters for two reasons:

- Camera 2 normally waits for the strobe's trigger and shows nothing without
  it. PiTrac switches it to free-running while a feed is open and back to
  triggered when the feed closes; a program running the camera itself would
  leave it in whichever state it found or left it.
- PiTrac refuses a second user of a camera that is already open, so this view
  and PiTrac's own calibration cannot fight over one.

The cost is that a feed holds the camera. So a feed runs only while the page
keeps asking for frames, and closes on its own a few seconds after it stops --
a closed window, another tab, or a sleeping computer all give the camera back.

The app ships without dependencies, so the websocket client is the small part
of RFC 6455 that this needs: a client handshake, masked text frames out, and
text, binary, ping and close frames in.
"""

import base64
import hashlib
import json
import os
import socket
import struct
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple
from urllib.parse import urlparse

from ..common import jsontext

FEED_PATH = "/ws/distortion-feed"

#: Far larger than one frame: PiTrac sends 960-pixel JPEGs of 50-150 kB.
MAX_MESSAGE_BYTES = 4 * 1024 * 1024
#: The page asks every ~70 ms while the tab is open; this long without asking
#: means nobody is looking, and the camera goes back to PiTrac.
IDLE_SECONDS = 5.0
#: Opening a camera starts rpicam-vid, which takes a few seconds on a Pi 5.
FIRST_FRAME_SECONDS = 20.0
#: Once frames are flowing, this long without one means the feed has died.
STALL_SECONDS = 8.0

_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

OPENING, LIVE, STOPPED, FAILED = "opening", "live", "stopped", "failed"


class FeedClosed(Exception):
    """The other end closed the websocket, or it could not be opened."""


class WebSocket:
    """Just enough of a websocket client to read PiTrac's camera feed."""

    def __init__(self, url: str, timeout: float = 5.0) -> None:
        parsed = urlparse(url)
        if parsed.scheme != "ws" or not parsed.hostname:
            raise FeedClosed("Not a ws:// address: {}".format(url))
        host, port = parsed.hostname, parsed.port or 80
        path = (parsed.path or "/") + ("?" + parsed.query if parsed.query else "")
        self._buffer = bytearray()
        try:
            self._sock = socket.create_connection((host, port), timeout=timeout)
        except OSError as exc:
            raise FeedClosed("PiTrac did not answer at {}:{} ({})".format(host, port, exc)) from exc
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = (
            "GET {} HTTP/1.1\r\n"
            "Host: {}:{}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            "Sec-WebSocket-Key: {}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        ).format(path, host, port, key)
        try:
            self._sock.sendall(request.encode("ascii"))
            head = self._read_head()
        except (OSError, FeedClosed):
            self.close()
            raise
        status_line, _, rest = head.partition("\r\n")
        headers = {}
        for line in rest.split("\r\n"):
            name, _, value = line.partition(":")
            headers[name.strip().lower()] = value.strip()
        expected = base64.b64encode(
            hashlib.sha1((key + _GUID).encode("ascii")).digest()
        ).decode("ascii")
        if " 101 " not in status_line + " " or headers.get("sec-websocket-accept") != expected:
            self.close()
            raise FeedClosed("PiTrac does not offer a camera feed ({})".format(status_line))

    def settimeout(self, seconds: float) -> None:
        self._sock.settimeout(seconds)

    def _read_head(self) -> str:
        while b"\r\n\r\n" not in self._buffer:
            if len(self._buffer) > 16384:
                raise FeedClosed("PiTrac's answer was not a websocket handshake")
            chunk = self._sock.recv(4096)
            if not chunk:
                raise FeedClosed("PiTrac closed the connection during the handshake")
            self._buffer.extend(chunk)
        head, _, rest = bytes(self._buffer).partition(b"\r\n\r\n")
        self._buffer = bytearray(rest)
        return head.decode("latin-1")

    def _frame_ready(self) -> Optional[Tuple[bool, int, bytes]]:
        """One whole frame from the buffer, or None if it has not all arrived."""

        while True:
            if len(self._buffer) >= 2:
                first, second = self._buffer[0], self._buffer[1]
                length, offset = second & 0x7F, 2
                if length == 126:
                    offset = 4
                elif length == 127:
                    offset = 10
                masked = bool(second & 0x80)
                if len(self._buffer) >= offset:
                    if length == 126:
                        length = struct.unpack(">H", bytes(self._buffer[2:4]))[0]
                    elif length == 127:
                        length = struct.unpack(">Q", bytes(self._buffer[2:10]))[0]
                    if length > MAX_MESSAGE_BYTES:
                        raise FeedClosed("PiTrac sent a frame too large to be a picture")
                    mask_at = offset
                    offset += 4 if masked else 0
                    if len(self._buffer) >= offset + length:
                        payload = bytes(self._buffer[offset:offset + length])
                        if masked:
                            mask = bytes(self._buffer[mask_at:mask_at + 4])
                            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
                        del self._buffer[:offset + length]
                        return bool(first & 0x80), first & 0x0F, payload
            chunk = self._sock.recv(65536)
            if not chunk:
                raise FeedClosed("PiTrac closed the camera feed.")
            self._buffer.extend(chunk)

    def receive(self) -> Tuple[int, bytes]:
        """The next message as (opcode, payload): 1 for text, 2 for binary.

        Raises socket.timeout when nothing arrives in time; FeedClosed when
        the feed ends.
        """

        opcode, parts, size = None, [], 0
        while True:
            final, kind, payload = self._frame_ready()
            if kind == 0x8:
                self._send(0x8, payload[:2])
                raise FeedClosed("PiTrac closed the camera feed.")
            if kind == 0x9:
                self._send(0xA, payload)
                continue
            if kind == 0xA:
                continue
            if kind != 0x0:
                opcode, parts, size = kind, [], 0
            elif opcode is None:
                raise FeedClosed("PiTrac sent a continuation with nothing to continue")
            parts.append(payload)
            size += len(payload)
            if size > MAX_MESSAGE_BYTES:
                raise FeedClosed("PiTrac sent a message too large to be a picture")
            if final:
                return opcode, b"".join(parts)

    def send_text(self, text: str) -> None:
        self._send(0x1, text.encode("utf-8"))

    def _send(self, opcode: int, payload: bytes) -> None:
        # A client must mask everything it sends (RFC 6455 5.3).
        header = bytes([0x80 | opcode])
        length = len(payload)
        if length < 126:
            header += bytes([0x80 | length])
        elif length < 65536:
            header += bytes([0x80 | 126]) + struct.pack(">H", length)
        else:
            header += bytes([0x80 | 127]) + struct.pack(">Q", length)
        mask = os.urandom(4)
        body = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self._sock.sendall(header + mask + body)

    def close(self) -> None:
        try:
            self._send(0x8, struct.pack(">H", 1000))
        except Exception:
            pass
        try:
            self._sock.close()
        except Exception:
            pass


def feed_url(dashboard_url: str) -> str:
    """ws://host:port/ws/distortion-feed for PiTrac's http://host:port."""

    parsed = urlparse(dashboard_url)
    if parsed.scheme not in ("http", "ws") or not parsed.netloc:
        raise ValueError("No PiTrac address to open a camera from")
    return "ws://{}{}".format(parsed.netloc, FEED_PATH)


def _plain(message: str, camera: int) -> str:
    """PiTrac's own wording, said in terms of the camera the person chose.

    PiTrac numbers sensors from 0 in its errors while calling them camera 1
    and camera 2 everywhere else, so "Cannot open camera 0" is camera 1.
    """

    text = str(message or "")
    if "already in use" in text:
        by = text.rsplit(" by ", 1)[-1] if " by " in text else "another part of PiTrac"
        return ("Camera {} is in use by PiTrac's {}. Close that in PiTrac's "
                "dashboard, then look again.".format(camera, by))
    if "Cannot open camera" in text or "Could not read" in text:
        return ("Camera {} could not be opened. While PiTrac is measuring shots it "
                "holds both cameras; stop it in PiTrac's dashboard to look through "
                "them.".format(camera))
    return text or "PiTrac stopped sending camera {}.".format(camera)


class CameraFeed:
    """Camera 1 or 2, kept open for as long as somebody keeps looking."""

    def __init__(
        self,
        dashboard_url: str,
        camera: int,
        connect: Callable[..., Any] = WebSocket,
        clock: Callable[[], float] = time.monotonic,
        idle_seconds: float = IDLE_SECONDS,
        first_frame_seconds: float = FIRST_FRAME_SECONDS,
        stall_seconds: float = STALL_SECONDS,
    ) -> None:
        if camera not in (1, 2):
            raise ValueError("PiTrac has camera 1 and camera 2")
        self.camera = camera
        self._url = feed_url(dashboard_url)
        self._connect = connect
        self._clock = clock
        self._idle = idle_seconds
        self._first_frame = first_frame_seconds
        self._stall = stall_seconds
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._state = OPENING
        self._error: Optional[str] = None
        self._jpeg: Optional[bytes] = None
        self._number = 0
        self._metrics: Dict[str, Any] = {}
        self._asked = clock()
        self._started = clock()
        self._frame_times = []
        self._thread = threading.Thread(
            target=self._run, name="camera-feed-{}".format(camera), daemon=True
        )

    def start(self) -> "CameraFeed":
        self._thread.start()
        return self

    def stop(self, wait: float = 3.0) -> None:
        self._stop.set()
        if self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(wait)

    @property
    def running(self) -> bool:
        return self._thread.is_alive()

    def info(self) -> Dict[str, Any]:
        with self._lock:
            times = self._frame_times
            fps = (len(times) - 1) / (times[-1] - times[0]) if len(times) > 1 and times[-1] > times[0] else 0.0
            return {
                "camera": self.camera,
                "state": self._state,
                "error": self._error,
                "frame": self._number,
                "fps": round(fps, 1),
                "metrics": dict(self._metrics),
            }

    def latest(self, after: int = 0) -> Tuple[Optional[bytes], Dict[str, Any]]:
        """The newest picture if it is newer than `after`, and the feed's state.

        Asking is what keeps the feed open.
        """

        with self._lock:
            self._asked = self._clock()
            jpeg = self._jpeg if self._number > after else None
        return jpeg, self.info()

    def _set(self, state: str, error: Optional[str] = None) -> None:
        with self._lock:
            if self._state in (STOPPED, FAILED):
                return
            self._state = state
            if error:
                self._error = error

    def _run(self) -> None:
        stream = None
        try:
            stream = self._connect(self._url, timeout=8.0)
            stream.send_text(json.dumps({"camera": "camera{}".format(self.camera)}))
            stream.settimeout(0.5)
            last_frame = None
            while not self._stop.is_set():
                now = self._clock()
                with self._lock:
                    idle = now - self._asked > self._idle
                if idle:
                    break
                if last_frame is None and now - self._started > self._first_frame:
                    raise FeedClosed("Camera {} did not send a picture.".format(self.camera))
                if last_frame is not None and now - last_frame > self._stall:
                    raise FeedClosed("Camera {} stopped sending pictures.".format(self.camera))
                try:
                    opcode, payload = stream.receive()
                except socket.timeout:
                    continue
                if opcode == 0x2:
                    last_frame = self._clock()
                    with self._lock:
                        self._jpeg = payload
                        self._number += 1
                        self._frame_times = (self._frame_times + [last_frame])[-15:]
                        if self._state == OPENING:
                            self._state = LIVE
                elif opcode == 0x1:
                    try:
                        message = jsontext.loads(payload.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError):
                        continue
                    if not isinstance(message, dict):
                        continue
                    if message.get("error"):
                        raise FeedClosed(_plain(message["error"], self.camera))
                    if message.get("type") == "metrics":
                        with self._lock:
                            self._metrics = {
                                k: message[k] for k in ("corners", "blur", "is_good") if k in message
                            }
            self._set(STOPPED)
        except FeedClosed as exc:
            self._set(FAILED, str(exc))
        except (OSError, ValueError) as exc:
            self._set(FAILED, "Camera {} could not be shown: {}".format(self.camera, exc))
        finally:
            if stream is not None:
                # Closing is what tells PiTrac to release the camera and put
                # camera 2 back on the strobe's trigger.
                stream.close()
            with self._lock:
                if self._state in (OPENING, LIVE):
                    self._state = STOPPED
