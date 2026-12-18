"""Optional Apple VoIP delivery. The existing web alert remains the fallback."""
import asyncio
import json
import re
import time
from functools import lru_cache
from pathlib import Path

import httpx
import jwt
from fastapi import HTTPException

from backend.database import _get_firestore_client

CONFIG = Path("/etc/secrets/apple-voip.json")
HOSTS = {"development":"https://api.sandbox.push.apple.com",
         "production":"https://api.push.apple.com"}


def config():
    try:
        v = json.loads(CONFIG.read_text(encoding="utf-8"))
        if (v["environment"] in HOSTS and v["private_key"].startswith("-----BEGIN PRIVATE KEY-----")
                and all(re.fullmatch("[A-Z0-9]{10}",v[k]) for k in ("team_id","key_id"))
                and re.fullmatch(r"[a-zA-Z0-9.-]{3,200}",v["bundle_id"])):
            return v
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass
    return None


def device():
    db = _get_firestore_client()
    if db is None:
        raise HTTPException(503,"Device storage unavailable")
    return db.collection("runtime_config").document("apple_voip_device")


def register(data):
    cfg = config()
    if not cfg:
        raise HTTPException(503,"Apple push credentials have not been configured.")
    if any(cfg[k] != data.get(k) for k in ("environment","bundle_id")):
        raise HTTPException(409,"Apple signing environment or bundle ID mismatch.")
    token = data.get("token")
    if not isinstance(token,str) or not re.fullmatch("[0-9a-f]{32,512}", token):
        raise HTTPException(400,"Invalid device registration")
    device().set({k:data[k] for k in ("token","bundle_id","environment")})
    return {"ok": True}


def unregister(data):
    doc = device()
    if data.get("token") and (doc.get(timeout=5).to_dict() or {}).get("token") == data["token"]:
        doc.delete()
    return {"ok":True}


@lru_cache(maxsize=1)
def provider_token(half_hour):
    cfg = config()
    return jwt.encode({"iss":cfg["team_id"],"iat":int(time.time())},cfg["private_key"],
                      algorithm="ES256",headers={"kid":cfg["key_id"]})


def deliver(call_id):
    cfg = config()
    if not cfg:
        return False
    doc = device()
    sub = doc.get(timeout=4).to_dict() or {}
    if any(sub.get(k) != cfg[k] for k in ("environment","bundle_id")):
        return False
    token = sub["token"]
    if not re.fullmatch("[0-9a-f]{32,512}", token):
        return False
    headers = {"authorization":"bearer "+provider_token(int(time.time()//1800)),
               "apns-push-type":"voip","apns-topic":cfg["bundle_id"]+".voip",
               "apns-expiration":"0","apns-priority":"10"}
    with httpx.Client(http2=True, timeout=5) as client:
        response = client.post(HOSTS[cfg["environment"]]+"/3/device/"+token,
            headers=headers,json={"aps":{},"call_id":call_id})
    if response.status_code == 410 and doc.get(timeout=4).to_dict() == sub:
        doc.delete()
    return response.status_code == 200


async def notify(call_id):
    try:
        return await asyncio.wait_for(asyncio.to_thread(deliver,call_id),timeout=10)
    except Exception:
        return False
