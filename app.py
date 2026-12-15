import asyncio
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Dict, Set

from aiortc import RTCPeerConnection, RTCSessionDescription
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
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


class ConsoleIn(BaseModel):
    name: str
    ip: str
    console_type: str = "PS5"
    psn_user: str = ""
    resolution: str = "1080p"
    fps: int = 60


class PairIn(BaseModel):
    ip: str
    psn_id: str
    pin: str


class OfferIn(BaseModel):
    sdp: str
    type: str
    ip: str


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse(request=request, name="index.html")


@app.get("/api/consoles")
async def list_consoles():
    consoles = store.list_all()
    results = []
    for c in consoles:
        port = 9302 if c.get("console_type", "PS5") == "PS5" else 987
        status = await asyncio.to_thread(probe_udp_playstation, c["ip"], port, 0.5)
        results.append({**c, "status": status["state"]})
    # Built-in test target for WebRTC & gamepad diagnostics
    results.insert(
        0,
        {
            "name": "WebRTC Test Pattern",
            "ip": "test-pattern",
            "console_type": "DIAG",
            "psn_user": "local",
            "resolution": "720p",
            "fps": 60,
            "status": "awake",
        },
    )
    return results


@app.post("/api/consoles")
async def add_console(payload: ConsoleIn):
    return store.upsert(payload.model_dump())


@app.delete("/api/consoles/{ip}")
async def remove_console(ip: str):
    store.delete(ip)
    return {"ok": True}


@app.post("/api/wake/{ip}")
async def wake_console(ip: str):
    console = store.get(ip)
    if not console:
        raise HTTPException(status_code=404, detail="Console not found")
    if not HAS_PYREMOTEPLAY:
        raise HTTPException(
            status_code=500,
            detail=f"pyremoteplay import failed: {PYREMOTEPLAY_ERROR}",
        )
    dev = RPDevice(ip)
    dev.wakeup(console.get("psn_user", ""))
    return {"ok": True, "message": f"Wake packet sent to {ip}"}


@app.post("/api/pair")
async def pair_console(payload: PairIn):
    if not HAS_PYREMOTEPLAY:
        raise HTTPException(
            status_code=500,
            detail=f"pyremoteplay import failed: {PYREMOTEPLAY_ERROR}",
        )
    from pyremoteplay.profile import Profiles, UserProfile

    dev = RPDevice(payload.ip)
    try:
        if hasattr(dev, "async_get_status"):
            await dev.async_get_status()
        elif hasattr(dev, "get_status"):
            await asyncio.to_thread(dev.get_status)

        profiles = Profiles.load()
        user_name = payload.psn_id
        if user_name not in profiles:
            profiles.update_user(
                UserProfile(user_name, {"id": payload.psn_id, "hosts": {}})
            )
            profiles.save()

        res = await asyncio.to_thread(
            dev.register, user_name, payload.pin, 2.0, profiles, True
        )
        if not res:
            raise RuntimeError(
                "Registration rejected by PlayStation. Verify PIN and PSN ID."
            )
        store.upsert({"ip": payload.ip, "psn_user": user_name})
        return {"ok": True, "message": "Console paired successfully"}
    except Exception as exc:
        logger.exception("Pair failed for %s", payload.ip)
        raise HTTPException(
            status_code=400, detail=str(exc) or exc.__class__.__name__
        )


@app.post("/api/webrtc/offer")
async def webrtc_offer(offer: OfferIn):
    console = (
        {"name": "WebRTC Test Pattern", "ip": "test-pattern"}
        if offer.ip == "test-pattern"
        else store.get(offer.ip)
    )
    if not console:
        raise HTTPException(status_code=404, detail="Console not found")

    pc = RTCPeerConnection()
    pcs.add(pc)
    session = PlayStationSession(console)
    sessions[pc] = session

    try:
        await session.start()
    except Exception as exc:
        await pc.close()
        pcs.discard(pc)
        sessions.pop(pc, None)
        raise HTTPException(status_code=500, detail=str(exc))

    pc.addTrack(session.video_track)

    @pc.on("datachannel")
    def on_datachannel(channel):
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

    await pc.setRemoteDescription(
        RTCSessionDescription(sdp=offer.sdp, type=offer.type)
    )
    answer = await pc.createAnswer()
    await pc.setLocalDescription(answer)
    return {"sdp": pc.localDescription.sdp, "type": pc.localDescription.type}
