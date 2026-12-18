import asyncio
from urllib.parse import urlparse, parse_qs
import pytest
from backend.services import owner_store as store, assistant_hub as hub, google_owner as google
from backend.tools import workspace

@pytest.fixture(autouse=True)
def local(monkeypatch,tmp_path):
    monkeypatch.delenv('RENDER',raising=False)
    monkeypatch.setenv('CRUCI_FORCE_CLOUD_ONLY','0')
    monkeypatch.setattr(store.config,'DATA_DIR',tmp_path)
    monkeypatch.setattr(store.config,'load_env_settings',lambda:type('Dummy',(),{'cruci_session_secret':'a'*48})())
    monkeypatch.setattr(workspace,'root',lambda:tmp_path)

def test_approval():
    result=asyncio.run(hub.invoke('assistant_memory',dict(action='remember',key='language',value='Tamil'),'text'))
    assert result['status']=='pending'
    assert not store.memories()
    job=store.vault('operations')[result['id']]
    with pytest.raises(store.Problem):store.claim(job['id'],'wrong',True)
    assert asyncio.run(hub.review(job['id'],job['nonce'],True))['status']=='verified'
    assert 'Tamil' in store.context()
    with pytest.raises(store.Problem):store.claim(job['id'],job['nonce'],True)
    assert 'payload' not in store.vault('operations')[job['id']]

def test_file_recovery():
    rev=workspace.apply('write','notes.txt','absent',content='original')['revision']
    saved=workspace.apply('trash','notes.txt',rev)
    workspace.apply('restore','notes.txt','absent',recovery=saved['recovery_id'])
    assert workspace.read('notes.txt')['content']=='original'
    with pytest.raises(ValueError):workspace.apply('write','notes.txt','absent',content='stale')
    for name in ['../outside','.env','secret.json','.cruci-recovery','a:b']:
        with pytest.raises(ValueError):workspace.resolve(name)

def test_health():
    samples=[dict(time=i*60,cpu_percent=96) for i in range(6)]
    assert not hub.assess(samples[:5])
    assert hub.assess(samples)[0][0]=='cpu_percent'

def test_no_send_changed_draft(monkeypatch):
    g=object.__new__(google.Google)
    monkeypatch.setattr(g,'draft',lambda _:({},'edited'))
    with pytest.raises(store.Problem,match='Draft changed'):
        g.commit(dict(action='gmail_send_draft',payload=dict(draft=dict(id='d1'),revision='old')))

def test_callback(monkeypatch):
    google.setup({'web':dict(client_id='example.apps.googleusercontent.com',client_secret='dummy',redirect_uris=[google.CALLBACK])})
    q=parse_qs(urlparse(google.start()).query)
    assert q['code_challenge_method']==['S256']
    calls=[]
    def fake(cfg,**kw):
        calls.append(kw)
        raise store.Problem('test')
    monkeypatch.setattr(google,'exchange',fake)
    for state in ['wrong',q['state'][0],q['state'][0]]:
        with pytest.raises(store.Problem):google.callback(state,'code')
    assert len(calls)==1 and calls[0]['code_verifier']
