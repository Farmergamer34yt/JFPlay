import asyncio
import json
import logging
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, Optional, Set

from aiortc import RTCPeerConnection, RTCRtpSender, RTCSessionDescription
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from ps_bridge import (
    ConsoleStore,
    HAS_PYREMOTEPLAY,
    PYREMOTEPLAY_ERROR,
    PlayStationSession,
    probe_udp_playstation,
)

if HAS_PYREMOTEPLAY:
    from pyremoteplay import RPDevice
    from pyremoteplay.oauth import get_login_url, get_user_account
    from pyremoteplay.profile import Profiles, UserProfile

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("jfplay")

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
store = ConsoleStore()
pcs: Set[RTCPeerConnection] = set()
sessions: Dict[RTCPeerConnection, PlayStationSession] = {}


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    for pc, sess in list(sessions.items()):
        await sess.stop()
        await pc.close()
    pcs.clear()
    sessions.clear()


app = FastAPI(title="JFPlay", lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=1000)
app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")


class ConsoleIn(BaseModel):
    name: str
    ip: str
    console_type: str = "PS5"
    psn_user: str = ""
    resolution: str = "1080p"
    fps: int = 60
    quality: str = "default"


class PsnLoginIn(BaseModel):
    redirect_url: str


class PairIn(BaseModel):
    ip: str
    pin: str
    psn_user: Optional[str] = None


class OfferIn(BaseModel):
    sdp: str
    type: str
    ip: str
    stream_config: Optional[Dict[str, Any]] = None


def _require_pyremoteplay():
    if not HAS_PYREMOTEPLAY:
        raise HTTPException(
            status_code=500,
            detail=f"pyremoteplay import failed: {PYREMOTEPLAY_ERROR}",
        )


@app.get("/api/health")
async def health():
    return {"status": "ok", "console_support": HAS_PYREMOTEPLAY}


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse(request=request, name="index.html")


@app.get("/api/psn/login-url")
async def psn_login_url():
    _require_pyremoteplay()
    return {"url": get_login_url()}


@app.get("/api/psn/profiles")
async def psn_profiles():
    if not HAS_PYREMOTEPLAY:
        return {"profiles": []}
    profiles = Profiles.load()
    return {"profiles": list(profiles.usernames)}


@app.post("/api/psn/login")
async def psn_login(payload: PsnLoginIn):
    _require_pyremoteplay()
    url = payload.redirect_url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="Paste the full redirect URL.")
    try:
        account = await asyncio.to_thread(get_user_account, url)
        if not account:
            raise RuntimeError("Sony rejected the redirect URL (it may have expired—try signing in again).")

        user_name = (
            account.get("online_id")
            or account.get("name")
            or account.get("user_name")
            or "PSN_User"
        )
        psn_id = account.get("id") or account.get("user_rpid") or account.get("account_id")
        if not psn_id:
            raise RuntimeError(f"Unexpected PSN account payload: {list(account.keys())}")

        profiles = Profiles.load()
        profiles.update_user(UserProfile(user_name, {"id": psn_id, "hosts": {}}))
        profiles.save()
        return {"ok": True, "username": user_name, "message": f"Signed in as {user_name}"}
    except Exception as exc:
        logger.exception("PSN OAuth login failed")
        raise HTTPException(status_code=400, detail=str(exc) or exc.__class__.__name__)


@app.get("/api/consoles")
async def list_consoles():
    consoles = store.list_all()
    results = []

    async def with_status(c):
        port = 9302 if c.get("console_type", "PS5") == "PS5" else 987
        status = await asyncio.to_thread(probe_udp_playstation, c["ip"], port, 0.5)
        return {**c, "status": status["state"]}

    results.extend(await asyncio.gather(*(with_status(c) for c in consoles)))
    results.insert(
        0,
        {
            "name": "WebRTC Test Pattern",
            "ip": "test-pattern",
            "console_type": "DIAG",
            "psn_user": "local",
            "resolution": "720p",
            "fps": 60,
            "quality": "default",
            "status": "awake",
        },
    )
    return results


@app.post("/api/consoles")
async def add_console(payload: ConsoleIn):
    if not re.fullmatch(r"[A-Za-z0-9.:-]{1,253}", payload.ip):
        raise HTTPException(status_code=400, detail="Enter the console's IP address, for example 192.168.1.40.")
    known = store.get(payload.ip)
    data = payload.model_dump()
    if known and not data["psn_user"]:
        data.pop("psn_user")
    return store.upsert(data)


@app.delete("/api/consoles/{ip}")
async def remove_console(ip: str):
    store.delete(ip)
    return {"ok": True}


@app.post("/api/wake/{ip}")
async def wake_console(ip: str):
    console = store.get(ip)
    if not console:
        raise HTTPException(status_code=404, detail="Console not found")
    _require_pyremoteplay()
    dev = RPDevice(ip)
    dev.wakeup(console.get("psn_user", ""))
    return {"ok": True, "message": f"Wake packet sent to {ip}"}


@app.post("/api/pair")
async def pair_console(payload: PairIn):
    _require_pyremoteplay()
    profiles = Profiles.load()
    usernames = list(profiles.usernames)
    user_name = payload.psn_user or (usernames[0] if usernames else None)

    if not user_name or user_name not in profiles:
        raise HTTPException(
            status_code=400,
            detail="No PSN account signed in. Click 'Sign in to PSN' in the sidebar first.",
        )

    dev = RPDevice(payload.ip)
    try:
        if hasattr(dev, "async_get_status"):
            await dev.async_get_status()
        elif hasattr(dev, "get_status"):
            await asyncio.to_thread(dev.get_status)

        res = await asyncio.to_thread(
            dev.register, user_name, payload.pin.strip(), 2.0, profiles, True
        )
        if not res:
            raise RuntimeError(
                "Registration rejected by PlayStation. Make sure the 8-digit PIN screen is still open on your PS5."
            )
        store.upsert({"ip": payload.ip, "psn_user": user_name})
        return {"ok": True, "message": f"Paired with {user_name}!"}
    except Exception as exc:
        logger.exception("Pair failed for %s", payload.ip)
        raise HTTPException(status_code=400, detail=str(exc) or exc.__class__.__name__)


@app.post("/api/disconnect/{ip}")
async def disconnect_console(ip: str):
    for pc, sess in list(sessions.items()):
        if sess.console.get("ip") == ip:
            await sess.stop()
            await pc.close()
            pcs.discard(pc)
            sessions.pop(pc, None)
    return {"ok": True}


@app.post("/api/webrtc/offer")
async def webrtc_offer(offer: OfferIn):
    console = (
        {"name": "WebRTC Test Pattern", "ip": "test-pattern"}
        if offer.ip == "test-pattern"
        else store.get(offer.ip)
    )
    if not console:
        raise HTTPException(status_code=404, detail="Console not found")

    # Cleanly close any existing session for this console before reconnecting
    for existing_pc, existing_sess in list(sessions.items()):
        if existing_sess.console.get("ip") == offer.ip:
            await existing_sess.stop()
            await existing_pc.close()
            pcs.discard(existing_pc)
            sessions.pop(existing_pc, None)
            if offer.ip != "test-pattern":
                await asyncio.sleep(1.0)

    config = dict(offer.stream_config or {})
    if "H264/90000" not in offer.sdp:
        if offer.ip == "test-pattern":
            raise HTTPException(status_code=400, detail="This browser has no H.264 support. Try Chrome, Edge or Safari.")
        config["mode"] = "compat"
    session = PlayStationSession(console, stream_config=config)
    pc = RTCPeerConnection()
    pcs.add(pc)
    sessions[pc] = session

    try:
        await session.start()
    except Exception as exc:
        await pc.close()
        pcs.discard(pc)
        sessions.pop(pc, None)
        raise HTTPException(status_code=500, detail=str(exc))

    sender = pc.addTrack(session.video_track)
    pc.addTrack(session.audio_track)
    if session.direct:
        # The browser asks for a keyframe when it joins or loses data. Pass that on to the console.
        sender._send_keyframe = session.request_keyframe

    @pc.on("datachannel")
    def on_datachannel(channel):
        def send_rumble(strong: float, weak: float, duration: int):
            if channel.readyState == "open":
                channel.send(
                    json.dumps(
                        {
                            "type": "rumble",
                            "strong": strong,
                            "weak": weak,
                            "duration": duration,
                        }
                    )
                )

        session.set_rumble_callback(send_rumble)

        channel.on("close", session.release_all)

        @channel.on("message")
        def on_message(message):
            try:
                data = json.loads(message)
                session.apply_input(data)
            except Exception:
                pass

    @pc.on("connectionstatechange")
    async def on_state_change():
        if pc.connectionState in ("failed", "closed", "disconnected"):
            await session.stop()
            await pc.close()
            pcs.discard(pc)
            sessions.pop(pc, None)

    want = "video/H264" if session.direct else "video/VP8"
    codecs = [c for c in RTCRtpSender.getCapabilities("video").codecs if c.mimeType in (want, "video/rtx")]
    for transceiver in pc.getTransceivers():
        if transceiver.kind == "video":
            transceiver.setCodecPreferences(codecs)

    await pc.setRemoteDescription(
        RTCSessionDescription(sdp=offer.sdp, type=offer.type)
    )
    answer = await pc.createAnswer()
    await pc.setLocalDescription(answer)
    return {
        "sdp": pc.localDescription.sdp,
        "type": pc.localDescription.type,
        "mode": "direct" if session.direct else "compat",
    }
