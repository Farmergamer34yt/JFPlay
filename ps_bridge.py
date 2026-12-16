import asyncio
import fractions
import inspect
import json
import logging
import os
import socket
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import av
import numpy as np
import pyee
from aiortc import MediaStreamTrack

# Compatibility shim: pyremoteplay 0.7.6 expects ExecutorEventEmitter on top-level pyee,
# while newer pyee versions (pulled in by aiortc) moved it to pyee.executor.
if not hasattr(pyee, "ExecutorEventEmitter"):
    try:
        from pyee.executor import ExecutorEventEmitter
    except ImportError:
        from pyee.asyncio import AsyncIOEventEmitter as ExecutorEventEmitter
    pyee.ExecutorEventEmitter = ExecutorEventEmitter

PS5_CLIENT_VERSION = int(os.getenv("PS5_CLIENT_VERSION", "12"))

PYREMOTEPLAY_ERROR = ""
try:
    from pyremoteplay import RPDevice, protobuf as _rp_protobuf
    from pyremoteplay.receiver import AVReceiver, QueueReceiver

    # Patch Takion BIG payload client_version so modern PS5 firmware accepts the handshake
    for _obj in [_rp_protobuf, *vars(_rp_protobuf).values()]:
        if isinstance(_obj, type) or _obj is _rp_protobuf:
            _orig = getattr(_obj, "big_payload", None)
            if callable(_orig):
                _sig = inspect.signature(_orig)

                def _make_wrapper(fn, sig, is_cls):
                    def _wrapped(*args, **kwargs):
                        bound = sig.bind_partial(*args, **kwargs)
                        bound.arguments["client_version"] = PS5_CLIENT_VERSION
                        return fn(*bound.args, **bound.kwargs)

                    return staticmethod(_wrapped) if is_cls else _wrapped

                setattr(
                    _obj,
                    "big_payload",
                    _make_wrapper(_orig, _sig, isinstance(_obj, type)),
                )

    # Compatibility shim: newer PyAV renamed Flags.LOW_DELAY -> Flags.low_delay
    def _patched_video_codec(codec_name: str):
        codec_ctx = av.CodecContext.create(codec_name, "r")
        flags = av.codec.context.Flags
        codec_ctx.flags = getattr(
            flags, "LOW_DELAY", getattr(flags, "low_delay", 0x00080000)
        )
        return codec_ctx

    AVReceiver.video_codec = staticmethod(_patched_video_codec)

    HAS_PYREMOTEPLAY = True
except Exception as exc:
    HAS_PYREMOTEPLAY = False
    PYREMOTEPLAY_ERROR = str(exc)

logger = logging.getLogger("jfplay.bridge")

DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
CONSOLES_FILE = DATA_DIR / "consoles.json"


class ConsoleStore:
    def __init__(self, path: Path = CONSOLES_FILE):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            self._save([])

    def _save(self, items: List[Dict[str, Any]]) -> None:
        self.path.write_text(json.dumps(items, indent=2), encoding="utf-8")

    def list_all(self) -> List[Dict[str, Any]]:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return []

    def upsert(self, console: Dict[str, Any]) -> Dict[str, Any]:
        items = self.list_all()
        for idx, item in enumerate(items):
            if item["ip"] == console["ip"]:
                items[idx] = {**item, **console}
                self._save(items)
                return items[idx]
        items.append(console)
        self._save(items)
        return console

    def delete(self, ip: str) -> None:
        items = [c for c in self.list_all() if c["ip"] != ip]
        self._save(items)

    def get(self, ip: str) -> Optional[Dict[str, Any]]:
        return next((c for c in self.list_all() if c["ip"] == ip), None)


def probe_udp_playstation(ip: str, port: int = 9302, timeout: float = 1.0) -> Dict[str, Any]:
    """Quick DDP probe for PS5 (9302) or PS4 (987) status."""
    payload = b"SRCH * HTTP/1.1\ndevice-discovery-protocol-version:00030010\n"
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout)
    try:
        sock.sendto(payload, (ip, port))
        data, _ = sock.recvfrom(2048)
        text = data.decode("utf-8", errors="ignore")
        lines = text.splitlines()
        code = lines[0].split(" ")[1] if lines else "000"
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        state = "awake" if code == "200" else "standby" if code == "620" else "unknown"
        return {
            "online": True,
            "state": state,
            "name": headers.get("host-name", "PlayStation"),
            "type": headers.get("host-type", "PS5" if port == 9302 else "PS4"),
            "host_id": headers.get("host-id", ""),
        }
    except Exception:
        return {"online": False, "state": "offline"}
    finally:
        sock.close()


class TestPatternVideoTrack(MediaStreamTrack):
    """60fps synthetic video track for testing WebRTC & Gamepad latency without a console."""
    kind = "video"

    def __init__(self, fps: int = 60, width: int = 1280, height: int = 720):
        super().__init__()
        self.fps = fps
        self.width = width
        self.height = height
        self._start = time.time()
        self._pts = 0
        self.last_input: Dict[str, Any] = {}

    async def recv(self) -> av.VideoFrame:
        self._pts += 1
        target_time = self._start + (self._pts / self.fps)
        wait = target_time - time.time()
        if wait > 0:
            await asyncio.sleep(wait)

        img = np.zeros((self.height, self.width, 3), dtype=np.uint8)
        img[:, :, 0] = 15
        img[:, :, 1] = 20
        img[:, :, 2] = 32

        x = (self._pts * 14) % self.width
        img[:, max(0, x - 6):min(self.width, x + 6), :] = [56, 189, 248]

        lx = float(self.last_input.get("lx", 0.0))
        ly = float(self.last_input.get("ly", 0.0))
        cx = int(self.width / 2 + lx * 260)
        cy = int(self.height / 2 + ly * 180)
        img[max(0, cy - 18):min(self.height, cy + 18), max(0, cx - 18):min(self.width, cx + 18), :] = [34, 197, 94]

        frame = av.VideoFrame.from_ndarray(img, format="rgb24")
        frame.pts = self._pts
        frame.time_base = fractions.Fraction(1, self.fps)
        return frame


class RemotePlayVideoTrack(MediaStreamTrack):
    """Bridges decoded pyremoteplay video frames into a WebRTC MediaStreamTrack."""
    kind = "video"

    def __init__(self, frame_queue: asyncio.Queue, fps: int = 60):
        super().__init__()
        self.frame_queue = frame_queue
        self.fps = fps
        self._pts = 0

    async def recv(self) -> av.VideoFrame:
        frame = await self.frame_queue.get()
        if frame.format.name != "yuv420p":
            frame = frame.reformat(format="yuv420p")
        self._pts += 1
        frame.pts = self._pts
        frame.time_base = fractions.Fraction(1, self.fps)
        return frame


if HAS_PYREMOTEPLAY:
    class WebRTCReceiver(QueueReceiver):
        """Event-driven receiver that pushes decoded frames straight into asyncio.Queue."""

        def __init__(self, loop: asyncio.AbstractEventLoop, frame_queue: asyncio.Queue):
            super().__init__(max_frames=2)
            self._loop = loop
            self._frame_queue = frame_queue
            self._frames_received = 0

        def handle_video(self, frame: av.VideoFrame) -> None:
            self._frames_received += 1
            if self._frames_received == 1:
                logger.info(
                    "First PS5 video frame received: %sx%s (%s)",
                    frame.width,
                    frame.height,
                    frame.format.name,
                )
            self._loop.call_soon_threadsafe(self._enqueue, frame)

        def _enqueue(self, frame: av.VideoFrame) -> None:
            if self._frame_queue.full():
                try:
                    self._frame_queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                self._frame_queue.put_nowait(frame)
            except asyncio.QueueFull:
                pass


class PlayStationSession:
    """Manages one active browser-to-PlayStation (or test) streaming session."""

    def __init__(self, console: Dict[str, Any]):
        self.console = console
        self.device: Any = None
        self.frame_queue: asyncio.Queue = asyncio.Queue(maxsize=4)
        self.is_test = console.get("ip") == "test-pattern"
        self.video_track: MediaStreamTrack = (
            TestPatternVideoTrack() if self.is_test else RemotePlayVideoTrack(self.frame_queue)
        )
        self.input_packets = 0
        self.last_input: Dict[str, Any] = {}
        self._prev_buttons: Dict[str, bool] = {}
        self._active = False

    async def start(self) -> None:
        self._active = True
        if self.is_test:
            logger.info("Started Test Pattern WebRTC session")
            return

        if not HAS_PYREMOTEPLAY:
            raise RuntimeError(f"pyremoteplay import failed: {PYREMOTEPLAY_ERROR}")

        ip = self.console["ip"]
        psn_user = self.console.get("psn_user")
        if not psn_user:
            raise RuntimeError("Console is not paired yet. Click 'Pair' and enter your 8-digit PIN.")

        self.device = RPDevice(ip)
        await self.device.async_get_status()
        if not self.device.is_on:
            self.device.wakeup(psn_user)
            await asyncio.sleep(5)

        loop = asyncio.get_running_loop()
        receiver = WebRTCReceiver(loop, self.frame_queue)
        self.device.create_session(
            psn_user,
            receiver=receiver,
            resolution=self.console.get("resolution", "1080p"),
            fps=int(self.console.get("fps", 60)),
        )
        await self.device.connect()

        if getattr(self.device, "controller", None):
            self.device.controller.start()
            logger.info("Controller worker started")

    def apply_input(self, state: Dict[str, Any]) -> None:
        self.input_packets += 1
        self.last_input = state

        if self.is_test and isinstance(self.video_track, TestPatternVideoTrack):
            self.video_track.last_input = state
            return

        if not self.device or not getattr(self.device, "controller", None):
            return

        ctrl = self.device.controller
        try:
            lx = float(state.get("lx", 0.0))
            ly = float(state.get("ly", 0.0))
            rx = float(state.get("rx", 0.0))
            ry = float(state.get("ry", 0.0))

            ctrl.stick("left", point=(lx, ly))
            ctrl.stick("right", point=(rx, ry))

            buttons = state.get("buttons", {})
            for name, pressed in buttons.items():
                pressed_bool = bool(pressed)
                if self._prev_buttons.get(name, False) != pressed_bool:
                    ctrl.button(name, "press" if pressed_bool else "release")
                    self._prev_buttons[name] = pressed_bool

            if not getattr(ctrl, "running", False):
                ctrl.update_sticks()
        except Exception as exc:
            if self.input_packets % 60 == 1:
                logger.warning("Controller update error: %s", exc)

    async def stop(self) -> None:
        self._active = False
        if self.device:
            try:
                if getattr(self.device, "controller", None):
                    self.device.controller.stop()
                self.device.disconnect()
            except Exception:
                pass
            self.device = None
