#!/usr/bin/env python3

import atexit
import hashlib
import hmac
import ipaddress
import base64
import json
import os
import re
import secrets
import select
import shutil
import signal
import threading
import grp
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from bticino_incoming_dialog import IncomingDialog
from bticino_audio_offer import parse_audio_offer
from bticino_homekit_call import CallCommands, MediaAttachment
from bticino_incoming_audio import CODECS as INCOMING_AUDIO_CODECS, IncomingAudio
from bticino_call_unlock import open_current_call
from bticino_entrance_open import EntranceOpener, open_and_confirm
from bticino_ringer import RingerControl
import bticino_api
from bticino_signaling_observation import observe as observe_signaling


def load_public_config():
    path = Path(os.environ.get(
        "BTICINO_SNIFFER_CONFIG", "/opt/bticino-sniffer/config.json"
    ))
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


CONFIG = load_public_config()

# Optional HTTP webhook fired (fire-and-forget) on every incoming ring, so an
# external integration (e.g. Home Assistant) can be notified reliably and
# independently of its own SIP listener. Never blocks or disturbs SIP handling.
RING_WEBHOOK_URL = CONFIG.get("ring_webhook_url") or os.environ.get(
    "BTICINO_RING_WEBHOOK_URL", ""
)

# Optional read-only LAN endpoint that serves ONLY the latest ring snapshot
# (/snapshot.jpg), so an external integration (e.g. Home Assistant) can show
# the real visitor frame instead of a grey one it cannot capture during the
# call. No control/open endpoints here; restricted to a single allowed IP.
try:
    RING_SNAPSHOT_PORT = int(
        CONFIG.get("ring_snapshot_port")
        or os.environ.get("BTICINO_RING_SNAPSHOT_PORT", "0")
        or 0
    )
except (TypeError, ValueError):
    RING_SNAPSHOT_PORT = 0
RING_SNAPSHOT_ALLOW_IP = CONFIG.get("ring_snapshot_allow_ip") or os.environ.get(
    "BTICINO_RING_SNAPSHOT_ALLOW_IP", ""
)


def _post_ring_webhook():
    """Fire-and-forget POST to RING_WEBHOOK_URL in a detached daemon thread.

    Fully isolated from SIP: runs off-thread, short timeout, swallows every
    error. If the target is down or slow, SIP/HomeKit never notice.
    """
    url = RING_WEBHOOK_URL
    if not url:
        return

    def _send():
        try:
            request = urllib.request.Request(
                url,
                data=b'{"source": "cubetto", "event": "ring"}',
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=5) as response:
                response.read()
        except Exception:
            pass

    try:
        threading.Thread(target=_send, name="ring-webhook", daemon=True).start()
    except Exception:
        pass


def resolve_executable(config_key, environment_key, command, candidates):
    configured = CONFIG.get(config_key) or os.environ.get(environment_key)
    if configured:
        return configured
    discovered = shutil.which(command)
    if discovered:
        return discovered
    for candidate in candidates:
        if Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return candidate
    return command

# ============================================================
# HOMETOUCH SIP passive diagnostic listener
# ============================================================

BASE = Path(CONFIG.get("base_dir", "/opt/bticino-sniffer"))
LOGDIR = BASE / "logs"
SNAPSHOT_DIR = BASE / "snapshots"
RUNTIME_DIR = BASE / "runtime"
DIAGNOSTIC_KEY_FILE = RUNTIME_DIR / "diagnostic-hmac.key"
FFMPEG = resolve_executable(
    "ffmpeg", "BTICINO_FFMPEG", "ffmpeg",
    (
        "/opt/homebrew/opt/ffmpeg/bin/ffmpeg",
        "/opt/homebrew/bin/ffmpeg",
        "/usr/local/bin/ffmpeg",
        "/usr/bin/ffmpeg",
    ),
)
OPENSSL = resolve_executable(
    "openssl", "BTICINO_OPENSSL", "openssl",
    ("/opt/homebrew/bin/openssl", "/usr/local/bin/openssl", "/usr/bin/openssl"),
)

CREDS_FILE = Path(CONFIG.get("credentials_file", "/opt/bticino-gateway/config/sip_credentials.json"))
CERT_FILE = Path(CONFIG.get("certificate_file", "/opt/bticino-gateway/certs/client.cert.pem"))
KEY_FILE = Path(CONFIG.get("private_key_file", "/opt/bticino-gateway/private/client.key"))
CA_FILE = Path(CONFIG.get("ca_file", "/opt/bticino-gateway/certs/ca-chain.cert.pem"))

# Optional certificate auto-renewal. Off unless renewal.json (written by the
# onboarding/UI when the user opts in) sits next to the SIP credentials and
# holds the account password. The renewed certificate is read on the next
# reconnection, so no restart is needed.
RENEWAL_FILE = Path(CONFIG.get("renewal_file", str(CREDS_FILE.parent / "renewal.json")))
RENEWAL_THRESHOLD_DAYS = float(CONFIG.get("cert_renewal_threshold_days", 30))
RENEWAL_CHECK_SECONDS = float(CONFIG.get("cert_renewal_check_seconds", 86400))

SERVER_IP = CONFIG.get("sip_server") or os.environ.get("BTICINO_SIP_SERVER", "")
SERVER_PORT = int(CONFIG.get("sip_port", 5061))
DOMAIN = CONFIG.get("sip_domain") or os.environ.get("BTICINO_SIP_DOMAIN", "")

# The gateway at home answers camera calls directly; the cloud SIP server
# challenges them for a password the endpoint cannot provide. When only the
# cloud server is configured, the gateway's local address is learnt from a
# ring (and verified by its certificate) and used from then on, also by the
# camera probe, which imports this module.
GATEWAY_FILE = RUNTIME_DIR / "gateway-address.json"
GATEWAY_DISCOVERY = bool(CONFIG.get("gateway_discovery", True))


def is_cloud_server(address):
    return str(address).lower().endswith(".iotleg.com")


def is_private_ipv4(value):
    try:
        address = ipaddress.ip_address(str(value))
    except ValueError:
        return False
    # Home networks only (RFC 1918): Python also counts documentation and
    # other reserved ranges as private.
    return address.version == 4 and any(address in ipaddress.ip_network(net)
                                        for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


def discovered_gateway():
    try:
        value = json.loads(GATEWAY_FILE.read_text()).get("address")
    except (OSError, ValueError, AttributeError):
        return None
    return value if is_private_ipv4(value) else None


def atomic_write_text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as handle:
        handle.write(text)
    os.replace(temporary, path)


if GATEWAY_DISCOVERY and is_cloud_server(SERVER_IP):
    SERVER_IP = discovered_gateway() or SERVER_IP

REGISTER_EXPIRES = 600
REFRESH_MARGIN = 90
RECONNECT_INITIAL_DELAY = float(CONFIG.get("reconnect_initial_delay", 0.25))
RECONNECT_MAX_DELAY = float(CONFIG.get("reconnect_max_delay", 10.0))
RECONNECT_STABLE_AFTER = float(CONFIG.get("reconnect_stable_after", 30.0))

USER_AGENT = "HOMETOUCH-Diagnostic-Listener/1.0"
MEDIA_TIMEOUT = 30
# An answered call lasts until the panel ends it; this is only a safety limit.
ANSWERED_MEDIA_TIMEOUT = 180
MEDIA_PORT_START = 2202
MEDIA_PORT_END = 2213
INTERNAL_MEDIA_PORT_START = 22202
INTERNAL_MEDIA_PORT_END = 22213
LIVE_VIDEO_HOST = "127.0.0.1"
LIVE_VIDEO_PORT = 22300
# A dedicated, HKSV-only copy of the ring's decrypted H.264. Separate from
# LIVE_VIDEO_PORT (which is shared with the post-call snapshot fallback and the
# Home Assistant go2rtc feed): the recording delegate reads THIS port alone, so
# a stuck/looping recorder ffmpeg can never contend for the shared feed and take
# down notifications or the live view, as the first HKSV attempt did.
HKSV_FEED_PORT = LIVE_VIDEO_PORT + 1
SNAPSHOT_HTTP_HOST = "127.0.0.1"
SNAPSHOT_HTTP_PORT = 8766
PLACEHOLDER_SNAPSHOT = RUNTIME_DIR / "snapshot-pending.jpg"
SAVE_RAW_SIP = bool(CONFIG.get("save_raw_sip", False))
POST_CALL_FALLBACK_SECONDS = int(CONFIG.get("post_call_fallback_seconds", -1))
ENTRANCE_CLASSIFICATION = CONFIG.get("entrance_classification", {})
ENTRANCE_CLASSIFICATION_ENABLED = bool(ENTRANCE_CLASSIFICATION.get("enabled", False))
ENTRANCE_CLASSIFICATION_FRAME = max(0, int(ENTRANCE_CLASSIFICATION.get("frame_index", 2)))
ENTRANCE_CLASSIFICATION_THRESHOLD = float(ENTRANCE_CLASSIFICATION.get("max_distance", 0.35))
ENTRANCE_CLASSIFICATION_MARGIN = float(ENTRANCE_CLASSIFICATION.get("min_margin", 0.08))
ENTRANCE_SIGNATURE_WIDTH = 32
ENTRANCE_SIGNATURE_HEIGHT = 24
ENTRANCE_SIGNATURE_SIZE = ENTRANCE_SIGNATURE_WIDTH * ENTRANCE_SIGNATURE_HEIGHT

RUNNING = True
PENDING_CALLS = set()
PENDING_LOCK = threading.Lock()
DIAGNOSTIC_KEY = None
DIAGNOSTIC_KEY_LOCK = threading.Lock()
ENTRANCE_PROFILES = {}
IPC_MODULE = None
ENTRANCE_OPENER = EntranceOpener({})  # replaced from config in main()
RINGER = RingerControl()  # replaced from config in main()
API_BUS = bticino_api.EventBus()
API_COMMANDS = None
FALLBACK_PROCESS = None
FALLBACK_LOCK = threading.Lock()


def normalized_luma_signature(data):
    """Return a contrast-normalized vector from a small grayscale frame."""
    if len(data) != ENTRANCE_SIGNATURE_SIZE:
        raise ValueError(f"frame diagnostico incompleto: {len(data)} byte, attesi {ENTRANCE_SIGNATURE_SIZE}")
    values = [float(value) for value in data]
    mean = sum(values) / len(values)
    centered = [value - mean for value in values]
    norm = sum(value * value for value in centered) ** 0.5
    if norm <= 1e-9:
        raise ValueError("frame diagnostico privo di contrasto")
    return tuple(value / norm for value in centered)


def gradient_signature(data):
    """Describe fixed scene geometry while suppressing global light changes."""
    if len(data) != ENTRANCE_SIGNATURE_SIZE:
        raise ValueError(
            f"frame diagnostico incompleto: {len(data)} byte, "
            f"attesi {ENTRANCE_SIGNATURE_SIZE}"
        )
    horizontal = []
    vertical = []
    width = ENTRANCE_SIGNATURE_WIDTH
    height = ENTRANCE_SIGNATURE_HEIGHT
    for y in range(height - 1):
        for x in range(width - 1):
            offset = y * width + x
            horizontal.append(float(data[offset + 1]) - data[offset])
            vertical.append(float(data[offset + width]) - data[offset])
    values = horizontal + vertical
    norm = sum(value * value for value in values) ** 0.5
    if norm <= 1e-9:
        raise ValueError("frame diagnostico privo di bordi")
    return tuple(value / norm for value in values)


def signature_distance(left, right):
    """Cosine distance for already normalized signatures."""
    if len(left) != len(right) or not left:
        raise ValueError("impronte visive incompatibili")
    similarity = sum(a * b for a, b in zip(left, right))
    return max(0.0, min(2.0, 1.0 - similarity))


def classify_entrance(signature, profiles, max_distance=0.35, min_margin=0.08):
    """Classify a frame, rejecting weak or ambiguous matches."""
    scores = []
    for name, references in profiles.items():
        if references:
            scores.append((min(signature_distance(signature, ref) for ref in references), name))
    scores.sort()
    if not scores:
        return None, None, "no-profiles"
    best_distance, best_name = scores[0]
    if best_distance > max_distance:
        return None, best_distance, "distance"
    if len(scores) > 1 and scores[1][0] - best_distance < min_margin:
        return None, best_distance, "ambiguous"
    return best_name, best_distance, "matched"


def image_signature(path):
    """Decode a reference image locally without adding image dependencies."""
    result = subprocess.run([
        FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin", "-i", str(path),
        "-vf", f"scale={ENTRANCE_SIGNATURE_WIDTH}:{ENTRANCE_SIGNATURE_HEIGHT}:flags=area,format=gray",
        "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gray", "-",
    ], stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace")[-500:].strip()
        raise RuntimeError(detail or "FFmpeg non ha decodificato l'immagine")
    return gradient_signature(result.stdout)


def load_entrance_profiles():
    """Load installation-private reference images named in config.json."""
    profiles = {}
    configured = ENTRANCE_CLASSIFICATION.get("profiles", {})
    if not isinstance(configured, dict):
        raise RuntimeError("entrance_classification.profiles deve essere un oggetto")
    for name, paths in configured.items():
        if not isinstance(name, str) or not name.strip():
            raise RuntimeError("nome profilo ingresso non valido")
        if isinstance(paths, str):
            paths = [paths]
        if not isinstance(paths, list) or not paths:
            raise RuntimeError(f"profilo {name!r} privo di immagini")
        profiles[name] = [image_signature(Path(path).expanduser()) for path in paths]
    return profiles


def post_call_fallback_command(snapshot, duration=None):
    """Build a low-bandwidth, periodically keyed still-video fallback."""
    seconds = POST_CALL_FALLBACK_SECONDS if duration is None else int(duration)
    command = [
        FFMPEG, "-hide_banner", "-loglevel", "warning", "-nostdin",
        "-re", "-loop", "1", "-framerate", "2", "-i", str(snapshot),
        "-an", "-c:v", "libx264", "-preset", "ultrafast",
        "-tune", "stillimage,zerolatency", "-pix_fmt", "yuv420p",
        "-r", "2", "-g", "4", "-keyint_min", "4", "-sc_threshold", "0",
        "-b:v", "120k", "-maxrate", "180k", "-bufsize", "240k",
    ]
    if seconds > 0:
        command.extend(["-t", str(seconds)])
    command.extend([
        "-mpegts_flags", "+resend_headers",
        "-f", "mpegts", f"udp://{LIVE_VIDEO_HOST}:{LIVE_VIDEO_PORT}?pkt_size=1316",
    ])
    return command


def stop_post_call_fallback(reason=None):
    global FALLBACK_PROCESS
    with FALLBACK_LOCK:
        process = FALLBACK_PROCESS
        FALLBACK_PROCESS = None
        if not process or process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=1)
    if reason:
        log(f"POST-CALL FALLBACK: arrestato ({reason})")


def start_post_call_fallback(snapshot):
    """Serve the latest private snapshot briefly when live early media ends."""
    global FALLBACK_PROCESS
    if POST_CALL_FALLBACK_SECONDS == 0 or not snapshot or not Path(snapshot).is_file():
        return
    stop_post_call_fallback()
    command = post_call_fallback_command(snapshot)
    with FALLBACK_LOCK:
        FALLBACK_PROCESS = subprocess.Popen(
            command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            close_fds=True,
        )
    lifetime = (
        "continuo" if POST_CALL_FALLBACK_SECONDS < 0
        else f"per {POST_CALL_FALLBACK_SECONDS}s"
    )
    log(f"POST-CALL FALLBACK: attivo ({lifetime})")


def classify_entrance_image(path):
    signature = image_signature(path)
    return classify_entrance(
        signature, ENTRANCE_PROFILES,
        ENTRANCE_CLASSIFICATION_THRESHOLD,
        ENTRANCE_CLASSIFICATION_MARGIN,
    )


def next_reconnect_delay(previous_delay, connected_for):
    """Return a short delay after stable sessions and back off rapid failures."""
    initial = max(0.0, RECONNECT_INITIAL_DELAY)
    maximum = max(initial, RECONNECT_MAX_DELAY)
    if connected_for >= max(0.0, RECONNECT_STABLE_AFTER):
        return initial
    return min(maximum, max(initial, previous_delay * 2))


def validate_runtime_settings():
    """Reject incomplete configuration before entering the reconnect loop."""
    missing = []
    if not SERVER_IP:
        missing.append("sip_server")
    if not DOMAIN:
        missing.append("sip_domain")
    if missing:
        raise RuntimeError(
            "configurazione SIP incompleta: " + ", ".join(missing)
        )


def diagnostic_key():
    """Return a private, installation-local key for stable log fingerprints."""
    global DIAGNOSTIC_KEY
    with DIAGNOSTIC_KEY_LOCK:
        if DIAGNOSTIC_KEY is not None:
            return DIAGNOSTIC_KEY
        try:
            DIAGNOSTIC_KEY = DIAGNOSTIC_KEY_FILE.read_bytes()
        except FileNotFoundError:
            key = secrets.token_bytes(32)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            try:
                descriptor = os.open(DIAGNOSTIC_KEY_FILE, flags, 0o600)
            except FileExistsError:
                DIAGNOSTIC_KEY = DIAGNOSTIC_KEY_FILE.read_bytes()
            else:
                with os.fdopen(descriptor, "wb") as output:
                    output.write(key)
                DIAGNOSTIC_KEY = key
        if len(DIAGNOSTIC_KEY) < 16:
            raise RuntimeError("chiave diagnostica locale non valida")
        return DIAGNOSTIC_KEY


def privacy_token(value, key=None):
    if value is None or not str(value).strip():
        return "-"
    digest = hmac.new(
        key or diagnostic_key(), str(value).strip().encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return digest[:12]


def sip_uri(value):
    match = re.search(r"(?i)sips?:([^>;,\s]+)", value or "")
    return match.group(1) if match else ""


def entrance_fingerprints(raw, key=None):
    """Extract comparable call metadata while returning only keyed hashes."""
    headers, _ = sip_headers(raw)
    body = sip_body(raw)
    first = sip_first_line(raw).split()
    request_uri = first[1] if len(first) > 1 else ""
    lines = body.replace("\r", "").split("\n")
    origin = next((line[2:].split() for line in lines if line.startswith("o=")), [])
    connections = sorted({
        line.split()[-1] for line in lines
        if line.startswith("c=") and line.split()
    })
    session_name = next((line[2:] for line in lines if line.startswith("s=")), "")
    whole = raw.decode("utf-8", errors="replace")
    devaddr = sorted(set(re.findall(
        r"(?im)DEVADDR\s*[:=]\s*([^;\s\r\n]+)", whole
    )))
    selected_headers = {}
    for name, value in headers.items():
        if name.startswith(("x-", "p-")) or name in {
            "alert-info", "diversion", "remote-party-id", "subject"
        }:
            selected_headers[name] = privacy_token(value, key)
    return {
        "request": privacy_token(request_uri, key),
        "from": privacy_token(sip_uri(headers.get("from", "")), key),
        "contact": privacy_token(sip_uri(headers.get("contact", "")), key),
        "user_agent": privacy_token(headers.get("user-agent", ""), key),
        "devaddr": [privacy_token(value, key) for value in devaddr],
        "origin_user": privacy_token(origin[0] if origin else "", key),
        "origin_address": privacy_token(origin[-1] if len(origin) >= 6 else "", key),
        "connections": [privacy_token(value, key) for value in connections],
        "session": privacy_token(session_name, key),
        "headers": selected_headers,
    }


def call_reference(call_id):
    return privacy_token(call_id)


# ------------------------------------------------------------
# utilities
# ------------------------------------------------------------

def now():
    return datetime.now().isoformat(timespec="seconds")


def stamp():
    return datetime.now().strftime("%Y-%m-%d_%H-%M-%S")


def log(message):
    line = f"[{now()}] {message}"
    print(line, flush=True)

    BASE.mkdir(parents=True, exist_ok=True)

    with open(BASE / "listener.log", "a", encoding="utf-8") as f:
        f.write(line + "\n")


def latest_snapshot():
    snapshots = [p for p in SNAPSHOT_DIR.glob("*.jpg") if p.is_file()]
    return max(snapshots, key=lambda p: p.stat().st_mtime, default=None)


def notify_ipc_ring(snapshot=None, entrance=None):
    if IPC_MODULE is not None:
        IPC_MODULE.handle_request({"command": "notify_ring", "snapshot": str(snapshot) if snapshot else None, "entrance": entrance})


def api_publish(event_type, call_id=None, **data):
    """Publish an API event; never let integration events disturb SIP handling."""
    try:
        if call_id is not None:
            data["call"] = call_reference(call_id)
        API_BUS.publish(event_type, **data)
    except Exception as exc:
        try:
            log(f"API evento {event_type} non pubblicato: {type(exc).__name__}")
        except OSError:
            pass
    if event_type == "ring":
        _post_ring_webhook()


def api_snapshot(width=None, height=None):
    path = pending_snapshot() if snapshot_pending() else latest_snapshot()
    try:
        image = path.read_bytes() if path else None
    except OSError:
        return None
    if not image or not width:
        return image
    scale = (f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
             f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2")
    try:
        result = subprocess.run(
            [FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin", "-f", "image2pipe",
             "-i", "pipe:0", "-vf", scale, "-frames:v", "1", "-f", "image2", "-c:v", "mjpeg",
             "-q:v", "3", "pipe:1"],
            input=image, capture_output=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return image
    return result.stdout if result.returncode == 0 and result.stdout else image


def last_ring_from_snapshots():
    """UTC ISO time of the newest ring snapshot, from its local-time file name."""
    newest = None
    for path in SNAPSHOT_DIR.glob("*.jpg"):
        match = re.match(r"(\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2})_", path.name)
        if match and (newest is None or match.group(1) > newest):
            newest = match.group(1)
    if newest is None:
        return None
    local = datetime.strptime(newest, "%Y-%m-%d_%H-%M-%S").astimezone()
    return local.astimezone(timezone.utc).isoformat(timespec="milliseconds")


def api_info():
    live_url = (CONFIG.get("api") or {}).get("live_rtsp_url")
    info = {"entrances": sorted(ENTRANCE_OPENER.entrances) if ENTRANCE_OPENER.enabled else [],
            "opening_enabled": ENTRANCE_OPENER.enabled,
            "staircase_light": ENTRANCE_OPENER.staircase_light is not None,
            "entrance_classification": ENTRANCE_CLASSIFICATION_ENABLED,
            "capabilities": ["events", "snapshot"] + (["open"] if ENTRANCE_OPENER.enabled else [])
                            + (["staircase_light"] if ENTRANCE_OPENER.staircase_light is not None else [])
                            + (["live"] if live_url else [])
                            + (["ringer"] if RINGER.enabled else [])
                            + (["ringer_volume"] if RINGER.enabled and RINGER.volume_enabled else []),
            "ringer_enabled": RINGER.enabled,
            "ringer_volume_enabled": RINGER.enabled and RINGER.volume_enabled}
    if live_url:
        # Served only to authenticated API clients; it may embed RTSP credentials.
        info["live_rtsp_url"] = live_url
    return info


def api_command(request):
    command = request.get("command")
    if command == "open_entrance":
        # Waits for a reconnection and for the gateway's answer (Apple Home and Home Assistant).
        return open_and_confirm(lambda: listener_command(request), ENTRANCE_OPENER.results,
                                request.get("entrance"))
    if command == "staircase_light":
        return open_and_confirm(lambda: listener_command(request), ENTRANCE_OPENER.results,
                                "staircase_light")
    return listener_command(request)


def listener_command(request):
    commands = API_COMMANDS
    if commands is None:
        return {"ok": False, "error": "sip_unavailable"}
    return commands.request(request)


def set_snapshot_pending(call_id, pending):
    with PENDING_LOCK:
        if pending:
            PENDING_CALLS.add(call_id)
        else:
            PENDING_CALLS.discard(call_id)


def snapshot_pending():
    with PENDING_LOCK:
        return bool(PENDING_CALLS)


def pending_snapshot():
    # Apple Home builds the ring notification from the snapshot it fetches at
    # once. Real rings, served a flat placeholder, produced no notification
    # while test rings with a real image did; serve the latest real image until
    # the new one is ready.
    return latest_snapshot() or PLACEHOLDER_SNAPSHOT


def ensure_placeholder_snapshot():
    cmd = [
        FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin",
        "-f", "lavfi", "-i", "color=c=0x252a33:s=400x288",
        "-frames:v", "1", "-q:v", "2", "-y",
        str(PLACEHOLDER_SNAPSHOT),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL)
    os.chmod(PLACEHOLDER_SNAPSHOT, 0o600)


class SnapshotHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.split("?", 1)[0] != "/snapshot.jpg":
            self.send_error(404)
            return
        path = (pending_snapshot() if snapshot_pending() else latest_snapshot())
        if not path:
            self.send_error(503, "Snapshot non ancora disponibile")
            return
        try:
            data = path.read_bytes()
        except OSError:
            self.send_error(503, "Snapshot temporaneamente non disponibile")
            return
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store, max-age=0")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):
        return


def start_snapshot_server():
    server = ThreadingHTTPServer(
        (SNAPSHOT_HTTP_HOST, SNAPSHOT_HTTP_PORT), SnapshotHandler
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log(f"Snapshot HTTP locale: http://{SNAPSHOT_HTTP_HOST}:{SNAPSHOT_HTTP_PORT}/snapshot.jpg")
    return server


class LanSnapshotHandler(SnapshotHandler):
    """Same snapshot-only endpoint as SnapshotHandler, exposed on the LAN but
    restricted to a single allowed client IP. Read-only: no control routes."""

    def do_GET(self):
        allow = RING_SNAPSHOT_ALLOW_IP
        if allow and self.client_address[0] != allow:
            self.send_error(403)
            return
        super().do_GET()


def start_lan_snapshot_server():
    if not RING_SNAPSHOT_PORT:
        return None
    try:
        server = ThreadingHTTPServer(("0.0.0.0", RING_SNAPSHOT_PORT), LanSnapshotHandler)
    except OSError as exc:
        log(f"Snapshot LAN non avviato ({type(exc).__name__}): porta {RING_SNAPSHOT_PORT}")
        return None
    threading.Thread(target=server.serve_forever, name="lan-snapshot", daemon=True).start()
    log(f"Snapshot LAN: http://0.0.0.0:{RING_SNAPSHOT_PORT}/snapshot.jpg "
        f"(consentito solo {RING_SNAPSHOT_ALLOW_IP or 'tutti'})")
    return server


def md5(text):
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def token(n=12):
    return secrets.token_hex(n)


def aes_cm_prf(master_key, master_salt, label, length):
    """RFC 3711 AES-CM PRF, with the default key-derivation rate of zero."""
    if len(master_key) != 16 or len(master_salt) != 14:
        raise ValueError("materiale master SRTP non valido")
    x = bytearray(master_salt)
    # label || r is right-aligned to the 112-bit master salt; r is zero.
    x[7] ^= label
    counter = int.from_bytes(x + b"\x00\x00", "big")
    blocks = b"".join(
        ((counter + i) & ((1 << 128) - 1)).to_bytes(16, "big")
        for i in range((length + 15) // 16)
    )
    return aes_128_ecb(master_key, blocks)[:length]


def aes_128_ecb(key, blocks):
    """AES-128-ECB with the `cryptography` library when present (Home Assistant
    has it but no `openssl` command), otherwise with the `openssl` command."""
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except ImportError:
        result = subprocess.run(
            [OPENSSL, "enc", "-aes-128-ecb", "-K", key.hex(), "-nosalt", "-nopad"],
            input=blocks, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
        )
        return result.stdout
    encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return encryptor.update(blocks) + encryptor.finalize()


def make_srtcp_pli(master_material, sender_ssrc, media_ssrc, index=0):
    """Build authenticated, unencrypted compound SRTCP RR+SDES+PLI."""
    if len(master_material) != 30:
        raise ValueError("materiale SDES non valido")
    rr = b"\x80\xc9\x00\x01" + sender_ssrc.to_bytes(4, "big")
    cname = b"bticino-sniffer"
    sdes_body = (
        sender_ssrc.to_bytes(4, "big")
        + bytes((1, len(cname))) + cname + b"\x00"
    )
    sdes_body += b"\x00" * ((-len(sdes_body)) % 4)
    sdes = (
        b"\x81\xca"
        + (len(sdes_body) // 4).to_bytes(2, "big")
        + sdes_body
    )
    pli = (
        b"\x81\xce\x00\x02"
        + sender_ssrc.to_bytes(4, "big")
        + media_ssrc.to_bytes(4, "big")
    )
    plain = rr + sdes + pli
    # E=0: RTCP remains clear, but authentication is mandatory for SRTCP.
    trailer = (index & 0x7fffffff).to_bytes(4, "big")
    auth_key = aes_cm_prf(master_material[:16], master_material[16:], 0x04, 20)
    tag = hmac.new(auth_key, plain + trailer, hashlib.sha1).digest()[:10]
    return plain + trailer + tag


def load_credentials():
    data = json.loads(CREDS_FILE.read_text())

    account = (
        data.get("SipAccount")
        or data.get("sipAccount")
        or data.get("sip_account")
    )

    password = (
        data.get("SipPassword")
        or data.get("sipPassword")
        or data.get("sip_password")
    )

    if not account:
        raise RuntimeError("SipAccount non trovato in sip_credentials.json")

    if not password:
        raise RuntimeError("SipPassword non trovato in sip_credentials.json")

    # SipAccount può essere:
    # user@domain
    # sip:user@domain
    account = account.removeprefix("sip:")

    username = account.split("@", 1)[0]

    return username, account, password


def load_auth_username(default):
    """Digest user name: the cloud's `Username` of the endpoint, which is not
    the SIP account's user part; older credential files lack it."""
    try:
        value = json.loads(CREDS_FILE.read_text()).get("Username")
    except (OSError, ValueError, AttributeError):
        value = None
    return value.strip() if isinstance(value, str) and value.strip() else default


def verify_gateway(address, timeout=3.0):
    """True when address:SERVER_PORT is this plant's gateway: its certificate
    is signed by the BTicino CA and names the plant's SIP domain."""
    try:
        with socket.create_connection((address, SERVER_PORT), timeout=timeout) as raw:
            with make_tls_context().wrap_socket(raw) as tls:
                certificate = tls.getpeercert() or {}
    except (OSError, ssl.SSLError, ValueError):
        return False
    names = [value for field in certificate.get("subject", ()) for key, value in field if key == "commonName"]
    names += [value for kind, value in certificate.get("subjectAltName", ()) if kind in ("DNS", "URI")]
    return bool(DOMAIN) and any(DOMAIN in name for name in names)


def make_tls_context():
    ctx = ssl.create_default_context(cafile=str(CA_FILE))

    # Il certificato del 3488 usa CN sip:<domain>.
    # Manteniamo comunque la verifica della CA BTicino.
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_REQUIRED

    ctx.load_cert_chain(
        certfile=str(CERT_FILE),
        keyfile=str(KEY_FILE)
    )

    return ctx


# ------------------------------------------------------------
# SIP parsing
# ------------------------------------------------------------

class SIPStream:
    def __init__(self, sock):
        self.sock = sock
        self.buffer = b""

    def read_message(self, timeout=5):
        self.sock.settimeout(timeout)

        while b"\r\n\r\n" not in self.buffer:
            chunk = self.sock.recv(16384)

            if not chunk:
                raise ConnectionError("connessione SIP chiusa")

            self.buffer += chunk

        header_end = self.buffer.index(b"\r\n\r\n") + 4

        header_blob = self.buffer[:header_end]
        header_text = header_blob.decode("utf-8", errors="replace")

        m = re.search(
            r"(?im)^Content-Length\s*:\s*(\d+)\s*$",
            header_text
        )

        body_len = int(m.group(1)) if m else 0
        total_len = header_end + body_len

        while len(self.buffer) < total_len:
            chunk = self.sock.recv(16384)

            if not chunk:
                raise ConnectionError("connessione SIP chiusa durante body")

            self.buffer += chunk

        raw = self.buffer[:total_len]
        self.buffer = self.buffer[total_len:]

        # Observe before register/dialog/request dispatch: subsequent SDP and
        # responses must not disappear behind method-specific early returns.
        if CONFIG.get('entrance_signaling_diagnostics') is True:
            try:
                candidate_path = BASE / 'camera-candidates.json'
                candidates = json.loads(candidate_path.read_text()).get('candidates', []) if candidate_path.exists() else []
                record = observe_signaling(raw, diagnostic_key(), candidates)
                if record is not None:
                    log('ENTRANCE SIGNAL v2: ' + json.dumps(record, separators=(',', ':')))
            except Exception:
                # Diagnostics must never break a call or print raw SIP data.
                log('ENTRANCE SIGNAL v2: observation unavailable')

        return raw


def sip_first_line(raw):
    return raw.split(b"\r\n", 1)[0].decode(
        "utf-8",
        errors="replace"
    )


def sip_headers(raw):
    text = raw.decode("utf-8", errors="replace")

    head = text.split("\r\n\r\n", 1)[0]

    result = {}
    multi = {}

    for line in head.split("\r\n")[1:]:
        if ":" not in line:
            continue

        name, value = line.split(":", 1)
        name = name.strip()
        value = value.strip()

        result[name.lower()] = value
        multi.setdefault(name.lower(), []).append(value)

    return result, multi


def sip_body(raw):
    parts = raw.split(b"\r\n\r\n", 1)

    if len(parts) != 2:
        return ""

    return parts[1].decode("utf-8", errors="replace")


def sdp_value(body, prefix):
    for line in body.replace("\r", "").split("\n"):
        if line.lower().startswith(prefix.lower()):
            return line[len(prefix):].strip()
    return None


def reserve_udp_pair(bind_ip, excluded_ports=(), start=MEDIA_PORT_START,
                     end=MEDIA_PORT_END):
    """Choose a free even RTP/RTCP pair inside the firewall-approved pool."""
    for port in range(start, end, 2):
        if port in excluded_ports or port + 1 in excluded_ports:
            continue
        rtp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        rtcp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            rtp.bind((bind_ip, port))
            rtcp.bind((bind_ip, port + 1))
            return port
        except OSError:
            pass
        finally:
            rtp.close()
            rtcp.close()
    raise RuntimeError(
        f"nessuna coppia RTP/RTCP libera in UDP {start}-{end}"
    )


def status_code(raw):
    first = sip_first_line(raw)

    m = re.match(r"SIP/2\.0\s+(\d+)", first)

    return int(m.group(1)) if m else None


# ------------------------------------------------------------
# Digest authentication
# ------------------------------------------------------------

def parse_digest_challenge(value):
    params = {}

    if value.lower().startswith("digest "):
        value = value[7:]

    pattern = r'(\w+)=("([^"]*)"|([^,\s]+))'

    for match in re.finditer(pattern, value):
        key = match.group(1).lower()
        val = match.group(3) or match.group(4) or ""
        params[key] = val

    return params


def digest_authorization(
    username,
    password,
    method,
    uri,
    challenge
):
    realm = challenge["realm"]
    nonce = challenge["nonce"]

    qop_raw = challenge.get("qop", "")
    algorithm = challenge.get("algorithm", "MD5")

    if algorithm.upper() != "MD5":
        raise RuntimeError(
            f"Digest algorithm non supportato: {algorithm}"
        )

    ha1 = md5(f"{username}:{realm}:{password}")
    ha2 = md5(f"{method}:{uri}")

    parts = [
        f'username="{username}"',
        f'realm="{realm}"',
        f'nonce="{nonce}"',
        f'uri="{uri}"',
    ]

    if qop_raw:
        qops = [x.strip() for x in qop_raw.split(",")]

        qop = "auth" if "auth" in qops else qops[0]

        nc = "00000001"
        cnonce = token(8)

        response = md5(
            f"{ha1}:{nonce}:{nc}:{cnonce}:{qop}:{ha2}"
        )

        parts += [
            f'response="{response}"',
            f"algorithm=MD5",
            f"qop={qop}",
            f"nc={nc}",
            f'cnonce="{cnonce}"',
        ]

    else:
        response = md5(f"{ha1}:{nonce}:{ha2}")

        parts += [
            f'response="{response}"',
            "algorithm=MD5",
        ]

    return "Digest " + ", ".join(parts)


# ------------------------------------------------------------
# SIP client
# ------------------------------------------------------------

class EarlyMediaCapture:
    """One short-lived FFmpeg receiver for a single INVITE."""

    def __init__(self, call_id, local_ip, local_port, internal_port, payload, fmtp,
                 remote_key, crypto_tag, media_order, audio, remote_ip,
                 remote_rtcp_port):
        self.call_id = call_id
        self.local_ip = local_ip
        self.local_port = local_port
        self.internal_port = internal_port
        self.payload = payload
        self.fmtp = fmtp
        self.remote_key = remote_key
        self.crypto_tag = crypto_tag
        self.media_order = media_order
        self.audio = audio
        self.remote_ip = remote_ip
        self.remote_rtcp_port = remote_rtcp_port
        self.audio_key = base64.b64encode(os.urandom(30)).decode("ascii")
        self.audio_sockets = []
        self.attachments = []
        self.reserved_by = None
        self.incoming_audio = None
        self.two_way_enabled = CONFIG.get('incoming_audio') is True or os.environ.get('BTICINO_INCOMING_AUDIO') == '1'
        self.audio_packets = 0
        self.answer_key = base64.b64encode(os.urandom(30)).decode("ascii")
        self.process = None
        self.relay_sockets = []
        self.relay_sender = None
        self.relay_thread = None
        self.relay_stop = threading.Event()
        self.rtp_metadata_logged = False
        self.pli_sent = False
        self.feedback_ssrc = secrets.randbits(32) or 1
        self.snapshot_reported = False
        self.classification_reported = False
        self.started = time.time()
        self.sdp_session_id = int(self.started * 1000)
        self.snapshot = SNAPSHOT_DIR / (
            f"{stamp()}_{re.sub(r'[^A-Za-z0-9_.-]', '_', call_id)[:60]}.jpg"
        )
        self.sdp_path = RUNTIME_DIR / f"media-{uuid.uuid4().hex}.sdp"
        self.classification_path = RUNTIME_DIR / f"entrance-{uuid.uuid4().hex}.jpg"

    @property
    def answer_sdp(self):
        fmtp_line = f"a=fmtp:{self.payload} {self.fmtp}\r\n" if self.fmtp else ""
        video = (
            f"m=video {self.local_port} RTP/SAVP {self.payload}\r\n"
            f"a=rtcp:{self.local_port + 1}\r\n"
            f"a=rtpmap:{self.payload} H264/90000\r\n"
            f"{fmtp_line}"
            "a=rtcp-fb:* trr-int 5000\r\n"
            "a=rtcp-fb:* ccm tmmbr\r\n"
            f"a=rtcp-fb:{self.payload} nack pli\r\n"
            f"a=rtcp-fb:{self.payload} ccm fir\r\n"
            "a=recvonly\r\n"
            f"a=crypto:{self.crypto_tag} AES_CM_128_HMAC_SHA1_80 "
            f"inline:{self.answer_key}\r\n"
        )
        media = []
        video_inserted = False
        for kind, proto, payloads in self.media_order:
            if kind == "audio" and self.audio:
                media.append(
                    f"m=audio {self.audio['local_port']} {proto} {self.audio['payload']}\r\n"
                    f"a=rtcp:{self.audio['local_port'] + 1}\r\n"
                    f"a=rtpmap:{self.audio['payload']} {self.audio['rtpmap']}\r\n"
                    "a=rtcp-fb:* trr-int 5000\r\n"
                    "a=rtcp-fb:* ccm tmmbr\r\n"
                    + ("a=sendrecv\r\n" if self.two_way_enabled and self.audio.get('can_talk') else "a=recvonly\r\n")
                    + f"a=crypto:{self.audio['crypto_tag']} AES_CM_128_HMAC_SHA1_80 "
                    f"inline:{self.audio_key}\r\n"
                )
            elif kind == "video" and not video_inserted:
                media.append(video)
                video_inserted = True
            else:
                media.append(f"m={kind} 0 {proto} {' '.join(payloads)}\r\n")
        return (
            "v=0\r\n"
            f"o=bticino-sniffer {self.sdp_session_id} 1 IN IP4 {self.local_ip}\r\n"
            "s=Early media snapshot\r\n"
            f"c=IN IP4 {self.local_ip}\r\n"
            "t=0 0\r\n"
            + "".join(media)
        )

    def start(self):
        stop_post_call_fallback("nuova chiamata")
        if self.audio:
            for port in (self.audio["local_port"], self.audio["local_port"] + 1):
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.bind((self.local_ip, port))
                sock.setblocking(False)
                self.audio_sockets.append(sock)
            if self.two_way_enabled and self.audio.get('can_talk') and self.audio['codec'] in INCOMING_AUDIO_CODECS:
                # The panel sends its sound only while it receives ours: send
                # silence (or the viewer's speech) for the whole call.
                try:
                    self.incoming_audio = IncomingAudio(
                        FFMPEG, CONFIG.get('audio_ffmpeg') or FFMPEG, self.audio, self.audio_key,
                        self.audio_sockets,
                        ((self.audio['address'], self.audio['port']),
                         (self.audio['rtcp_address'], self.audio['rtcp_port'])),
                        on_packet=self.forward_audio, log=log)
                    self.incoming_audio.start()
                except Exception as exc:
                    log(f"Audio chiamata non avviato: {type(exc).__name__}")
                    self.incoming_audio = None
        for port in (self.local_port, self.local_port + 1):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((self.local_ip, port))
            sock.setblocking(False)
            self.relay_sockets.append(sock)
        self.relay_sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.relay_thread = threading.Thread(target=self.relay_media, daemon=True)
        self.relay_thread.start()
        # FFmpeg reads the offerer's key because it decrypts packets sent by it.
        input_sdp = (
            "v=0\n"
            "o=- 0 0 IN IP4 127.0.0.1\n"
            "s=SRTP input\n"
            "c=IN IP4 127.0.0.1\n"
            "t=0 0\n"
            f"m=video {self.internal_port} RTP/SAVP {self.payload}\n"
            f"a=rtcp:{self.internal_port + 1}\n"
            f"a=rtpmap:{self.payload} H264/90000\n"
            + (f"a=fmtp:{self.payload} {self.fmtp}\n" if self.fmtp else "")
            + "a=rtcp-fb:* trr-int 5000\n"
            + "a=rtcp-fb:* ccm tmmbr\n"
            + f"a=rtcp-fb:{self.payload} nack pli\n"
            + f"a=rtcp-fb:{self.payload} ccm fir\n"
            + f"a=crypto:{self.crypto_tag} AES_CM_128_HMAC_SHA1_80 inline:{self.remote_key}\n"
            + "a=recvonly\n"
        )
        self.sdp_path.write_text(input_sdp, encoding="utf-8")
        os.chmod(self.sdp_path, 0o600)
        cmd = [
            FFMPEG, "-hide_banner", "-loglevel", "warning", "-nostdin",
            "-protocol_whitelist", "file,udp,rtp,srtp,crypto",
            "-rw_timeout", str(MEDIA_TIMEOUT * 1000000),
            "-i", str(self.sdp_path),
            # Inoltra continuamente l'H.264 decifrato a Homebridge. Il flusso
            # resta confinato al loopback e termina con la sessione SIP.
            "-map", "0:v:0",
            "-c:v", "copy",
            "-mpegts_flags", "+resend_headers",
            "-f", "mpegts",
            f"udp://{LIVE_VIDEO_HOST}:{LIVE_VIDEO_PORT}?pkt_size=1316",
            # Dedicated HKSV-only copy of the same decrypted ring H.264 (panel is
            # Constrained Baseline, IDR every ~1s — ideal for the recorder). On a
            # private loopback port nobody else uses, so recording stays isolated.
            "-map", "0:v:0",
            "-c:v", "copy",
            "-mpegts_flags", "+resend_headers",
            "-f", "mpegts",
            f"udp://{LIVE_VIDEO_HOST}:{HKSV_FEED_PORT}?pkt_size=1316",
            "-map", "0:v:0",
            # Il primo IDR può essere incompleto: scarta l'avvio e salva
            # un frame successivo, quando il decoder si è stabilizzato.
            "-vf", "select=gte(n\\,10)",
            "-frames:v", "1", "-q:v", "2", "-y",
            str(self.snapshot),
        ]
        if ENTRANCE_CLASSIFICATION_ENABLED and ENTRANCE_PROFILES:
            cmd += [
                "-map", "0:v:0",
                "-vf", (
                    f"select=gte(n\\,{ENTRANCE_CLASSIFICATION_FRAME}),"
                    f"scale={ENTRANCE_SIGNATURE_WIDTH}:{ENTRANCE_SIGNATURE_HEIGHT}:"
                    "flags=area,format=gray"
                ),
                "-frames:v", "1", "-q:v", "5", "-y",
                str(self.classification_path),
            ]
        self.process = subprocess.Popen(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            text=True, close_fds=True,
        )
        set_snapshot_pending(self.call_id, True)

    def forward_audio(self, offset, packet):
        for attachment in self.attachments:
            attachment.forward('audio', offset, packet)

    def poll(self):
        for sock in ([] if self.incoming_audio else self.audio_sockets):
            while True:
                try:
                    packet, peer = sock.recvfrom(65535)
                    self.audio_packets += 1
                    if self.attachments and peer[0] == self.audio['address']:
                        offset = self.audio_sockets.index(sock)
                        for attachment in self.attachments:
                            attachment.forward('audio', offset, packet)
                except BlockingIOError:
                    break
        for attachment in self.attachments:
            attachment.poll_return()
        if (not self.classification_reported
                and self.classification_path.exists()
                and self.classification_path.stat().st_size > 0):
            self.classification_reported = True
            try:
                name, distance, reason = classify_entrance_image(self.classification_path)
                elapsed = time.time() - self.started
                api_publish("entrance_detected", call_id=self.call_id, entrance=name,
                                method="visual")
                if name:
                    log(f"ENTRANCE VISUAL: {name} distance={distance:.3f} elapsed={elapsed:.2f}s diagnostic-only")
                else:
                    shown = "n/a" if distance is None else f"{distance:.3f}"
                    log(f"ENTRANCE VISUAL: sconosciuto reason={reason} distance={shown} elapsed={elapsed:.2f}s diagnostic-only")
            except Exception as exc:
                log(f"ENTRANCE VISUAL: errore {type(exc).__name__}: {exc}")
        if (not self.snapshot_reported and self.snapshot.exists()
                and self.snapshot.stat().st_size > 0):
            os.chmod(self.snapshot, 0o600)
            set_snapshot_pending(self.call_id, False)
            self.snapshot_reported = True
            api_publish("snapshot_ready", call_id=self.call_id)
            log(
                f"SNAPSHOT OK: {self.snapshot.name} "
                f"({self.snapshot.stat().st_size} byte); "
                f"audio_udp={self.audio_packets}; live=udp://{LIVE_VIDEO_HOST}:{LIVE_VIDEO_PORT}"
            )
            if ENTRANCE_CLASSIFICATION_ENABLED and not self.classification_reported:
                try:
                    name, distance, reason = classify_entrance_image(self.snapshot)
                    elapsed = time.time() - self.started
                    api_publish("entrance_detected", call_id=self.call_id, entrance=name,
                                    method="visual_fallback")
                    shown = "n/a" if distance is None else f"{distance:.3f}"
                    log(
                        f"ENTRANCE VISUAL FALLBACK: {name or 'sconosciuto'} "
                        f"reason={reason} distance={shown} elapsed={elapsed:.2f}s"
                    )
                except Exception as exc:
                    log(f"ENTRANCE VISUAL FALLBACK: errore {type(exc).__name__}: {exc}")
        if not self.process or self.process.poll() is None:
            return False
        stderr = self.process.stderr.read()[-2000:].strip()
        if not self.snapshot_reported:
            set_snapshot_pending(self.call_id, False)
        log(f"SNAPSHOT FALLITO call={call_reference(self.call_id)} audio_udp={self.audio_packets}: {stderr or 'nessun frame decodificabile'}")
        self.close_audio()
        self.close_relay()
        self.cleanup_files()
        if self.snapshot_reported:
            start_post_call_fallback(self.snapshot)
        return True

    def stop(self, reason):
        set_snapshot_pending(self.call_id, False)
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=2)
        log(f"Media chiuso call={call_reference(self.call_id)}: {reason}")
        self.close_audio()
        self.close_relay()
        self.cleanup_files()
        if self.snapshot_reported:
            start_post_call_fallback(self.snapshot)

    def relay_media(self):
        destinations = {
            self.relay_sockets[0]: ("127.0.0.1", self.internal_port),
            self.relay_sockets[1]: ("127.0.0.1", self.internal_port + 1),
        }
        while not self.relay_stop.is_set():
            try:
                ready, _, _ = select.select(self.relay_sockets, [], [], 0.25)
            except (OSError, ValueError):
                break
            for sock in ready:
                try:
                    packet, _ = sock.recvfrom(65535)
                except (BlockingIOError, OSError):
                    continue
                if sock is self.relay_sockets[0] and not self.rtp_metadata_logged:
                    if len(packet) >= 12 and packet[0] >> 6 == 2:
                        payload = packet[1] & 0x7f
                        marker = int(bool(packet[1] & 0x80))
                        sequence = int.from_bytes(packet[2:4], "big")
                        ssrc = int.from_bytes(packet[8:12], "big")
                        log(
                            f"RTP META call={call_reference(self.call_id)}: "
                            f"ssrc=0x{ssrc:08x} pt={payload} "
                            f"seq={sequence} marker={marker}"
                        )
                        self.rtp_metadata_logged = True
                        self.send_pli(ssrc)
                try:
                    self.relay_sender.sendto(packet, destinations[sock])
                    if self.attachments:
                        offset = self.relay_sockets.index(sock)
                        for attachment in self.attachments:
                            attachment.forward('video', offset, packet)
                except OSError:
                    pass

    def send_pli(self, media_ssrc):
        if self.pli_sent:
            return
        try:
            material = base64.b64decode(self.answer_key, validate=True)
            packet = make_srtcp_pli(
                material, self.feedback_ssrc, media_ssrc, index=0
            )
            self.relay_sockets[1].sendto(
                packet, (self.remote_ip, self.remote_rtcp_port)
            )
            self.pli_sent = True
            log(
                f"SRTCP PLI inviato call={call_reference(self.call_id)}: "
                f"media_ssrc=0x{media_ssrc:08x} -> "
                f"{self.remote_ip}:{self.remote_rtcp_port}"
            )
        except Exception as exc:
            log(
                f"SRTCP PLI fallito call={call_reference(self.call_id)}: "
                f"{type(exc).__name__}: {exc}"
            )

    def close_relay(self):
        self.relay_stop.set()
        if self.relay_thread and self.relay_thread.is_alive():
            self.relay_thread.join(timeout=1)
        for sock in self.relay_sockets:
            try:
                sock.close()
            except OSError:
                pass
        self.relay_sockets = []
        if self.relay_sender:
            try:
                self.relay_sender.close()
            except OSError:
                pass
            self.relay_sender = None

    def close_audio(self):
        if self.incoming_audio:
            log(f"Audio chiamata: ricevuti={self.incoming_audio.panel_packets} voce={self.incoming_audio.talk_bytes} byte")
            self.incoming_audio.close()
            self.incoming_audio = None
        for attachment in self.attachments:
            attachment.close()
        self.attachments = []
        self.reserved_by = None
        for sock in self.audio_sockets:
            try:
                sock.close()
            except OSError:
                pass
        self.audio_sockets = []

    def cleanup_files(self):
        for path in (self.sdp_path, self.classification_path):
            try:
                path.unlink()
            except FileNotFoundError:
                pass

class HomtouchListener:

    def __init__(self):
        self.username, self.account, self.password = load_credentials()
        self.auth_username = load_auth_username(self.username)

        self.sock = None
        self.stream = None

        self.local_ip = None
        self.local_port = None

        self.call_id = f"{uuid.uuid4().hex}@hometouch-listener"
        self.from_tag = token(8)
        self.instance_uuid = str(uuid.uuid4())

        self.cseq = 1

        self.registered = False
        self.next_refresh = 0
        self.media = {}
        self.dialog_tags = {}
        self.incoming_dialogs = {}
        self._last_incoming_state = False
        self.call_commands = CallCommands(self.handle_call_command)

    def handle_call_command(self, request):
        owner = request.get('session_id')
        command = request['command']
        if command == 'open_incoming':
            return open_current_call(self, owner, CONFIG.get('incoming_unlock', False), DOMAIN)
        if command == 'open_entrance':
            if not self.registered:
                return {'ok': False, 'error': 'sip_unavailable'}
            result = ENTRANCE_OPENER.request(request.get('entrance'), self, DOMAIN)
            api_publish("entrance_open", entrance=request.get('entrance'),
                            result=result.get('state') or result.get('error'))
            return result
        if command == 'staircase_light':
            if not self.registered:
                return {'ok': False, 'error': 'sip_unavailable'}
            result = ENTRANCE_OPENER.light(self, DOMAIN)
            api_publish("staircase_light", result=result.get('state') or result.get('error'))
            return result
        if command == 'entrance_status':
            return ENTRANCE_OPENER.status()
        if command == 'ringer_command':
            if not self.registered:
                return {'ok': False, 'error': 'sip_unavailable'}
            result = RINGER.request(request, self, DOMAIN)
            api_publish("ringer", control=request.get('control'),
                        value=result.get('value'),
                        result=result.get('state') or result.get('error'))
            return result
        if command == 'ringer_status':
            return RINGER.status()
        if command == 'incoming_status':
            incoming = False
            if len(self.incoming_dialogs) == 1:
                call_id = next(iter(self.incoming_dialogs))
                capture = self.media.get(call_id)
                incoming = bool(capture and capture.two_way_enabled
                                and capture.audio and capture.audio.get('can_talk'))
            return {'ok': True, 'incoming': incoming}
        if command == 'attach_incoming':
            if len(self.incoming_dialogs) != 1:
                return {'ok': False, 'error': 'no_unique_incoming_call'}
            call_id, dialog = next(iter(self.incoming_dialogs.items()))
            capture = self.media[call_id]
            if not capture.two_way_enabled or not capture.audio or not capture.audio.get('can_talk'):
                return {'ok': False, 'error': 'incoming_audio_not_negotiated'}
            if any(a.owner == owner for a in capture.attachments):
                return {'ok': False, 'error': 'already_attached'}
            attachment = MediaAttachment(capture, owner, request.get('video_port'), request.get('audio_port'))
            result = attachment.description()
            if capture.incoming_audio and request.get('pcm_port') is not None:
                try:
                    capture.incoming_audio.set_listener(request.get('pcm_port'))
                    attachment.pcm_port = request.get('pcm_port')
                    result['pcm'] = True
                except ValueError:
                    attachment.close()
                    return {'ok': False, 'error': 'invalid_pcm_port'}
            # Viewing fans the panel out to every subscriber; nobody is reserved
            # until a viewer talks, so several people can watch at the same time.
            capture.attachments.append(attachment)
            result['talk'] = capture.incoming_audio is not None
            return result
        for call_id, capture in list(self.media.items()):
            attachment = next((a for a in capture.attachments if a.owner == owner), None)
            if attachment is None:
                continue
            dialog = self.incoming_dialogs[call_id]
            if command == 'answer_incoming':
                enabled = request.get('enabled')
                if type(enabled) is not bool:
                    return {'ok': False, 'error': 'invalid_talk_state'}
                # The first viewer to talk reserves the call with 200 OK: the
                # gateway then cancels the panel and the family app, and no other
                # viewer can talk or steal it.
                if enabled or request.get('answer') is True:
                    if capture.reserved_by not in (None, owner):
                        return {'ok': False, 'error': 'incoming_call_owned'}
                    if capture.reserved_by is None:
                        capture.reserved_by = owner
                        dialog.answer(owner, capture.answer_sdp, audio_ready=True)
                        self.publish_incoming_state()
                reserved = capture.reserved_by == owner
                if capture.incoming_audio and reserved:
                    capture.incoming_audio.allow_talk(enabled)
                attachment.allowed = enabled and reserved
                return {'ok': True}
            if command == 'release_incoming':
                if capture.incoming_audio and attachment.pcm_port is not None:
                    capture.incoming_audio.remove_listener(attachment.pcm_port)
                if capture.reserved_by == owner:
                    if capture.incoming_audio:
                        capture.incoming_audio.allow_talk(False)
                    if dialog.state in ('answered', 'established'):
                        dialog.hangup(owner)
                    capture.reserved_by = None
                attachment.allowed = False
                attachment.close()
                if attachment in capture.attachments:
                    capture.attachments.remove(attachment)
                return {'ok': True}
        return {'ok': False, 'error': 'session_mismatch'}


    def learn_gateway(self, raw, media_ip):
        """From a ring received through the cloud: the gateway's local address."""
        if not GATEWAY_DISCOVERY or not is_cloud_server(SERVER_IP):
            return
        text = raw.decode("utf-8", "replace")
        candidates = [media_ip] + re.findall(r"^Contact:.*?@([0-9.]+)", text, re.I | re.M)
        candidates = list(dict.fromkeys(c for c in candidates if is_private_ipv4(c)))
        if candidates:
            threading.Thread(target=self._verify_gateway, args=(candidates,), daemon=True).start()

    def _verify_gateway(self, candidates):
        global SERVER_IP
        for address in candidates:
            if verify_gateway(address):
                atomic_write_text(GATEWAY_FILE, json.dumps({"address": address, "seen": int(time.time())}) + "\n")
                SERVER_IP = address
                log(f"Gateway di casa trovato in rete locale: {address}; "
                    "verrà usato dalla prossima connessione (serve per il live)")
                return

    def connect(self):
        ctx = make_tls_context()

        raw = socket.create_connection(
            (SERVER_IP, SERVER_PORT),
            timeout=15
        )

        self.sock = ctx.wrap_socket(
            raw,
            server_hostname=DOMAIN
        )

        self.stream = SIPStream(self.sock)

        self.local_ip, self.local_port = self.sock.getsockname()[:2]

        log(
            f"TLS collegato: "
            f"{self.local_ip}:{self.local_port} -> "
            f"{SERVER_IP}:{SERVER_PORT}"
        )


    def send(self, text):
        self.sock.sendall(text.encode("utf-8"))


    def build_register(self, authorization=None, expires=REGISTER_EXPIRES):
        uri = f"sip:{DOMAIN}"

        identity = f"sip:{self.username}@{DOMAIN}"

        branch = f"z9hG4bK{token(8)}"

        contact = (
            f'<sip:{self.username}@'
            f'{self.local_ip}:{self.local_port};transport=tls>'
            f';+sip.instance="<urn:uuid:{self.instance_uuid}>"'
            f';reg-id=1'
        )

        cseq = self.cseq
        self.cseq += 1

        lines = [
            f"REGISTER {uri} SIP/2.0",
            (
                f"Via: SIP/2.0/TLS "
                f"{self.local_ip}:{self.local_port};"
                f"branch={branch};rport"
            ),
            "Max-Forwards: 70",
            f"From: <{identity}>;tag={self.from_tag}",
            f"To: <{identity}>",
            f"Call-ID: {self.call_id}",
            f"CSeq: {cseq} REGISTER",
            f"Contact: {contact};expires={expires}",
            f"Expires: {expires}",
            "Supported: replaces, outbound, gruu",
            (
                "Allow: INVITE, ACK, CANCEL, OPTIONS, BYE, "
                "REFER, NOTIFY, MESSAGE, SUBSCRIBE, INFO, UPDATE"
            ),
            f"User-Agent: {USER_AGENT}",
        ]

        if authorization:
            lines.append(f"Authorization: {authorization}")

        lines += [
            "Content-Length: 0",
            "",
            "",
        ]

        return "\r\n".join(lines)


    def wait_register_response(self):
        deadline = time.time() + 15

        while time.time() < deadline:
            remaining = max(1, deadline - time.time())

            raw = self.stream.read_message(
                timeout=min(remaining, 5)
            )

            first = sip_first_line(raw)

            log(f"REGISTER RX: {first}")

            code = status_code(raw)

            if code is not None:
                return raw

            # Se per assurdo arriva già qualche richiesta
            self.handle_request(raw)

        raise TimeoutError("nessuna risposta al REGISTER")


    def register(self):
        log("Invio REGISTER iniziale")

        self.send(self.build_register())

        response = self.wait_register_response()

        code = status_code(response)

        if code == 200:
            self.registration_success(response)
            return

        if code not in (401, 407):
            raise RuntimeError(
                f"REGISTER rifiutato: {sip_first_line(response)}"
            )

        headers, _ = sip_headers(response)

        challenge_value = (
            headers.get("www-authenticate")
            or headers.get("proxy-authenticate")
        )

        if not challenge_value:
            raise RuntimeError(
                "401/407 senza WWW-Authenticate/Proxy-Authenticate"
            )

        challenge = parse_digest_challenge(challenge_value)

        auth = digest_authorization(
            username=self.auth_username,
            password=self.password,
            method="REGISTER",
            uri=f"sip:{DOMAIN}",
            challenge=challenge,
        )

        log("Challenge Digest ricevuta; invio REGISTER autenticato")

        self.send(
            self.build_register(
                authorization=auth
            )
        )

        response = self.wait_register_response()

        code = status_code(response)

        if code != 200:
            raise RuntimeError(
                "REGISTER autenticato fallito: "
                + sip_first_line(response)
            )

        self.registration_success(response)


    def registration_success(self, raw):
        if not API_BUS.snapshot_state()["sip_registered"]:
            api_publish("sip_registered")
        headers, _ = sip_headers(raw)

        expiry = REGISTER_EXPIRES

        if headers.get("expires"):
            try:
                expiry = int(headers["expires"])
            except Exception:
                pass

        contact = headers.get("contact", "")

        match = re.search(
            r"expires\s*=\s*(\d+)",
            contact,
            flags=re.I,
        )

        if match:
            try:
                expiry = int(match.group(1))
            except Exception:
                pass

        # mai aspettare troppo vicino alla scadenza
        refresh_after = max(
            60,
            expiry - min(REFRESH_MARGIN, max(30, expiry // 5))
        )

        self.next_refresh = time.time() + refresh_after
        self.registered = True

        log(
            f"REGISTRAZIONE SIP OK — expires={expiry}s, "
            f"rinnovo fra circa {refresh_after}s"
        )


    def respond_basic(self, raw, code, reason, to_tag=None, body=None):
        headers, multi = sip_headers(raw)

        lines = [
            f"SIP/2.0 {code} {reason}"
        ]

        for via in multi.get("via", []):
            lines.append(f"Via: {via}")

        for hname, pretty in [
            ("from", "From"),
            ("to", "To"),
            ("call-id", "Call-ID"),
            ("cseq", "CSeq"),
        ]:
            if headers.get(hname):
                value = headers[hname]
                if hname == "to" and to_tag and ";tag=" not in value.lower():
                    value += f";tag={to_tag}"
                lines.append(
                    f"{pretty}: {value}"
                )

        lines.append(f"User-Agent: {USER_AGENT}")
        if body is not None:
            lines += ["Content-Type: application/sdp", f"Content-Length: {len(body.encode('utf-8'))}", "", body]
        else:
            lines += ["Content-Length: 0", "", ""]

        self.send("\r\n".join(lines))


    def parse_video_offer(self, raw):
        body = sip_body(raw)
        lines = body.replace("\r", "").split("\n")
        media_order = []
        for line in lines:
            if line.startswith("m="):
                parts = line[2:].split()
                if len(parts) >= 4:
                    media_order.append((parts[0], parts[2], parts[3:]))
        video_index = next((i for i, x in enumerate(lines) if x.startswith("m=video ")), None)
        if video_index is None:
            raise RuntimeError("INVITE senza m=video")
        media = lines[video_index:]
        next_media = next((i for i, x in enumerate(media[1:], 1) if x.startswith("m=")), len(media))
        media = media[:next_media]
        mparts = media[0].split()
        remote_rtp_port = int(mparts[1])
        remote_rtcp_port = remote_rtp_port + 1
        for line in media:
            match = re.match(r"a=rtcp:(\d+)", line, re.I)
            if match:
                remote_rtcp_port = int(match.group(1))
                break
        remote_ip = sdp_value("\n".join(media), "c=IN IP4 ")
        if not remote_ip:
            remote_ip = sdp_value(body, "c=IN IP4 ") or SERVER_IP
        offered_payloads = mparts[3:]
        payload = None
        for line in media:
            match = re.match(r"a=rtpmap:(\d+)\s+H264/90000", line, re.I)
            if match and match.group(1) in offered_payloads:
                payload = match.group(1)
                break
        if payload is None:
            raise RuntimeError("nessun payload H264/90000 offerto")
        fmtp = ""
        for line in media:
            match = re.match(rf"a=fmtp:{re.escape(payload)}\s+(.+)", line, re.I)
            if match:
                fmtp = match.group(1).strip()
                break
        selected = None
        for line in media:
            match = re.match(
                r"a=crypto:(\d+)\s+AES_CM_128_HMAC_SHA1_80\s+inline:([^|\s]+)",
                line, re.I,
            )
            if match:
                selected = (match.group(1), match.group(2))
                break
        if selected is None:
            raise RuntimeError("AES_CM_128_HMAC_SHA1_80 SDES non offerto")
        try:
            key = base64.b64decode(selected[1], validate=True)
        except Exception as exc:
            raise RuntimeError(f"chiave SDES non valida: {exc}") from exc
        if len(key) != 30:
            raise RuntimeError(f"chiave SDES lunga {len(key)} byte, attesi 30")
        audio = None
        audio_index = next((i for i, x in enumerate(lines) if x.startswith("m=audio ")), None)
        if audio_index is not None:
            audio_lines = lines[audio_index:]
            audio_end = next((i for i, x in enumerate(audio_lines[1:], 1) if x.startswith("m=")), len(audio_lines))
            audio_lines = audio_lines[:audio_end]
            audio_parts = audio_lines[0].split()
            audio_payloads = audio_parts[3:]
            audio_map = None
            for line in audio_lines:
                match = re.match(r"a=rtpmap:(\d+)\s+([^\s]+)", line, re.I)
                if match and match.group(1) in audio_payloads:
                    audio_map = (match.group(1), match.group(2))
                    break
            audio_crypto = None
            for line in audio_lines:
                match = re.match(
                    r"a=crypto:(\d+)\s+AES_CM_128_HMAC_SHA1_80\s+inline:([^|\s]+)",
                    line, re.I,
                )
                if match:
                    audio_crypto = (match.group(1), match.group(2))
                    break
            if audio_map and audio_crypto:
                audio = {
                    "payload": audio_map[0], "rtpmap": audio_map[1],
                    "crypto_tag": audio_crypto[0], "remote_key": audio_crypto[1],
                }
        return (payload, fmtp, selected[0], selected[1], media_order, audio,
                remote_ip, remote_rtcp_port)


    def start_early_media(self, raw):
        headers, _ = sip_headers(raw)
        call_id = headers.get("call-id", uuid.uuid4().hex)
        existing = self.media.get(call_id)
        if existing is not None:
            # Retransmitted INVITEs must not replace a live receiver or ring twice.
            dialog = self.incoming_dialogs.get(call_id)
            if dialog and dialog.answer_packet:
                self.send(dialog.answer_packet)
            else:
                self.respond_basic(raw, 183, "Session Progress",
                                   self.dialog_tags[call_id], existing.answer_sdp)
            return
        to_tag = self.dialog_tags.setdefault(call_id, token(8))
        dialog = IncomingDialog(
            raw, f"<sip:{self.username}@{self.local_ip}:{self.local_port};transport=tls>",
            self.send, to_tag=to_tag,
        )
        (payload, fmtp, crypto_tag, remote_key, media_order, audio,
         remote_ip, remote_rtcp_port) = self.parse_video_offer(raw)
        self.learn_gateway(raw, remote_ip)
        # Negotiate a codec the audio bridge can actually decode, not simply
        # the first advertised codec (which may be unsupported G729).
        try:
            selected_audio = parse_audio_offer(sip_body(raw))
        except ValueError:
            selected_audio = None
            log("Audio offerto non supportato; video mantenuto senza audio")
        audio = None
        if selected_audio and selected_audio['can_listen']:
            codec = selected_audio['codec']
            rtpmap = 'opus/48000/2' if codec == 'OPUS' else f'{codec}/8000'
            audio = dict(selected_audio, rtpmap=rtpmap,
                         remote_key=base64.b64encode(selected_audio['material']).decode('ascii'))
        local_port = reserve_udp_pair(self.local_ip)
        internal_port = reserve_udp_pair(
            "127.0.0.1", start=INTERNAL_MEDIA_PORT_START,
            end=INTERNAL_MEDIA_PORT_END,
        )
        if audio:
            audio["local_port"] = reserve_udp_pair(
                self.local_ip, {local_port, local_port + 1}
            )
        capture = EarlyMediaCapture(
            call_id, self.local_ip, local_port, internal_port, payload, fmtp,
            remote_key, crypto_tag, media_order, audio, remote_ip,
            remote_rtcp_port,
        )
        capture.start()
        # Give FFmpeg a brief chance to bind before advertising the port.
        time.sleep(0.15)
        if capture.process.poll() is not None:
            error = capture.process.stderr.read()[-2000:].strip()
            set_snapshot_pending(call_id, False)
            capture.cleanup_files()
            raise RuntimeError(f"FFmpeg non ha aperto RTP: {error}")
        self.media[call_id] = capture
        self.incoming_dialogs[call_id] = dialog
        self.publish_incoming_state()
        api_publish("ring", call_id=call_id)
        if IPC_MODULE is not None:
            notify_ipc_ring(capture.snapshot)
            log("HOMEKIT IPC: suonata accodata senza attendere lo snapshot")
            IPC_MODULE.handle_request({"command": "notify_media", "call_id": call_id, "rtp_port": local_port, "rtcp_port": local_port + 1})
        to_tag = self.dialog_tags.setdefault(call_id, token(8))
        self.respond_basic(raw, 183, "Session Progress", to_tag, capture.answer_sdp)
        log(
            f"183 inviato: call={call_reference(call_id)} RTP/SRTP attivo "
            f"H264 PT={payload} crypto-tag={crypto_tag} "
            f"audio={audio['local_port'] if audio else 'rifiutato'}"
        )


    def maintain_media(self):
        for call_id, capture in list(self.media.items()):
            if capture.poll():
                self.media.pop(call_id, None)
                api_publish("call_ended", call_id=call_id, reason="media_ended")
            elif time.time() - capture.started > self.media_limit(call_id):
                capture.stop("timeout")
                self.media.pop(call_id, None)
                api_publish("call_ended", call_id=call_id, reason="timeout")
        for call_id in list(self.incoming_dialogs):
            if call_id not in self.media:
                self.incoming_dialogs.pop(call_id, None)
                self.dialog_tags.pop(call_id, None)
        self.publish_incoming_state()


    def media_limit(self, call_id):
        # Unanswered rings only feed snapshots and notifications; once answered
        # from Home, the conversation must not be cut after 35 seconds.
        dialog = self.incoming_dialogs.get(call_id)
        if dialog is not None and dialog.state in ('answered', 'established'):
            return ANSWERED_MEDIA_TIMEOUT
        return MEDIA_TIMEOUT + 5

    def publish_incoming_state(self):
        if IPC_MODULE is None:
            return
        dialog = next(iter(self.incoming_dialogs.values()), None)
        state = ({"state": dialog.state, "audio_ready": False,
                  "two_way_available": self.media[dialog.call_id].two_way_enabled}
                 if dialog else None)
        # Publish only when the state actually changes: the main loop calls this
        # every tick, and re-pushing the same state dozens of times a second is
        # wasted work (lock + dict copy) with no effect on the plugin or HA.
        if state == self._last_incoming_state:
            return
        self._last_incoming_state = state
        IPC_MODULE.set_incoming_state(state)


    def stop_media_for(self, raw, reason):
        headers, _ = sip_headers(raw)
        call_id = headers.get("call-id", "")
        capture = self.media.pop(call_id, None)
        if capture:
            capture.stop(reason)
            api_publish("call_ended", call_id=call_id, reason=reason)
        self.incoming_dialogs.pop(call_id, None)
        self.dialog_tags.pop(call_id, None)
        self.publish_incoming_state()


    def save_raw(self, raw, kind):
        if not SAVE_RAW_SIP:
            return None
        filename = (
            LOGDIR
            / f"{stamp()}_{kind}_{uuid.uuid4().hex[:8]}.sip"
        )

        filename.write_bytes(raw)

        os.chmod(filename, 0o600)

        return filename


    def analyse_invite(self, raw):
        body = sip_body(raw)

        path = self.save_raw(raw, "INVITE")

        log("=" * 70)
        if path:
            log(f"INVITE SALVATO: {path.name}")
        else:
            log("INVITE RAW: salvataggio disabilitato")

        fingerprints = entrance_fingerprints(raw)
        log("ENTRANCE META v1: " + json.dumps(
            fingerprints, sort_keys=True, separators=(",", ":")
        ))

        video_lines = re.findall(
            r"(?im)^m=video.*$",
            body
        )

        if video_lines:
            for item in video_lines:
                log(f"VIDEO: {item.strip()}")
        else:
            log("VIDEO: nessuna riga m=video")

        h264 = re.findall(
            r"(?im)^a=rtpmap:.*H264.*$",
            body
        )

        for item in h264:
            log(f"H264: {item.strip()}")

        fmtp = re.findall(
            r"(?im)^a=fmtp:.*$",
            body
        )

        for item in fmtp:
            log(f"FMTP: {item.strip()}")

        crypto = re.findall(
            r"(?im)^a=crypto:.*$",
            body
        )

        if crypto:
            log(
                f"SRTP: presenti {len(crypto)} "
                f"parametri crypto "
                f"({'conservati nel file raw' if path else 'non salvati'})"
            )

        log("=" * 70)


    def handle_request(self, raw):
        first = sip_first_line(raw)

        method = first.split(" ", 1)[0].upper()

        log(f"SIP RX: {method or 'UNKNOWN'}")

        headers, _ = sip_headers(raw)
        dialog = self.incoming_dialogs.get(headers.get("call-id", ""))
        if dialog and method in ("CANCEL", "BYE", "ACK"):
            dialog.receive(raw)
            if dialog.state == "closed":
                self.stop_media_for(raw, f"{method} ricevuto")
            self.publish_incoming_state()
            return

        if method == "INVITE":
            self.analyse_invite(raw)
            self.respond_basic(
                raw,
                100,
                "Trying"
            )
            log("100 Trying inviato")
            try:
                self.start_early_media(raw)
            except Exception as exc:
                log(f"Early media non avviato: {type(exc).__name__}: {exc}")

        elif method == "OPTIONS":
            self.save_raw(raw, "OPTIONS")
            self.respond_basic(
                raw,
                200,
                "OK"
            )

        elif method == "CANCEL":
            self.save_raw(
                raw,
                "CANCEL"
            )

            self.respond_basic(
                raw,
                200,
                "OK"
            )
            self.stop_media_for(raw, "CANCEL ricevuto")

        elif method == "BYE":
            self.save_raw(
                raw,
                "BYE"
            )

            self.respond_basic(
                raw,
                200,
                "OK"
            )
            self.stop_media_for(raw, "BYE ricevuto")

        elif method in (
            "MESSAGE",
            "NOTIFY",
            "INFO",
        ):
            self.save_raw(
                raw,
                method
            )

            self.respond_basic(
                raw,
                200,
                "OK"
            )

        elif method == "ACK":
            self.save_raw(
                raw,
                "ACK"
            )

        else:
            self.save_raw(
                raw,
                method or "UNKNOWN"
            )


    def loop(self):
        global API_COMMANDS
        self.connect()
        self.register()
        API_COMMANDS = self.call_commands
        if IPC_MODULE is not None:
            IPC_MODULE._incoming_commands = self.call_commands

        log(
            "Listener operativo. "
            "In attesa di chiamate..."
        )

        while RUNNING:

            self.call_commands.drain()
            ENTRANCE_OPENER.tick(self, DOMAIN)
            RINGER.tick()

            self.maintain_media()

            if time.time() >= self.next_refresh:
                # Don't re-REGISTER while a doorbell call is in progress: a
                # renewal can perturb our branch of the gateway's call fork and
                # make us miss/drop the ring. Defer up to 45 s (doorbell calls
                # are short; the registration expiry margin is ~90 s), then renew
                # regardless so a stuck dialog can never cost us the registration.
                if self.incoming_dialogs and time.time() < self.next_refresh + 45:
                    pass
                else:
                    log("Rinnovo registrazione SIP")
                    # Re-REGISTER sul medesimo socket TLS: nessun buco volontario.
                    self.register()
                    log("Rinnovo completato sulla stessa connessione TLS")

            try:
                raw = self.stream.read_message(
                    timeout=0.1
                )

            except socket.timeout:
                continue

            first = sip_first_line(raw)

            if first.startswith("SIP/2.0"):
                headers, _ = sip_headers(raw)
                if ENTRANCE_OPENER.on_response(headers.get('call-id', ''), first):
                    continue
                if RINGER.on_response(headers.get('call-id', ''), first):
                    continue
                dialog = self.incoming_dialogs.get(headers.get('call-id', ''))
                if dialog:
                    dialog.receive(raw)
                    if dialog.state == 'closed':
                        self.stop_media_for(raw, 'dialogo concluso')
                    continue
                log(f"SIP response inattesa: {first}")
                try:
                    path = self.save_raw(raw, "RESPONSE")
                    log(f"Segnalazione successiva salvata: {path.name}")
                except Exception as exc:
                    log(f"Impossibile salvare response: {exc}")
                continue

            self.handle_request(raw)


    def close(self):
        global API_COMMANDS
        if API_COMMANDS is self.call_commands:
            API_COMMANDS = None
        self.call_commands.close()
        if IPC_MODULE is not None and IPC_MODULE._incoming_commands is self.call_commands:
            IPC_MODULE._incoming_commands = None
        for capture in list(self.media.values()):
            capture.stop("connessione SIP chiusa")
        self.media.clear()
        self.incoming_dialogs.clear()
        self.dialog_tags.clear()
        self.publish_incoming_state()
        try:
            if self.sock:
                self.sock.close()
        except Exception:
            pass

        self.sock = None
        self.stream = None
        self.registered = False


def signal_handler(signum, frame):
    global RUNNING

    RUNNING = False
    log(
        f"Segnale {signum} ricevuto; "
        "arresto listener"
    )


signal.signal(
    signal.SIGTERM,
    signal_handler
)

signal.signal(
    signal.SIGINT,
    signal_handler
)


def sip_account_common_name():
    """The certificate's CN is the dedicated SIP account, kept in the credentials."""
    try:
        return json.loads(CREDS_FILE.read_text(encoding="utf-8")).get("SipAccount")
    except (OSError, ValueError, AttributeError):
        return None


def certificate_renewal_loop():
    """Daily: renew the client certificate when it nears expiry and auto-renewal
    is enabled. Reuses the existing private key, so the next reconnection picks
    up the new certificate with no restart. Never lets an error stop the loop."""
    import bticino_onboard
    while RUNNING:
        try:
            renewal = bticino_onboard.load_renewal(RENEWAL_FILE)
            common_name = sip_account_common_name()
            if renewal.get("enabled") and renewal.get("password") and common_name:
                result = bticino_onboard.renew_if_due(
                    cert_path=CERT_FILE, key_path=KEY_FILE, ca_path=CA_FILE,
                    common_name=common_name, renewal=renewal,
                    threshold_days=RENEWAL_THRESHOLD_DAYS, openssl=OPENSSL, log=log)
                if result.get("renewed"):
                    log("Certificato rinnovato: sarà usato alla prossima riconnessione")
        except Exception as exc:  # pragma: no cover - the loop must outlive any error
            log(f"Rinnovo certificato: errore nel ciclo ({type(exc).__name__})")
        waited = 0.0
        while RUNNING and waited < RENEWAL_CHECK_SECONDS:
            time.sleep(min(5.0, RENEWAL_CHECK_SECONDS - waited))
            waited += 5.0


def start_certificate_renewal():
    threading.Thread(target=certificate_renewal_loop, name="bticino-cert-renew",
                     daemon=True).start()


def main():
    global ENTRANCE_PROFILES, IPC_MODULE, ENTRANCE_OPENER, RINGER
    validate_runtime_settings()
    ENTRANCE_OPENER = EntranceOpener.from_config(CONFIG, log=log)
    RINGER = RingerControl.from_config(CONFIG, log=log)
    BASE.mkdir(
        parents=True,
        exist_ok=True
    )

    LOGDIR.mkdir(
        parents=True,
        exist_ok=True
    )
    SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(LOGDIR, 0o700)
    os.chmod(SNAPSHOT_DIR, 0o700)
    os.chmod(RUNTIME_DIR, 0o700)
    ensure_placeholder_snapshot()
    ipc_server = None
    ipc_thread = None
    if os.environ.get("BTICINO_IPC_ENABLED", "0") == "1":
        import bticino_ipc
        IPC_MODULE = bticino_ipc
        bticino_ipc.SNAPSHOT_DIR = SNAPSHOT_DIR
        bticino_ipc._connection_status = API_BUS.connection_status
        bticino_ipc._open_entrance = api_command
        # A listener that crashed leaves its socket behind; the next start would
        # then fail with "Address already in use" forever.
        bticino_ipc.remove_stale_socket(bticino_ipc.SOCKET_PATH)
        ipc_server = bticino_ipc.IPCServer(str(bticino_ipc.SOCKET_PATH), bticino_ipc._Handler)
        atexit.register(lambda: bticino_ipc.SOCKET_PATH.unlink(missing_ok=True))
        os.chmod(bticino_ipc.SOCKET_PATH, 0o660)
        try:
            os.chown(bticino_ipc.SOCKET_PATH, os.getuid(), grp.getgrnam("staff").gr_gid)
        except (AttributeError, KeyError, PermissionError):
            pass
        ipc_thread = threading.Thread(target=ipc_server.serve_forever, name="bticino-ipc", daemon=True)
        ipc_thread.start()
        log(f"IPC locale attivo: {bticino_ipc.SOCKET_PATH}")
    if ENTRANCE_CLASSIFICATION_ENABLED:
        ENTRANCE_PROFILES = load_entrance_profiles()
        if len(ENTRANCE_PROFILES) < 2:
            raise RuntimeError("classificazione ingressi attiva ma servono almeno due profili")
    snapshot_server = start_snapshot_server()
    lan_snapshot_server = start_lan_snapshot_server()
    try:
        API_BUS.seed_last_ring(last_ring_from_snapshots())
    except (OSError, ValueError) as exc:
        log(f"Ultima suonata non ripristinata: {type(exc).__name__}")
    api_server = bticino_api.start(CONFIG, API_BUS, api_info, api_command, api_snapshot, log=log)
    start_post_call_fallback(latest_snapshot())
    start_certificate_renewal()

    log("=" * 70)
    log("HOMETOUCH SIP diagnostic listener")
    log(
        f"Server: {SERVER_IP}:{SERVER_PORT}"
    )
    if is_cloud_server(SERVER_IP):
        log("Collegato al server cloud: le chiamate alla telecamera (live) funzionano solo "
            "con il gateway di casa, che verrà cercato alla prossima suonata")
    log(
        f"Domain: {DOMAIN}"
    )
    log(f"Pool RTP/RTCP: UDP {MEDIA_PORT_START}-{MEDIA_PORT_END}")
    if ENTRANCE_CLASSIFICATION_ENABLED:
        log(f"Classificazione ingressi diagnostica: {len(ENTRANCE_PROFILES)} profili, frame={ENTRANCE_CLASSIFICATION_FRAME}")
    if ENTRANCE_OPENER.enabled:
        log(f"Apertura ingressi attiva: {', '.join(sorted(ENTRANCE_OPENER.entrances))}; impulso {ENTRANCE_OPENER.pulse_seconds}s")
    if ENTRANCE_OPENER.staircase_light is not None:
        log(f"Luce scale attiva (indirizzo {ENTRANCE_OPENER.staircase_light})")
    if RINGER.enabled:
        log(f"Controlli suoneria attivi (muto, segreteria{', volume' if RINGER.volume_enabled else ''}); stato ottimistico, nessuna lettura")
    log("=" * 70)

    reconnect_delay = max(0.0, RECONNECT_INITIAL_DELAY)

    while RUNNING:

        client = HomtouchListener()
        connected_at = time.monotonic()
        delay = reconnect_delay

        try:
            client.loop()

        except Exception as e:
            api_publish("sip_disconnected", reason=type(e).__name__)
            connected_for = time.monotonic() - connected_at
            log(
                f"Connessione/listener interrotto: "
                f"{type(e).__name__}: {e}"
            )
            delay = next_reconnect_delay(reconnect_delay, connected_for)
            reconnect_delay = delay

        finally:
            client.close()

        if RUNNING:
            log(f"Riconnessione SIP fra {delay:.2f}s")
            time.sleep(delay)

    snapshot_server.shutdown()
    snapshot_server.server_close()
    if api_server is not None:
        api_server.shutdown()
        api_server.server_close()
    if ipc_server is not None:
        ipc_server.shutdown()
        ipc_server.server_close()
        bticino_ipc.SOCKET_PATH.unlink(missing_ok=True)
    stop_post_call_fallback("arresto listener")
    log("Listener terminato")


if __name__ == "__main__":
    main()
