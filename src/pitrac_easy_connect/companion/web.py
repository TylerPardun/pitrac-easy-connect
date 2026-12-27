"""The Companion's guarded local web server.

The listener is bound to loopback, keeping the residence network out. Every API
request also requires the application header and a same-origin browser context,
keeping unrelated websites from reading or changing Easy-Connect state.
"""

import json
import re
import secrets
from importlib import resources
import threading
from collections import Counter
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict
from urllib.parse import parse_qs, urlparse

from ..common import jsontext
from ..common.errors import EasyConnectError
from .page import PAGE
from .service import CompanionService

GUARD_HEADER = "X-PiTrac-App"
#: Loopback only, by name or address. Anything else is somebody pointing
#: their own hostname at this machine.
_ALLOWED_HOST = re.compile(r"^(localhost|127(\.\d+){3}|\[::1\])(:\d+)?$")
#: The enclosure's portal has had one of these from the start; this window did
#: not, which mattered when a discovery reply could put an event handler into
#: the page (see tests/test_untrusted_text_escaping.py). The escaping is the
#: fix for that; this is the second lock.
#:
#: What it can pin down, it pins: no script may be loaded from anywhere, and
#: connect-src 'self' means injected script cannot post what it finds to
#: another host. What it cannot pin down is the enclosure, whose address is
#: whatever the router gave it, so images and frames have to allow http at
#: large. That leaves an image URL as an exfiltration channel, which is the
#: reason to serve those pictures through this program rather than straight
#: from the enclosure -- worth doing, and a bigger change than this one.
#:
#: script-src has to allow inline because the page is inline, so this cannot
#: stop an injected handler on its own. Escaping does that.
#:
#: One consequence worth knowing before it surprises somebody: allowing
#: inline without 'unsafe-eval' means eval() is refused, and pywebview's
#: evaluate_js is built on eval. Nothing here drives the page from Python
#: -- window.py only opens a window at a URL and listens for native
#: events -- so this costs the app nothing today, and it is a property
#: worth keeping: script that got in cannot eval more. Anything that
#: later wants evaluate_js has to weigh that against loosening this.
CONTENT_SECURITY_POLICY = (
    "default-src 'none'; "
    "style-src 'unsafe-inline'; "
    "script-src 'unsafe-inline'; "
    "connect-src 'self'; "
    "img-src 'self' data: http:; "
    "frame-src http:; "
    "form-action 'none'; "
    "frame-ancestors 'none'; "
    "base-uri 'none'"
)

MAX_BODY_BYTES = 64 * 1024
MAX_RESTORE_BYTES = 9 * 1024 * 1024


class CompanionHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    # The default is five, and the page asks for more than that at once. macOS
    # resets what does not fit, which reaches the page as a failed request.
    request_queue_size = 64
    # Not allow_reuse_address: on Windows that lets a second copy of the app
    # take the port from the copy already running, so opening it twice would
    # break the first one silently. See common.link.claim_port.
    allow_reuse_address = False

    def server_bind(self):
        from ..common.link import claim_port

        claim_port(self.socket)
        super().server_bind()

    def __init__(self, address, service: CompanionService):
        self.service = service
        # A second app process may ask this instance to raise its existing
        # window. The token is handed only to a guarded loopback caller and
        # prevents an unrelated listener that happens to resemble our status
        # response from being treated as Easy-Connect.
        self.instance_token = secrets.token_urlsafe(32)
        self._request_counts: Counter = Counter()
        self._request_lock = threading.Lock()
        #: Set when the user asks the program to stop from the page.
        self.stopped = __import__("threading").Event()
        super().__init__(address, CompanionHandler)

    def record_api_request(self, method: str, path: str) -> None:
        with self._request_lock:
            self._request_counts["{} {}".format(method, path)] += 1

    def request_counts(self) -> Dict[str, int]:
        with self._request_lock:
            return dict(self._request_counts)

    def request_stop(self) -> None:
        self.stopped.set()
        self.service.close_native_window()
        self.shutdown()


class CompanionHandler(BaseHTTPRequestHandler):
    server: CompanionHTTPServer
    server_version = "PiTracEasyConnect"
    sys_version = ""

    def do_GET(self) -> None:
        if not self._host_allowed():
            return
        path = urlparse(self.path).path
        if path == "/links-course.jpg":
            body = resources.files(__package__).joinpath("links-course.jpg").read_bytes()
            self._headers("image/jpeg", len(body), HTTPStatus.OK)
            self.wfile.write(body)
            return
        if path in ("/", "/index.html"):
            self._html(PAGE)
            return
        # Every API read is guarded too. Status, shot history, range data, and
        # backups all disclose local application state; a website must not be
        # able to fetch any of them merely because it can name loopback.
        if path.startswith("/api/"):
            if not self._request_allowed():
                return
            self.server.record_api_request("GET", path)
        if path == "/api/status":
            self._guarded(self.server.service.status)
            return
        if path == "/api/raw-shots":
            self._guarded(self.server.service.raw_shots)
            return
        if path == "/api/range":
            self._guarded(lambda: self.server.service.poll_range(self.headers.get("X-PiTrac-Range", "")))
            return
        if path == "/api/backup":
            self._download_backup()
            return
        if path == "/api/calibration-status":
            self._guarded(self.server.service.calibration_status)
            return
        if path == "/api/camera-frame":
            self._camera_frame()
            return
        if path == "/api/instance":
            self._json(
                HTTPStatus.OK,
                {
                    "application": "PiTrac Easy-Connect",
                    "instanceToken": self.server.instance_token,
                },
            )
            return
        if path == "/api/page-check":
            self._json(
                HTTPStatus.OK,
                {
                    "requests": self.server.request_counts(),
                    "activation": self.server.service.window_activation_status(),
                },
            )
            return
        self._json(HTTPStatus.NOT_FOUND, {"error": {"failed": "That page does not exist"}})

    def do_POST(self) -> None:
        if not self._host_allowed() or not self._request_allowed():
            return
        service = self.server.service
        path = urlparse(self.path).path
        self.server.record_api_request("POST", path)
        routes: Dict[str, Callable[[Dict[str, Any]], Any]] = {
            # Enclosures and the reason a search failed come from the same
            # operation, so concurrent searches cannot cross their answers.
            "/api/search": lambda body: service.search_payload(),
            "/api/pair": lambda body: service.pair(
                str(body.get("deviceId", "")),
                owner_card_password=str(body.get("ownerCardPassword", "") or ""),
            ),
            "/api/range-clear": lambda body: service.clear_range(),
            "/api/range-conditions": lambda body: service.set_range_conditions(body),
            "/api/range-target": lambda body: service.set_range_target(body.get("yards")),
            "/api/range-club": lambda body: service.choose_range_club(str(body.get("club", ""))),
            "/api/range-auto": lambda body: service.set_auto_club(bool(body.get("on"))),
            "/api/range-bag": lambda body: service.set_bag(body.get("bag")),
            "/api/fullscreen": lambda body: service.set_fullscreen(bool(body.get("on"))),
            "/api/range-demo": lambda body: service.range_demo_shot(),
            "/api/finish-setup": lambda body: service.finish_setup(
                bool(body.get("done", True))
            ),
            "/api/connect": lambda body: service.connect(
                str(body.get("deviceId", "")), take_over=body.get("takeOver") is True
            ),
            "/api/forget": lambda body: service.forget(str(body.get("deviceId", ""))),
            "/api/forget-local": lambda body: service.remove_local(str(body.get("deviceId", ""))),
            "/api/simulator": lambda body: service.select_simulator(str(body.get("simulator", ""))),
            "/api/check": lambda body: service.check_simulator(),
            "/api/test-shot": lambda body: service.send_test_shot(),
            "/api/backup/inspect": lambda body: service.command(
                "inspectBackup", {"file": body.get("file", "")}
            ),
            "/api/backup/restore": lambda body: service.command("restoreBackup", body),
            "/api/club": lambda body: service.set_club(str(body.get("club", ""))),
            "/api/shots/clear": lambda body: service.clear_shots(),
            "/api/cameras": lambda body: service.cameras(),
            "/api/camera-view": lambda body: service.camera_view(body.get("camera")),
            "/api/calibration": lambda body: service.calibrate(body),
            "/api/start-pitrac": lambda body: service.start_pitrac(),
            "/api/update/now": lambda body: service.update_now(),
            "/api/update/reveal": lambda body: service.reveal_downloaded_update(),
            "/api/update/check": lambda body: service.check_for_updates(),
            "/api/update/download": lambda body: service.download_desktop_update(),
            "/api/update/cancel": lambda body: service.cancel_desktop_update(),
            "/api/update/prepare": lambda body: service.prepare_update(
                str(body.get("targetTag", ""))
            ),
            "/api/update/apply": lambda body: service.apply_update(),
            "/api/update/pi": lambda body: service.apply_pi_update(
                str(body.get("targetTag", ""))
            ),
            "/api/activate": self._activate,
            "/api/quit": lambda body: self._quit(),
            "/api/enclosure": lambda body: service.command(
                str(body.get("command", "")), body.get("arguments") or {}
            ),
        }
        handler = routes.get(path)
        if handler is None:
            self._refuse(HTTPStatus.NOT_FOUND, "That action does not exist")
            return
        try:
            body = self._read_json(
                MAX_RESTORE_BYTES if path.startswith("/api/backup/") else MAX_BODY_BYTES
            )
        except ValueError as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"error": {"failed": str(exc)}})
            return
        self._guarded(lambda: handler(body))

    def do_OPTIONS(self) -> None:
        # A cross-origin page has to preflight before it can attach the custom
        # application header. Refusing that preflight is the browser boundary.
        self.send_response(HTTPStatus.FORBIDDEN)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _activate(self, body: Dict[str, Any]) -> Dict[str, Any]:
        supplied = str(body.get("instanceToken", ""))
        if not supplied or not secrets.compare_digest(supplied, self.server.instance_token):
            raise ValueError("That activation request was not for this Easy-Connect instance")
        return self.server.service.activate_window()

    def _quit(self) -> Dict[str, Any]:
        """Stop Easy Connect, so nothing is left running after a session."""

        import threading

        threading.Timer(0.4, self.server.request_stop).start()
        return {"stopping": True}

    def _download_backup(self) -> None:
        """Ask the enclosure for a backup and hand it to the browser to save.

        Saving it on the PC is the point: a backup that lives only on the
        enclosure's memory card cannot help when the memory card is the problem.
        """

        from urllib.parse import parse_qs

        query = parse_qs(urlparse(self.path).query)
        try:
            made = self.server.service.command(
                "createBackup",
                {
                    "includeIdentity": query.get("identity", ["0"])[0] == "1",
                    "includePairings": query.get("pairings", ["0"])[0] == "1",
                },
            )
        except Exception as exc:
            self._json(
                HTTPStatus.BAD_REQUEST,
                {"error": getattr(exc, "as_dict", lambda: {"failed": str(exc)})()},
            )
            return

        body = (json.dumps(made["backup"], indent=2, sort_keys=True) + "\n").encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header(
            "Content-Disposition", 'attachment; filename="{}"'.format(made["filename"])
        )
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    # --- Wire -------------------------------------------------------------

    def _camera_frame(self) -> None:
        """The newest camera picture, or the view's state when there is none.

        A picture comes back as image/jpeg with the view's state in headers;
        anything else -- nothing newer yet, opening, stopped, failed -- as the
        usual JSON. The page tells them apart by type.
        """

        query = parse_qs(urlparse(self.path).query)
        try:
            after = max(0, int((query.get("after") or ["0"])[0]))
        except ValueError:
            after = 0
        try:
            jpeg, info = self.server.service.camera_frame(after)
        except Exception as exc:
            self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": {"failed": str(exc)}})
            return
        if jpeg is None:
            self._json(HTTPStatus.OK, info)
            return
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(jpeg)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", CONTENT_SECURITY_POLICY)
        self.send_header("X-Camera-Frame", str(info.get("frame", 0)))
        self.send_header("X-Camera-Fps", str(info.get("fps", 0)))
        self.send_header("X-Camera-Number", str(info.get("camera") or ""))
        self.end_headers()
        self.wfile.write(jpeg)

    def _host_allowed(self) -> bool:
        """Only answer to loopback names.

        A page on the wider internet can make the browser resolve a name it
        controls to 127.0.0.1 and then talk to whatever is listening. Checking
        the Host header is what stops that being this.
        """

        host = (self.headers.get("Host") or "").strip().lower()
        if not host or _ALLOWED_HOST.match(host):
            return True
        self._refuse(HTTPStatus.MISDIRECTED_REQUEST,
                     "Easy-Connect does not answer to that address")
        return False

    def _request_allowed(self) -> bool:
        """Only act on requests that came from our own page.

        The app listens on loopback, which keeps the network out but not the
        browser: any website open at the same time can post to 127.0.0.1. A
        custom header cannot be set on a cross-origin request without a
        preflight the browser will refuse, so requiring one is what makes a
        state-changing route unreachable from somebody else's page.
        """

        if self.headers.get(GUARD_HEADER) is None:
            self._refuse(HTTPStatus.FORBIDDEN,
                         "This request did not come from Easy-Connect")
            return False
        origin = self.headers.get("Origin")
        if origin:
            host = (self.headers.get("Host") or "").strip().lower()
            if urlparse(origin).netloc.lower() != host:
                self._refuse(HTTPStatus.FORBIDDEN,
                             "This request came from another website")
                return False
        return True

    def _refuse(self, status, message: str) -> None:
        """Answer a refusal the caller can actually read.

        Responding without reading the request body leaves it unread in the
        socket, and closing then resets the connection rather than finishing
        it. The caller sees a dropped connection instead of the reason it was
        refused -- reliably on Windows, as WinError 10053 in place of the 403.
        """

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length > 0:
            # Bounded, like the oversized-body path: draining whatever arrives
            # is how a refusal becomes a way to tie the server up.
            self._drain(length, length)
        self._json(status, {"error": {"failed": message}})

    def _guarded(self, work: Callable[[], Any]) -> None:
        try:
            result = work()
        except EasyConnectError as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"error": exc.as_dict()})
        except (ValueError, TimeoutError) as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"error": {"failed": str(exc)}})
        except Exception as exc:
            self._json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {
                    "error": {
                        "failed": "Easy-Connect could not complete that: {}".format(exc),
                        "stillSafe": "Nothing was changed on PiTrac.",
                        "nextStep": "Try again. If it keeps failing, restart Easy-Connect.",
                    }
                },
            )
        else:
            self._json(HTTPStatus.OK, result if isinstance(result, dict) else {"result": result})


    #: How much of an oversized body to read and throw away so the caller can
    #: receive the refusal. Past this, closing on them is the right answer.
    DRAIN_LIMIT = 4 * 1024 * 1024

    def _drain(self, length: int, limit: int) -> None:
        remaining = min(length, self.DRAIN_LIMIT)
        while remaining > 0:
            chunk = self.rfile.read(min(65536, remaining))
            if not chunk:
                return
            remaining -= len(chunk)

    def _read_json(self, limit: int = MAX_BODY_BYTES) -> Dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise ValueError("The request length was not valid") from exc
        if length > limit:
            # Refusing without reading leaves the caller still writing when the
            # socket closes, so it sees a dropped connection instead of the
            # reason. Drain a bounded amount first -- bounded, because draining
            # whatever arrives is how a refusal becomes a way to tie the server
            # up. Beyond that the connection does close, which is correct.
            self._drain(length, limit)
            raise ValueError("The request was too large")
        if length <= 0:
            return {}
        try:
            value = jsontext.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValueError("The request was not valid JSON") from exc
        if not isinstance(value, dict):
            raise ValueError("The request must be a JSON object")
        return value

    def _headers(self, content_type: str, length: int, status: HTTPStatus) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", CONTENT_SECURITY_POLICY)
        self.end_headers()

    def _html(self, markup: str) -> None:
        body = markup.encode("utf-8")
        self._headers("text/html; charset=utf-8", len(body), HTTPStatus.OK)
        self.wfile.write(body)

    def _json(self, status: HTTPStatus, value: Dict[str, Any]) -> None:
        body = json.dumps(value, separators=(",", ":"), default=str).encode("utf-8")
        self._headers("application/json; charset=utf-8", len(body), status)
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        return
