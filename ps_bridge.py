import asyncio
import fractions
import inspect
import json
import logging
import os
import socket
import sys
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import av
import numpy as np
import pyee
from aiortc import MediaStreamTrack
from aiortc.codecs import vpx

# Compatibility shim: pyremoteplay 0.7.6 expects ExecutorEventEmitter on top-level pyee,
# while newer pyee versions (pulled in by aiortc) moved it to pyee.executor.
if not hasattr(pyee, "ExecutorEventEmitter"):
    try:
        from pyee.executor import ExecutorEventEmitter
    except ImportError:
        from pyee.asyncio import AsyncIOEventEmitter as ExecutorEventEmitter
    pyee.ExecutorEventEmitter = ExecutorEventEmitter

# Compatibility mode re-encodes to VP8. aiortc's stock limit of 1.5 Mbps is far too low for games.
vpx.DEFAULT_BITRATE = 6_000_000
vpx.MAX_BITRATE = 8_000_000

# Hand frames from the receive thread to the event loop sooner (Python's default is 5 ms).
sys.setswitchinterval(0.0005)

PS5_CLIENT_VERSION = int(os.getenv("PS5_CLIENT_VERSION", "12"))

PYREMOTEPLAY_ERROR = ""
try:
    from pyremoteplay import RPDevice, protobuf as _rp_protobuf
    from pyremoteplay.protobuf import ProtoHandler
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
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(items, indent=2), encoding="utf-8")
        tmp.replace(self.path)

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


VIDEO_CLOCK = fractions.Fraction(1, 90000)
AUDIO_CLOCK = fractions.Fraction(1, 48000)
NAL_IDR, NAL_SPS, NAL_PPS, NAL_AUD, NAL_FILLER = 5, 7, 8, 9, 12


def split_nals(buf: bytes) -> List[bytes]:
    """Split an Annex B buffer into NAL units, without start codes or zero padding."""
    nals = []
    start = buf.find(b"\x00\x00\x01")
    while start != -1:
        start += 3
        end = buf.find(b"\x00\x00\x01", start)
        nal = (buf[start:] if end == -1 else buf[start:end]).rstrip(b"\x00")
        if nal:
            nals.append(nal)
        start = end
    return nals


def clean_access_unit(buf: bytes) -> tuple[bytes, bool]:
    """Return a frame ready for WebRTC, and whether it is a keyframe.

    The console library puts SPS/PPS before every frame. They are only useful before a
    keyframe, and would make browsers mistake ordinary frames for keyframes.
    """
    nals = split_nals(buf)
    key = any(n[0] & 0x1F == NAL_IDR for n in nals)
    out, seen = [], set()
    for nal in nals:
        kind = nal[0] & 0x1F
        if kind in (NAL_AUD, NAL_FILLER):
            continue
        if kind in (NAL_SPS, NAL_PPS):
            if not key or nal in seen:
                continue
            seen.add(nal)
        out.append(nal)
    return b"".join(b"\x00\x00\x00\x01" + n for n in out), key


class EncodedVideoTrack(MediaStreamTrack):
    """Forwards H.264 frames untouched. Nothing is decoded or re-encoded on the server."""
    kind = "video"
    MAX_QUEUED = 8

    def __init__(self, request_keyframe: Callable[[], None]):
        super().__init__()
        self._frames: deque = deque()
        self._ready = asyncio.Event()
        self._request_keyframe = request_keyframe
        self._need_key = True
        self._start: Optional[float] = None
        self._last_pts = -1
        self.frames_in = 0
        self.frames_dropped = 0

    def push(self, buf: bytes) -> None:
        self.frames_in += 1
        data, key = clean_access_unit(buf)
        if not data:
            return
        if key:
            self._need_key = False
            self._frames.clear()
        elif self._need_key:
            self.frames_dropped += 1
            if self.frames_in % 30 == 1:
                self._request_keyframe()
            return
        elif len(self._frames) >= self.MAX_QUEUED:
            # Fallen behind: a P-frame cannot be skipped on its own, so jump to a new keyframe.
            self.frames_dropped += len(self._frames) + 1
            self._frames.clear()
            self._need_key = True
            self._request_keyframe()
            return
        self._frames.append((time.monotonic(), data, key))
        self._ready.set()

    async def recv(self) -> av.Packet:
        while not self._frames:
            self._ready.clear()
            await self._ready.wait()
        at, data, key = self._frames.popleft()
        if self._start is None:
            self._start = at
        self._last_pts = max(self._last_pts + 1, int((at - self._start) * 90000))
        packet = av.Packet(data)
        packet.pts = packet.dts = self._last_pts
        packet.time_base = VIDEO_CLOCK
        packet.is_keyframe = key
        return packet


class EncodedAudioTrack(MediaStreamTrack):
    """Forwards the console's Opus packets untouched."""
    kind = "audio"

    def __init__(self, frame_size: int = 480):
        super().__init__()
        self.frame_size = frame_size
        self._queue: deque = deque(maxlen=8)
        self._ready = asyncio.Event()
        self._start: Optional[float] = None
        self._pts = 0

    def push(self, buf: bytes) -> None:
        self._queue.append((time.monotonic(), buf))
        self._ready.set()

    async def recv(self) -> av.Packet:
        while not self._queue:
            self._ready.clear()
            await self._ready.wait()
        at, data = self._queue.popleft()
        if self._start is None:
            self._start = at
        wall = int((at - self._start) * 48000)
        if abs(wall - self._pts) > 4800:
            self._pts = max(self._pts, wall)
        packet = av.Packet(data)
        packet.pts = packet.dts = self._pts
        packet.time_base = AUDIO_CLOCK
        self._pts += self.frame_size
        return packet


class TestPattern:
    """Synthetic H.264 source that uses the same path as a console, for measuring latency without one."""

    def __init__(self, sink: Callable[[bytes], None], fps: int = 60, width: int = 1280, height: int = 720):
        self.sink, self.fps, self.width, self.height = sink, fps, width, height
        self.last_input: Dict[str, Any] = {}
        self.force_key = True
        self._task: Optional[asyncio.Task] = None
        codec = av.CodecContext.create("libx264", "w")
        codec.width, codec.height, codec.pix_fmt = width, height, "yuv420p"
        codec.bit_rate = 6_000_000
        codec.framerate = fractions.Fraction(fps, 1)
        codec.time_base = fractions.Fraction(1, fps)
        codec.options = {"preset": "ultrafast", "tune": "zerolatency", "g": "100000"}
        self._codec = codec

    def _render(self, n: int) -> bytes:
        w, h = self.width, self.height
        img = np.full((h * 3 // 2, w), 128, dtype=np.uint8)
        img[:h] = 28
        x = (n * 14) % w
        img[:h, max(0, x - 6):x + 6] = 170
        cx = int(w / 2 + float(self.last_input.get("lx", 0.0)) * 260)
        cy = int(h / 2 + float(self.last_input.get("ly", 0.0)) * 180)
        img[max(0, cy - 18):cy + 18, max(0, cx - 18):cx + 18] = 150
        if self.last_input.get("buttons"):
            img[40:160, 40:160] = 235
        frame = av.VideoFrame.from_ndarray(img, format="yuv420p")
        frame.pts = n
        if self.force_key:
            self.force_key = False
            frame.pict_type = av.video.frame.PictureType.I
        return b"".join(bytes(p) for p in self._codec.encode(frame))

    async def _run(self) -> None:
        start, n = time.monotonic(), 0
        while True:
            n += 1
            wait = start + n / self.fps - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            elif wait < -0.5:
                start = time.monotonic() - n / self.fps
            self.sink(await asyncio.to_thread(self._render, n))

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    def request_keyframe(self) -> None:
        self.force_key = True

    def stop(self) -> None:
        if self._task:
            self._task.cancel()


class SilenceAudioTrack(MediaStreamTrack):
    """Silent 48kHz stereo track used for Test Pattern mode."""
    kind = "audio"

    def __init__(self):
        super().__init__()
        self._pts = 0
        self._start = time.monotonic()

    async def recv(self) -> av.AudioFrame:
        self._pts += 960
        wait = (self._start + self._pts / 48000.0) - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        samples = np.zeros((1, 960 * 2), dtype=np.int16)
        frame = av.AudioFrame.from_ndarray(samples, format="s16", layout="stereo")
        frame.sample_rate = 48000
        frame.pts = self._pts
        frame.time_base = fractions.Fraction(1, 48000)
        return frame


class RemotePlayVideoTrack(MediaStreamTrack):
    """Low-latency WebRTC video track using a real-time 90kHz clock."""
    kind = "video"

    def __init__(self, frame_queue: asyncio.Queue):
        super().__init__()
        self.frame_queue = frame_queue
        self._start: Optional[float] = None

    async def recv(self) -> av.VideoFrame:
        frame = await self.frame_queue.get()
        if frame.format.name != "yuv420p":
            frame = frame.reformat(format="yuv420p")
        now = time.monotonic()
        if self._start is None:
            self._start = now
        frame.pts = int((now - self._start) * 90000)
        frame.time_base = fractions.Fraction(1, 90000)
        return frame


class RemotePlayAudioTrack(MediaStreamTrack):
    """Bridges resampled 48kHz stereo 20ms audio chunks into WebRTC Opus."""
    kind = "audio"

    def __init__(self, audio_queue: asyncio.Queue):
        super().__init__()
        self.audio_queue = audio_queue
        self._pts = 0

    async def recv(self) -> av.AudioFrame:
        try:
            frame = await asyncio.wait_for(self.audio_queue.get(), timeout=0.05)
        except asyncio.TimeoutError:
            samples = np.zeros((1, 960 * 2), dtype=np.int16)
            frame = av.AudioFrame.from_ndarray(samples, format="s16", layout="stereo")
            frame.sample_rate = 48000

        frame.pts = self._pts
        frame.time_base = fractions.Fraction(1, 48000)
        self._pts += frame.samples
        return frame


if HAS_PYREMOTEPLAY:
    class PassthroughReceiver(AVReceiver):
        """Passes the console's H.264 and Opus data on without decoding it."""

        def __init__(self, loop: asyncio.AbstractEventLoop, video: EncodedVideoTrack, audio: EncodedAudioTrack):
            super().__init__()
            self._loop = loop
            self._video = video
            self._audio = audio

        def _get_video_codec(self) -> None:
            pass

        def _get_audio_codec(self, header: bytes) -> None:
            frame_size = int.from_bytes(header[6:10], "big")
            self._audio_config = {
                "channels": header[0],
                "bits": header[1],
                "rate": int.from_bytes(header[2:6], "big"),
                "frame_size": frame_size,
            }
            self._audio.frame_size = frame_size or 480
            logger.info("Console audio: %s", self._audio_config)
            self._session.events.emit("audio_config")

        def handle_video_data(self, buf: bytes) -> None:
            self._call(self._video.push, buf)

        def handle_audio_data(self, buf: bytes) -> None:
            self._call(self._audio.push, buf)

        def _call(self, fn: Callable[[bytes], None], buf: bytes) -> None:
            try:
                self._loop.call_soon_threadsafe(fn, buf)
            except RuntimeError:
                pass

        def handle_video(self, frame: av.VideoFrame) -> None:
            pass

        def handle_audio(self, frame: av.AudioFrame) -> None:
            pass

    class WebRTCReceiver(QueueReceiver):
        """Event-driven A/V receiver pushing low-latency frames straight into asyncio queues."""

        def __init__(
            self,
            loop: asyncio.AbstractEventLoop,
            video_queue: asyncio.Queue,
            audio_queue: asyncio.Queue,
            max_frames: int = 2,
        ):
            super().__init__(max_frames=max(1, max_frames))
            self._loop = loop
            self._video_queue = video_queue
            self._audio_queue = audio_queue
            self._video_frames = 0
            self._audio_frames = 0
            self._resampler = av.AudioResampler(
                format="s16", layout="stereo", rate=48000
            )
            self._fifo = av.AudioFifo()

        def handle_video(self, frame: av.VideoFrame) -> None:
            self._video_frames += 1
            if self._video_frames == 1:
                logger.info(
                    "First PS5 video frame received: %sx%s (%s)",
                    frame.width,
                    frame.height,
                    frame.format.name,
                )
            self._loop.call_soon_threadsafe(self._enqueue_drop_oldest, self._video_queue, frame)

        def handle_audio(self, frame: av.AudioFrame) -> None:
            try:
                self._audio_frames += 1
                if self._audio_frames == 1:
                    logger.info(
                        "First PS5 audio frame received: %sHz %s (%s)",
                        frame.sample_rate,
                        frame.layout.name,
                        frame.format.name,
                    )
                for resampled in self._resampler.resample(frame):
                    resampled.pts = None
                    self._fifo.write(resampled)
                while self._fifo.samples >= 960:
                    chunk = self._fifo.read(960)
                    if chunk is not None:
                        self._loop.call_soon_threadsafe(
                            self._enqueue_drop_oldest, self._audio_queue, chunk
                        )
            except Exception as exc:
                if self._audio_frames % 200 == 1:
                    logger.warning("Audio resample error: %s", exc)

        @staticmethod
        def _enqueue_drop_oldest(queue: asyncio.Queue, item: Any) -> None:
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(item)
            except asyncio.QueueFull:
                pass


class PlayStationSession:
    """Manages one active browser-to-PlayStation (or test) streaming session."""

    def __init__(self, console: Dict[str, Any], stream_config: Optional[Dict[str, Any]] = None):
        self.console = console
        self.stream_config = stream_config or {}
        self.device: Any = None
        v_buf = max(1, min(4, int(self.stream_config.get("video_buffer", 2))))
        a_buf = max(2, min(16, int(self.stream_config.get("audio_buffer", 6))))
        self.video_queue: asyncio.Queue = asyncio.Queue(maxsize=v_buf)
        self.audio_queue: asyncio.Queue = asyncio.Queue(maxsize=a_buf)
        self.is_test = console.get("ip") == "test-pattern"
        self.direct = self.is_test or self.stream_config.get("mode") != "compat"
        self.pattern: Optional[TestPattern] = None
        if self.direct:
            self.video_track: MediaStreamTrack = EncodedVideoTrack(self.request_keyframe)
            self.audio_track: MediaStreamTrack = SilenceAudioTrack() if self.is_test else EncodedAudioTrack()
        else:
            self.video_track = RemotePlayVideoTrack(self.video_queue)
            self.audio_track = RemotePlayAudioTrack(self.audio_queue)
        self._last_seq = -1
        self._last_key_request = 0.0
        self.input_packets = 0
        self._pressed: set = set()
        self._sticks: tuple = (0.0, 0.0, 0.0, 0.0)
        self._rumble_callback: Optional[Callable[[float, float, int], None]] = None
        self._active = False

    def set_rumble_callback(self, cb: Callable[[float, float, int], None]) -> None:
        self._rumble_callback = cb

    def _emit_rumble(self, strong: float, weak: float, duration: int = 250) -> None:
        if self._rumble_callback:
            try:
                self._rumble_callback(
                    max(0.0, min(1.0, float(strong))),
                    max(0.0, min(1.0, float(weak))),
                    int(duration),
                )
            except Exception:
                pass

    def _hook_rumble(self, loop: asyncio.AbstractEventLoop) -> None:
        """Attach listeners to both session events and Takion protobuf handler if present."""
        session = getattr(self.device, "session", None)
        if not session:
            return

        def _dispatch(strong, weak, duration=250):
            s = float(strong) / 255.0 if float(strong) > 1.0 else float(strong)
            w = float(weak) / 255.0 if float(weak) > 1.0 else float(weak)
            loop.call_soon_threadsafe(self._emit_rumble, s, w, duration)

        events = getattr(session, "events", None)
        if events and hasattr(events, "on"):
            def _on_ev(*args, **kwargs):
                strong = kwargs.get("big", kwargs.get("strong", args[0] if len(args) > 0 else 0))
                weak = kwargs.get("small", kwargs.get("weak", args[1] if len(args) > 1 else 0))
                _dispatch(strong, weak)

            for ev_name in ("rumble", "feedback", "haptics"):
                events.on(ev_name, _on_ev)

        # Hook low-level Takion ProtoHandler.handle if exposed on the stream
        stream = getattr(session, "_stream", None) or getattr(session, "stream", None)
        handler = getattr(stream, "_proto_handler", None) or getattr(stream, "proto_handler", None)
        if handler and hasattr(handler, "handle"):
            orig_handle = handler.handle

            def _wrapped_handle(data, *args, **kwargs):
                res = orig_handle(data, *args, **kwargs)
                try:
                    # Inspect decoded protobuf message if returned or stored
                    msg = res
                    if msg and hasattr(msg, "HasField"):
                        if msg.HasField("rumble_payload"):
                            rp = msg.rumble_payload
                            _dispatch(getattr(rp, "big", 0), getattr(rp, "small", 0))
                except Exception:
                    pass
                return res

            handler.handle = _wrapped_handle

    async def start(self) -> None:
        self._active = True
        if self.is_test:
            self.pattern = TestPattern(self.video_track.push, fps=int(self.stream_config.get("fps", 60)))
            self.pattern.start()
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
            deadline = time.monotonic() + 45
            while not self.device.is_on:
                if time.monotonic() > deadline:
                    raise RuntimeError("The console did not wake up. Check that rest mode allows Remote Play and network wake.")
                await asyncio.sleep(0.5)
                await self.device.async_get_status()
            await asyncio.sleep(1.5)

        loop = asyncio.get_running_loop()
        v_buf = max(1, min(4, int(self.stream_config.get("video_buffer", 2))))
        if self.direct:
            receiver = PassthroughReceiver(loop, self.video_track, self.audio_track)
        else:
            receiver = WebRTCReceiver(loop, self.video_queue, self.audio_queue, max_frames=v_buf)

        resolution = self.stream_config.get("resolution") or self.console.get("resolution", "1080p")
        fps = int(self.stream_config.get("fps") or self.console.get("fps", 60))
        quality = self.stream_config.get("quality") or self.console.get("quality", "default")

        # Only pass kwargs supported by this pyremoteplay version's create_session()
        sig = inspect.signature(self.device.create_session)
        kwargs: Dict[str, Any] = {
            "receiver": receiver,
            "resolution": resolution,
            "fps": fps,
        }
        if "quality" in sig.parameters:
            kwargs["quality"] = quality

        logger.info("Creating PS session: %s @ %sfps (quality=%s, %s)", resolution, fps, quality, "direct" if self.direct else "compat")
        session = self.device.create_session(psn_user, **kwargs)
        if not session:
            raise RuntimeError("This console is not paired with that PSN account. Pair it again with a new PIN.")
        self._hook_rumble(loop)
        if not await self.device.connect():
            raise RuntimeError(session.error or "The console refused the connection. Is another Remote Play session open?")

        if getattr(self.device, "controller", None):
            self.device.controller.start()
            logger.info("Controller worker started")

    def request_keyframe(self) -> None:
        """Ask the source for a fresh keyframe, at most every 300 ms."""
        now = time.monotonic()
        if now - self._last_key_request < 0.3:
            return
        self._last_key_request = now
        if self.pattern:
            self.pattern.request_keyframe()
            return
        session = getattr(self.device, "session", None)
        stream = getattr(session, "stream", None) or getattr(session, "_stream", None)
        if not stream or session.is_stopped:
            return
        try:
            message = ProtoHandler.message()
            message.type = message.PayloadType.IDRREQUEST
            stream.send_data(message.SerializeToString(), 1, 2, True)
            video = getattr(getattr(stream, "_av_handler", None), "_v_stream", None)
            if video is not None and video.frame > 0:
                stream.send_corrupt(max(0, video.frame - 1), video.frame)
        except Exception as exc:
            logger.warning("Keyframe request failed: %s", exc)

    def apply_input(self, state: Dict[str, Any]) -> None:
        # The channel is unordered so a late packet never holds up a newer one. Skip stale ones.
        seq = int(state.get("s", self._last_seq + 1))
        if seq <= self._last_seq:
            return
        self._last_seq = seq
        self.input_packets += 1
        pressed = set(state.get("b", ()))

        if self.pattern:
            self.pattern.last_input = {"lx": state.get("lx", 0.0), "ly": state.get("ly", 0.0), "buttons": pressed}
            return

        ctrl = getattr(self.device, "controller", None)
        if not ctrl:
            return
        try:
            for name in pressed ^ self._pressed:
                ctrl.button(name, "press" if name in pressed else "release")
            self._pressed = pressed
            sticks = tuple(max(-1.0, min(1.0, float(state.get(k, 0.0)))) for k in ("lx", "ly", "rx", "ry"))
            if sticks != self._sticks:
                self._sticks = sticks
                ctrl.stick("left", point=sticks[:2])
                ctrl.stick("right", point=sticks[2:])
                if not getattr(ctrl, "running", False):
                    ctrl.update_sticks()
        except Exception as exc:
            if self.input_packets % 60 == 1:
                logger.warning("Controller update error: %s", exc)

    def release_all(self) -> None:
        self.apply_input({"s": self._last_seq + 1})

    async def stop(self) -> None:
        self._active = False
        if self.pattern:
            self.pattern.stop()
            self.pattern = None
        if self.device:
            self.release_all()
            try:
                if getattr(self.device, "controller", None):
                    self.device.controller.stop()
                self.device.disconnect()
            except Exception:
                pass
            self.device = None
