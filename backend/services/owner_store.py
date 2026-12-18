"""Private single-owner records. Cloud writes use Firestore transactions, local development uses SQLite."""
import base64, hashlib, hmac, json, os, sqlite3, time, uuid
from datetime import datetime, timezone, timedelta
from pathlib import Path
from functools import lru_cache
from cryptography.fernet import Fernet
from jsonschema import Draft202012Validator, FormatChecker
from backend import config, database


class Problem(Exception):
    """A short message safe to display to the owner."""


def utc(offset=0):
    return (datetime.now(timezone.utc)+timedelta(seconds=offset)).isoformat()


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',',':')).encode()).hexdigest()


@lru_cache
def schema():
    return Draft202012Validator(json.loads((config.BASE_DIR/'backend/memory.schema.json').read_text()),format_checker=FormatChecker())


def record(kind, key, data, ttl=None, device=None, source='owner', revision=1):
    row = dict(schema_version=1,id=key,revision=revision,kind=kind,
               scope={'owner_id':'owner',**({'device_id':device} if device else {})},
               created_at=utc(),updated_at=utc(),source_ref=source,
               expires_at=utc(ttl) if ttl else None,
               visibility='runtime_only' if kind in ('grant','receipt') else 'owner',data=data)
    if not schema().is_valid(row):
        raise Problem('Invalid memory fields. Shorten the value or check its format.')
    return row


def fresh(row):
    return not row.get('expires_at') or datetime.fromisoformat(row['expires_at'])>datetime.now(timezone.utc)


def vault(name, change=None):
    secret=config.load_env_settings().cruci_session_secret.strip()
    cloud=os.environ.get('CRUCI_FORCE_CLOUD_ONLY')=='1' or bool(os.getenv('RENDER'))
    if not secret and not cloud:
        from backend.main import _get_signing_secret
        secret=_get_signing_secret()
    if len(secret)<32:
        raise Problem('CRUCI needs a stable server secret.')
    cipher=Fernet(base64.urlsafe_b64encode(hmac.digest(secret.encode(),('owner-v1/'+name).encode(),'sha256')))
    def apply(raw,save):
        data=json.loads(cipher.decrypt(raw)) if raw else {}
        if change is None:
            return data
        result=change(data)
        blob=cipher.encrypt(json.dumps(data,separators=(',',':')).encode())
        if len(blob)>850000:
            raise Problem('Storage limit reached. Clear old entries first.')
        save(blob)
        return result
    if cloud:
        from google.cloud import firestore
        db=database._get_firestore_client()
        if db is None:
            raise Problem('Private cloud storage unavailable.')
        doc=db.collection('runtime_config').document('assistant_v1_'+name)
        if change is None:
            return apply((doc.get(timeout=8).to_dict() or {}).get('ciphertext'),None)
        @firestore.transactional
        def run(tx):
            snap=doc.get(transaction=tx,timeout=8)
            return apply((snap.to_dict() or {}).get('ciphertext'),lambda b:tx.set(doc,{'ciphertext':b}))
        return run(db.transaction())
    with sqlite3.connect(config.DATA_DIR/'owner.sqlite',timeout=8) as db:
        db.execute('CREATE TABLE IF NOT EXISTS private_state (id TEXT PRIMARY KEY, blob BLOB)')
        db.execute('BEGIN IMMEDIATE')
        row=db.execute('SELECT blob FROM private_state WHERE id=?',(name,)).fetchone()
        return apply(row[0] if row else None, lambda b:db.execute('INSERT OR REPLACE INTO private_state VALUES (?,?)',(name,b)))


def update(kind,key,data,ttl=None,device=None,source='owner'):
    def write(rows):
        for k in list(rows):
            if not fresh(rows[k]):
                del rows[k]
        old=rows.get(key)
        r=record(kind,key,data,ttl,device,source,(old or {}).get('revision',0)+1)
        if old:
            r['created_at']=old['created_at']
        rows[key]=r
        return r
    return vault('memory',write)


def memories(kind='',query=''):
    rows=vault('memory')
    return sorted([r for r in rows.values() if fresh(r) and r['visibility']=='owner' and
                   (not kind or r['kind']==kind) and query.casefold() in json.dumps(r,ensure_ascii=False).casefold()],
                  key=lambda r:r['updated_at'],reverse=True)[:40]


def erase(key):
    def change(rows):
        if not rows.pop(key,None):
            raise Problem('Memory no longer exists.')
    vault('memory',change)


def context():
    try:
        rows=[r for r in memories() if r['kind'] in ('preference','task','resource')][:8]
        return json.dumps([r['data'] for r in rows],ensure_ascii=False)[:1800]
    except Exception:
        return 'Unavailable'


def queue(action,payload,scope,summary):
    key=digest([action,payload,scope])[:32]
    def change(items):
        now=time.time()
        for k,v in list(items.items()):
            if v['status']=='pending' and v['expires']<now:
                del items[k]
            elif v['status'] in ('verified','cancelled','failed') and now-v['created']>90*86400:
                del items[k]
        old=items.get(key)
        if old and old['status']=='verified' and action in ('memory','workspace'):
            items[old['nonce']]=items.pop(key)
            old=None
        if old and old['status'] not in ('cancelled','failed'):
            return {k:old.get(k) for k in ('id','status','receipt','summary')}
        job={'id':key,'action':action,'scope':scope,'payload':payload,'summary':summary,
             'status':'pending','created':now,'expires':now+600,'nonce':uuid.uuid4().hex}
        items[key]=job
        return {'id':key,'status':'pending','summary':summary}
    return vault('operations',change)


def claim(key,nonce,approved):
    def change(items):
        j=items.get(key)
        if not j or j['status']!='pending' or j['expires']<time.time() or j['nonce']!=nonce:
            raise Problem('This review is stale or already processed. Refresh the list.')
        if digest([j['action'],j['payload'],j['scope']])[:32]!=key:
            raise Problem('Review changed.')
        j['status']='running' if approved else 'cancelled'
        j['grant']=record('grant',j['nonce'],dict(issuer='authenticated_owner',mode='one_use',action=j['action'],
            targets=[j['scope']],effect_digest=key,limits=['one operation'],exclusions=[],
            assurance='step_up',state='spent' if approved else 'revoked',proof_ref='dashboard:'+j['nonce']),600)
        if not approved:
            j.pop('payload',None)
        return j
    return vault('operations',change)


def finish(job,status,receipt):
    def change(items):
        j=items[job['id']]
        if j['status']!='running' or j['nonce']!=job['nonce']:
            raise Problem('Operation state changed.')
        j['status']=status
        j.pop('payload',None)
        j['receipt']=receipt[:500]
        j['audit']=record('receipt',j['id'],dict(task_id=j['nonce'],operation_id=j['id'],action=j['action'],
            target_id=j['scope'],authority_ref=j['nonce'],payload_digest=j['id'],status=status,
            evidence=[j['receipt']],**({'verified_at':utc()} if status=='verified' else {})),90*86400)
    vault('operations',change)
