"""Single-owner Google APIs with PKCE, revision-bound previews and no automatic writes."""
import base64, hashlib, json, mimetypes, re, secrets, time
from datetime import datetime, timedelta
from email.message import EmailMessage
from email import policy
from email.utils import getaddresses
from urllib.parse import urlencode,quote
from zoneinfo import ZoneInfo
import httpx
from backend.services.owner_store import vault,digest,Problem,queue
from backend.config import get_effective_runtime_config

import os
PORTAL=os.getenv("PUBLIC_BASE_URL","http://localhost:8765").rstrip("/")
CALLBACK=PORTAL+"/api/google/callback"
SCOPE=['https://www.googleapis.com/auth/'+s for s in ('gmail.readonly','gmail.compose','calendar.events','calendar.freebusy')]
MAIL='https://gmail.googleapis.com/gmail/v1/users/me'
CAL='https://www.googleapis.com/calendar/v3'
EVENTS=CAL+'/calendars/primary/events'
TOKEN='https://oauth2.googleapis.com/token'
ZONE='Asia/Kolkata'


def enc(s):
    return base64.urlsafe_b64encode(s).decode().rstrip('=')


def ident(s):
    if not isinstance(s,str) or not re.fullmatch(r'[A-Za-z0-9_=-]{1,512}',s):
        raise Problem('Use a valid resource ID.')
    return s


def setup(client):
    web=client.get('web',{})
    if not web.get('client_id','').endswith('.apps.googleusercontent.com') or not web.get('client_secret') or CALLBACK not in web.get('redirect_uris',[]):
        raise Problem('Choose the Web application client JSON with the exact CRUCI redirect URI.')
    def save(d):
        if d.get('account'):
            raise Problem('Disconnect the current Google account before changing the client.')
        d.clear()
        d.update(client_id=web['client_id'],client_secret=web['client_secret'])
    vault('google',save)


def status():
    d=vault('google')
    return {'configured':bool(d.get('client_id')),'account':d.get('account',''),'redirect':CALLBACK}


def start():
    state=secrets.token_urlsafe(32)
    verifier=secrets.token_urlsafe(48)
    def begin(d):
        if not d.get('client_id'):
            raise Problem('Upload the Google web client JSON first.')
        d['attempt']={'hash':digest(state),'verifier':verifier,'end':time.time()+600}
        return d['client_id']
    client=vault('google',begin)
    return 'https://accounts.google.com/o/oauth2/v2/auth?'+urlencode(dict(client_id=client,
        redirect_uri=CALLBACK,response_type='code',scope=' '.join(SCOPE),state=state,
        code_challenge=enc(hashlib.sha256(verifier.encode()).digest()),code_challenge_method='S256',
        access_type='offline',prompt='select_account consent'))


def exchange(cfg,**fields):
    r=httpx.post(TOKEN,data=dict(client_id=cfg['client_id'],client_secret=cfg['client_secret'],**fields),timeout=15)
    if not r.is_success:
        raise Problem('Google authorization expired or failed. Reconnect in Settings.')
    return r.json()


def callback(state,code):
    def take(d):
        a=d.get('attempt',{})
        if a.get('hash')!=digest(state) or a.get('end',0)<time.time():
            raise Problem('Invalid or expired consent request.')
        d.pop('attempt')
        return d,a['verifier']
    cfg,verifier=vault('google',take)
    t=exchange(cfg,grant_type='authorization_code',code=code,code_verifier=verifier,redirect_uri=CALLBACK)
    if not t.get('refresh_token') or not set(SCOPE).issubset(t.get('scope','').split()):
        raise Problem('Google did not grant all requested permissions. Reconnect and review consent.')
    headers={'Authorization':'Bearer '+t['access_token']}
    r=httpx.get(MAIL+'/profile',headers=headers,timeout=15)
    cal=httpx.get(EVENTS,headers=headers,params={'maxResults':1,'fields':'kind'},timeout=15)
    if not r.is_success or not cal.is_success:
        raise Problem('Enable Gmail and Calendar APIs in the Google project, then reconnect.')
    email=r.json()['emailAddress']
    def save(d):
        if d.get('client_id')!=cfg['client_id'] or d.get('account',email)!=email:
            raise Problem('The Google account changed. Disconnect before switching.')
        d.update(account=email,refresh=t['refresh_token'],access=t['access_token'],until=time.time()+t['expires_in'])
    vault('google',save)


def disconnect():
    def clear(d):
        old=d.get('refresh')
        d.clear()
        return old
    old=vault('google',clear)
    if old:
        try:
            return httpx.post('https://oauth2.googleapis.com/revoke',data={'token':old},timeout=10).is_success
        except httpx.HTTPError:
            return False
    return True


def access(account):
    cfg=vault('google')
    if not account or account!=cfg.get('account'):
        raise Problem('Reconnect the correct Google account.')
    if cfg.get('until',0)>time.time()+90:
        return cfg['access']
    t=exchange(cfg,grant_type='refresh_token',refresh_token=cfg['refresh'])
    def save(d):
        if d.get('refresh')!=cfg['refresh']:
            raise Problem('Google connection changed.')
        d.update(access=t['access_token'],until=time.time()+t['expires_in'],refresh=t.get('refresh_token',cfg['refresh']))
    vault('google',save)
    return t['access_token']


class Google:
    def __init__(self,account):
        self.account=account
        self.token=access(account)

    def api(self,url,method='GET',params=None,body=None,etag=None):
        headers={'Authorization':'Bearer '+self.token}
        if etag:
            headers['If-Match']=etag
        for attempt in range(3):
            try:
                r=httpx.request(method,url,params=params,json=body,headers=headers,timeout=18)
            except httpx.HTTPError:
                if method!='GET' or attempt==2: raise
            else:
                if r.is_success:
                    return r.json() if r.content else {}
                if r.status_code==412:
                    raise Problem('Google record changed. Review the latest version.')
                if r.status_code in (400,401,403,404,409,429):
                    raise Problem('Google rejected the request ('+str(r.status_code)+'). Check access, quota and selected record.')
                if method!='GET' or attempt==2:
                    raise RuntimeError('Google result uncertain')
            time.sleep(.4*2**attempt)

    def message(self,mid,full=False):
        m=self.api(MAIL+'/messages/'+ident(mid),params={'format':'full' if full else 'metadata'})
        p=m.get('payload',{})
        headers={h['name'].lower():h['value'] for h in p.get('headers',[])}
        result={k:headers[k][:600] for k in ('from','to','cc','reply-to','subject','date','message-id','references') if k in headers}
        result.update(id=m['id'],thread_id=m['threadId'],snippet=m.get('snippet','')[:400],labels=m.get('labelIds',[]))
        if full:
            chunks=[];files=[]
            def parse(part):
                if part.get('filename'):
                    files.append(part['filename'][:120]);return
                if part.get('mimeType')=='text/plain' and part.get('body',{}).get('data'):
                    chunks.append(base64.urlsafe_b64decode(part['body']['data']+'===').decode('utf8','replace'))
                for child in part.get('parts',[]):parse(child)
            parse(p)
            result.update(text=('\n'.join(chunks) or result['snippet'])[:6000],attachments=files[:20],plain_text_available=bool(chunks))
        return result

    def read(self,action,a):
        if action=='gmail_search':
            page=self.api(MAIL+'/messages',params={'q':a.get('query','in:inbox'),'maxResults':5,**page_token(a)})
            return {'messages':[self.message(x['id']) for x in page.get('messages',[])],'next':page.get('nextPageToken')}
        if action=='gmail_get_message':
            return self.message(a['id'],True)
        if action=='gmail_read_thread':
            t=self.api(MAIL+'/threads/'+ident(a['id']),params={'format':'minimal'})
            return {'messages':[self.message(x['id'],True) for x in t.get('messages',[])[-4:]],'total':len(t.get('messages',[]))}
        if action=='gmail_get_draft':
            return self.draft(a['id'])[0]
        if action=='calendar_get_event':
            return brief(self.api(EVENTS+'/'+ident(a['id'])))
        if action=='calendar_free_busy':
            return self.busy(a)
        if action=='calendar_list_events':
            start,end=interval(a)
            page=self.api(EVENTS,params=dict(timeMin=start,timeMax=end,singleEvents='true',orderBy='startTime',maxResults=20,**page_token(a)))
            return {'events':[brief(e) for e in page.get('items',[])],'next':page.get('nextPageToken')}
        raise Problem('Unknown Google read.')

    def busy(self,a):
        start,end=interval(a)
        ids=['primary']+addresses(a.get('attendees',''))
        d=self.api(CAL+'/freeBusy','POST',body={'timeMin':start,'timeMax':end,'items':[{'id':x} for x in ids]})
        return {k:d.get('calendars',{}).get(k,{'errors':['unknown']}) for k in ids}

    def draft(self,did):
        r=self.api(MAIL+'/drafts/'+ident(did),params={'format':'raw'})
        from email.parser import BytesParser
        msg=BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(r['message']['raw']+'==='))
        part=msg.get_body(preferencelist=('plain',))
        if not part or any(p.get_content_type()=='text/html' and not p.get_filename() for p in msg.walk()):
            raise Problem('Review this formatted draft directly in Gmail.')
        text=part.get_content()
        if len(text)>12000:
            raise Problem('Review this long draft directly in Gmail.')
        view={h:str(msg.get(h,'')) for h in ('From','To','Cc','Bcc','Subject')}
        view.update(body=text,attachments=[p.get_filename() or 'unnamed' for p in msg.iter_attachments()],id=did)
        return view,digest(r['message']['raw'])

    def prepare(self,action,a):
        if action=='gmail_send_draft':
            view,revision=self.draft(a['id'])
            if not view['To']: raise Problem('Specify the recipient first.')
            return {'draft':view,'revision':revision}
        if action=='gmail_save_draft':
            d={k:a.get(k,'') for k in ('to','cc','bcc','subject','body','reply_to','attachment','id')}
            if d['id']:
                previous,d['revision']=self.draft(d['id'])
                d['previous']=previous
                if previous['attachments']:
                    raise Problem('Edit existing attachments directly in Gmail to preserve them.')
            if d['reply_to']:
                original=self.message(d['reply_to'])
                d['thread']=original['thread_id']
                d['in_reply_to']=original.get('message-id','')
                d['references']=(original.get('references','')+' '+d['in_reply_to']).strip()
                d['subject']=original.get('subject','')
                if not d['to']:d['to']=original.get('reply-to') or original.get('from','')
            for k in ('to','cc','bcc'):
                d[k]=', '.join(addresses(d[k]))
            if not d['to'] or not d['body'] or len(d['body'])>12000 or '\n' in d['subject'] or '\r' in d['subject']:
                raise Problem('Provide recipient, single-line subject and a body up to 12000 characters.')
            if d['attachment']:
                d['sha256']=attachment(d['attachment'])[1]
            return d
        if action not in ('calendar_create_event','calendar_update_event','calendar_cancel_event','reminder_save'):
            raise Problem('Unknown Google action.')
        old={}
        if action in ('calendar_update_event','calendar_cancel_event'):
            old=self.api(EVENTS+'/'+ident(a['id']))
            if old.get('recurrence') or old.get('recurringEventId') and a.get('occurrence')!='single':
                raise Problem('Select an individual occurrence with occurrence=single. Manage entire series in Calendar.')
        event={}
        if action!='calendar_cancel_event':
            for k in ('title','description','location'):
                if k in a:event['summary' if k=='title' else k]=a[k]
            if not old and not event.get('summary'):raise Problem('Provide a title.')
            if 'attendees' in a:
                guests=addresses(a['attendees'])
                prior={x['email']:x for x in old.get('attendees',[]) if 'email' in x}
                event['attendees']=[prior.get(x,{'email':x}) for x in guests]
            if 'start' in a or 'end' in a or not old:
                start,end=interval(a,action=='reminder_save')
                event.update(start={'dateTime':start,'timeZone':ZONE},end={'dateTime':end,'timeZone':ZONE})
            if 'minutes' in a or action=='reminder_save':
                minutes=int(a.get('minutes',0))
                if not 0<=minutes<=40320:raise Problem('Invalid reminder offset.')
                event['reminders']={'useDefault':False,'overrides':[{'method':'popup','minutes':minutes}]}
            if action=='reminder_save':event['transparency']='transparent'
            if not event:raise Problem('Specify a change.')
        details={'event':event,'before':brief(old),'notify':'all' if event.get('attendees') or old.get('attendees') else 'none'}
        if event.get('start'):
            details['availability']=self.busy({'start':event['start']['dateTime'],'end':event['end']['dateTime'],'attendees':a.get('attendees','')})
        return details

    def commit(self,job):
        a=job['payload']; action=job['action']
        if action=='gmail_send_draft':
            did=a['draft']['id']
            if self.draft(did)[1]!=a['revision']:raise Problem('Draft changed. Review again.')
            m=self.api(MAIL+'/drafts/send','POST',body={'id':did})
            if 'SENT' not in self.message(m['id'])['labels']:raise RuntimeError()
            return 'Sent message '+m['id']+' in thread '+m['threadId']
        if action=='gmail_save_draft':
            msg=EmailMessage()
            msg['From']=self.account
            for key in ('to','cc','bcc','subject'):
                if a[key]:msg[key]=a[key]
            if a.get('in_reply_to'):
                msg['In-Reply-To']=a['in_reply_to'];msg['References']=a['references']
            msg.set_content(a['body'])
            if a['attachment']:
                raw,sha,path=attachment(a['attachment'])
                if sha!=a['sha256']:raise Problem('Attachment changed.')
                mime=mimetypes.guess_type(path.name)[0] or 'application/octet-stream'
                msg.add_attachment(raw,maintype=mime.split('/')[0],subtype=mime.split('/')[1],filename=path.name)
            draft={'message':{'raw':enc(msg.as_bytes(policy=policy.SMTP))}}
            if a.get('thread'):draft['message']['threadId']=a['thread']
            did=a['id']
            if did and self.draft(did)[1]!=a['revision']:raise Problem('Draft changed. Review again.')
            d=self.api(MAIL+'/drafts'+('/'+did if did else ''),'PUT' if did else 'POST',body=draft)
            view,_=self.draft(d['id'])
            if view['body'].strip()!=a['body'].strip() or view['Subject']!=a['subject']:raise RuntimeError()
            return 'Gmail draft saved (unsent) '+d['id']
        old=a['before']; event=a['event']; eid=old.get('id')
        params={'sendUpdates':a['notify']}
        if a.get('availability'):
            guests=', '.join(x for x in a['availability'] if x!='primary')
            if self.busy({'start':event['start']['dateTime'],'end':event['end']['dateTime'],'attendees':guests})!=a['availability']:
                raise Problem('Availability changed. Review again.')
        if action=='calendar_cancel_event':
            self.api(EVENTS+'/'+ident(eid),'DELETE',params,etag=old['etag'])
            return 'Calendar cancellation accepted '+eid
        if eid:
            r=self.api(EVENTS+'/'+ident(eid),'PATCH',params,event,old['etag'])
        else:
            r=self.api(EVENTS,'POST',params,{**event,'id':job['id']})
        check=self.api(EVENTS+'/'+ident(r['id']))
        if check.get('etag')!=r.get('etag') or check.get('status')=='cancelled':raise RuntimeError()
        return 'Calendar saved '+check['id']+' '+check.get('htmlLink','')


def page_token(a):
    return {'pageToken':a['page']} if a.get('page') else {}


def addresses(value):
    if not value:return []
    if '\r' in value or '\n' in value:raise Problem('Invalid address header.')
    result=[addr for _,addr in getaddresses([value])]
    if not result or len(result)>20 or any(not re.fullmatch(r'[^@\s,<>]+@[^@\s,<>]+\.[^@\s,<>]+',addr) for addr in result):
        raise Problem('Use complete, unambiguous email addresses.')
    return result


def interval(a,reminder=False):
    try:
        zone=ZoneInfo(ZONE)
        start=datetime.fromisoformat(a['start'])
        end=datetime.fromisoformat(a['end']) if a.get('end') else start+timedelta(minutes=5) if reminder else None
        if not end or not start.tzinfo or not end.tzinfo or start>=end:raise ValueError()
        return start.astimezone(zone).isoformat(),end.astimezone(zone).isoformat()
    except (ValueError,KeyError,TypeError):
        raise Problem('Specify exact ISO start and end times with timezone offsets.')


def brief(e):
    return {k:v for k,v in e.items() if k in ('id','summary','etag','status','start','end','attendees','location','recurrence','recurringEventId','reminders','description','htmlLink')}


def attachment(rel):
    from backend.tools.workspace import resolve
    p=resolve(rel)
    if not p.is_file() or p.suffix.lower() not in ('.pdf','.docx','.pptx','.xlsx','.txt','.csv','.png','.jpg') or p.stat().st_size>8_000_000:
        raise Problem('Use a supported document or image up to 8 MB in the cloud workspace.')
    raw=p.read_bytes()
    return raw,hashlib.sha256(raw).hexdigest(),p
