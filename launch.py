"""Interactive macOS launcher. Provider credentials are stored in the login Keychain."""
import getpass
import json
import os
from pathlib import Path
import secrets
import socket
import sys
import threading
import time
import webbrowser
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.exceptions import InvalidTag

ROOT = Path(__file__).resolve().parent
HOME = Path.home()/"Library"/"Application Support"/"CRUCI"
URL = "http://localhost:8765"


def unlock(path, password):
    data = path.read_bytes()
    key = Scrypt(salt=data[:16],length=32,n=32768,r=8,p=1).derive(password.encode())
    return json.loads(AESGCM(key).decrypt(data[16:28],data[28:],b"CRUCI-v1"))


def providers():
    for path in (ROOT/"CRUCI.keys", ROOT.parent/"CRUCI.keys"):
        if path.is_file():
            while True:
                password = getpass.getpass("Unlock CRUCI.keys or press Return for your own keys > ").strip()
                if not password:
                    break
                try:
                    return unlock(path,password)
                except (InvalidTag,ValueError):
                    print("Incorrect password or damaged file.")
            break
    gem = getpass.getpass("Gemini API key for voice and chat > ").strip()
    nv = getpass.getpass("NVIDIA API key for backup chat > ").strip()
    if not gem and not nv:
        raise SystemExit("At least one provider is required.")
    return gem,nv


def credentials(vault):
    old = vault.get_password("CRUCI","local-assistant")
    cfg = json.loads(old) if old else {}
    if not cfg or "--keys" in sys.argv:
        gem,nv = providers()
        cfg.update(GEMINI_API_KEY=gem,NVIDIA_API_KEY=nv)
    if not old:
        while True:
            pin = getpass.getpass("Create your private 6–12 digit login PIN > ").strip()
            if pin.isascii() and pin.isdigit() and 6<=len(pin)<=12 and pin==getpass.getpass("Repeat PIN > "):
                break
            print("Enter the same 6–12 digits twice.")
        cfg.update(CRUCI_ACCESS_PIN=pin,CRUCI_SESSION_SECRET=secrets.token_hex(32))
    if not old or "--keys" in sys.argv:
        vault.set_password("CRUCI","local-assistant",json.dumps(cfg))
    return cfg


def browse():
    for _ in range(90):
        time.sleep(.5)
        try:
            with socket.create_connection(("127.0.0.1",8765),timeout=.5):
                webbrowser.open(URL)
                return
        except OSError:
            pass


def main():
    if sys.platform!="darwin":
        raise SystemExit("This launcher requires macOS.")
    os.umask(0o077)
    HOME.mkdir(parents=True,exist_ok=True)
    from keyring.backends.macOS import Keyring
    import uvicorn
    with socket.socket() as probe:
        try:
            probe.bind(("127.0.0.1",8765))
        except OSError:
            raise SystemExit("Port 8765 is busy. Close any previous instance first.")
    cfg = credentials(Keyring())
    print("Desktop mode allows screen capture, clipboard, app, keyboard and mouse control.")
    print("Requested screen content may go to the configured AI providers.")
    consent = input("Enable desktop mode for this session? [y/N] ").strip().lower()
    os.environ.update(cfg,CRUCI_LOCAL_ONLY="1",CRUCI_DATA_DIR=str(HOME/"data"),COLLEGE_WORKSPACE=str(HOME/"Workspace"),
                      CRUCI_DESKTOP="1" if consent in ("y","yes") else "0",
                      FIREBASE_PROJECT_ID="",CRUCI_CLOUD_URL="",PUBLIC_BASE_URL=URL)
    print("Open",URL,"and log in. Press Control-C here to stop CRUCI.")
    threading.Thread(target=browse,daemon=True).start()
    uvicorn.run("backend.main:app",host="127.0.0.1",port=8765,access_log=False)


if __name__=="__main__":
    main()
