"""Opt-in private web push for CRUCI internet calls. One destination per owner."""
import base64
import hmac
import json
import re
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import HTTPException
from py_vapid import Vapid
from pywebpush import webpush, WebPushException
from backend.config import load_env_settings
from backend.database import _get_firestore_client

import os
PORTAL = os.getenv("PUBLIC_BASE_URL","http://localhost:8765").rstrip("/")


def signing_key():
    secret = load_env_settings().cruci_session_secret
    if len(secret) < 32:
        raise HTTPException(503, "Call alerts require cloud setup.")
    material = hmac.digest(secret.encode(), b"cruci/webpush/v1", "sha256")
    return Vapid(private_key=ec.derive_private_key(int.from_bytes(material, "big"), ec.SECP256R1()))


def public_key():
    key = signing_key().public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    return base64.urlsafe_b64encode(key).rstrip(b"=").decode()


def destination():
    db = _get_firestore_client()
    if db is None:
        raise HTTPException(503, "Cloud storage unavailable")
    return db.collection("runtime_config").document("iphone_call_alerts")


def subscribe(payload):
    endpoint = str(payload.get("endpoint", ""))
    keys = payload.get("keys")
    if not re.fullmatch(r"https://(?:web[.]push[.]apple[.]com|fcm[.]googleapis[.]com)/[a-zA-Z0-9_/:=.~-]{8,2000}", endpoint):
        raise HTTPException(400, "Use your iPhone Home Screen app or Chrome.")
    if not isinstance(keys,dict) or not all(re.fullmatch(r"[A-Za-z0-9_-]{16,120}={0,2}", str(keys.get(k, ""))) for k in ("auth","p256dh")):
        raise HTTPException(400, "Invalid push subscription")
    sub = {"endpoint":endpoint, "keys":{k:keys[k] for k in ("auth","p256dh")}}
    destination().set(sub)
    return {"ok":True}


def notify(call_id):
    if not PORTAL.startswith("https://"):
        return False
    try:
        doc = destination()
        sub = doc.get(timeout=4).to_dict()
        if not sub:
            return False
        response = webpush(subscription_info=sub, data=json.dumps({"call_id":call_id}),
            vapid_private_key=signing_key(), vapid_claims={"sub":PORTAL},
            headers={"Urgency":"high"}, ttl=110, timeout=5)
        return 200 <= response.status_code < 300
    except WebPushException as exc:
        if getattr(exc.response, "status_code", None) in (404,410):
            try:
                if doc.get(timeout=3).to_dict() == sub:
                    doc.delete()
            except Exception:
                pass
    except Exception:
        pass
    return False
