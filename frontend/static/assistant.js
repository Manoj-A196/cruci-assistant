window.installAssistant = function({api, appendMsg, $, allowed}) {
  const modal=$("assistant-hub"), view=$("ah-view"), status=$("ah-message"), pin=$("ah-pin");
  let state={}, active="google", stamp=0;
  function el(tag,text,klass) {
    const n=document.createElement(tag);
    if(text!==undefined)n.textContent=text;
    if(klass)n.className=klass;
    return n;
  }
  function say(text,error=false) {
    status.textContent=text;
    status.classList.toggle("problem",error);
  }
  function btn(title,work,kind="") {
    const b=el("button",title,kind); b.type="button";
    b.onclick=async()=>{
      b.disabled=true;
      try {say("Working…"); await work(); if(status.textContent==="Working…")say("");}
      catch(e){say(e.message,true);}
      finally{b.disabled=false;}
    };
    return b;
  }
  function block(title,detail) {
    const box=el("section",undefined,"ah-box");
    box.append(el("h3",title));
    if(detail)box.append(el("p",detail));
    view.append(box);
    return box;
  }
  function result(box,value) {
    let out=box.querySelector("pre");
    if(!out){out=el("pre"); box.append(out);}
    out.textContent=typeof value==="string"?value:JSON.stringify(value,null,2);
  }
  async function request(path,payload,secure=false) {
    if(secure) {
      if(!allowed())throw Error("Open the local CRUCI dashboard for private actions.");
      if(!pin.value.trim()){pin.focus();throw Error("Enter your CRUCI PIN above for this action.");}
      payload={...payload,pin:pin.value.trim()}; pin.value="";
    }
    const res=await api("/api/assistant/"+path,payload?{method:"POST",body:JSON.stringify(payload),cache:"no-store"}:{cache:"no-store"});
    const data=await res.json().catch(()=>({}));
    if(!res.ok || data.ok===false)throw Error(data.error||data.detail||"Request failed. Refresh and check the result before retrying.");
    return data;
  }
  async function refresh(){
    state=await request("status");
    $("ah-summary").textContent=(state.device?"macOS online":"macOS offline")+" · "+state.pending+" pending";
    $("ah-review").textContent="Review ("+state.pending+")";
    $("ah-google-status").textContent=state.account||"Google disconnected";
  }
  function drawGoogle(){
    if(!state.account) {
      const box=block("Connect Google","Use a Google Cloud Web application client. Add the following authorized redirect URI. Your client file is encrypted by the CRUCI server. Never paste it in chat.");
      box.append(el("code",state.redirect));
      const client=el("input");client.type="file";client.accept=".json,application/json";client.setAttribute("aria-label","Google web client JSON");
      const url=el("a","Open Google Auth Platform ↗");
      url.href="https://console.cloud.google.com/auth/clients";url.target="_blank";url.rel="noopener noreferrer";
      box.append(url,el("p",state.configured?"Client saved. Choose a new file only to replace it.":"Select the downloaded Google client JSON."),client,
      btn("Connect Gmail and Calendar",async()=>{
        const file=client.files[0];
        if(!state.configured&&!file)throw Error("Select the web client JSON first.");
        if(file&&file.size>32768)throw Error("Choose the original small OAuth client JSON.");
        const payload={};
        if(file){try{payload.client=JSON.parse(await file.text());}catch(_){throw Error("Invalid client JSON.");}}
        const {url}=await request("google",payload,true);
        if(new URL(url).origin!=="https://accounts.google.com")throw Error("Unexpected sign-in page.");
        location.assign(url);
      },"primary"));
      return;
    }
    const box=block("Google workspace","Your request and relevant Google content go to Gemini for this one turn. No NVIDIA fallback or saved chat history here. Use Review to confirm changes.");
    const text=el("textarea");text.placeholder="Show unread messages from my professor and draft a short reply. Or find a free hour tomorrow.";
    text.rows=4;
    box.append(text,btn("Ask Gemini",async()=>{
      const data=await request("google-chat",{message:text.value},true);
      result(box,data.reply);
      await refresh();
    },"primary"));
    const daily=block("Daily briefing","Read the primary calendar and five recent unread inbox messages directly from Google. Times use Asia/Kolkata.");
    for(const [title,tomorrow] of [["Today",false],["Tomorrow",true]])daily.append(btn(title,async()=>result(daily,await request("briefing",{tomorrow},true))));
    const direct=block("Direct actions","Use Google without sending the content to an AI model. Draft first, then review sending by draft ID. All changes require approval.");
    actionForm(direct,[
      ["Search mail","gmail","gmail_search","query"],["Read thread","gmail","gmail_read_thread","id"],
      ["Save draft","gmail","gmail_save_draft","to subject body cc bcc attachment reply_to"],
      ["Send saved draft","gmail","gmail_send_draft","id"],["List events","calendar","calendar_list_events","start end"],
      ["Check availability","calendar","calendar_free_busy","start end attendees"],
      ["Schedule","calendar","calendar_create_event","title start end attendees location minutes"],
      ["Update meeting","calendar","calendar_update_event","id title start end location occurrence"],
      ["Cancel meeting","calendar","calendar_cancel_event","id occurrence"],
      ["Calendar reminder","calendar","reminder_save","title start minutes"]
    ]);
    const link=block("Connected account",state.account);
    link.append(btn("Disconnect and revoke Google access",async()=>{
      if(!confirm("Remove the Google connection and revoke access?"))return;
      const d=await request("google",{disconnect:true},true);
      await show("google");say(d.revoked?"Google disconnected.":"Local access removed. Check your Google account to confirm revocation.");
    }));
  }
  function actionForm(box,options){
    const select=el("select"), fields=el("div"),out=el("div");
    select.setAttribute("aria-label","Action");
    options.forEach(([title],i)=>select.append(new Option(title,i)));
    const hints={minutes:"Popup lead time in minutes",start:"2026-12-22T10:00:00+05:30",end:"2026-12-22T10:30:00+05:30",attachment:"Cloud workspace path (optional)",occurrence:"single for one recurring instance",reply_to:"Original message ID (optional)",path:"Relative to your macOS college workspace",recovery:"Recovery ID from an earlier receipt"};
    select.onchange=()=>{
      fields.replaceChildren();out.replaceChildren();
      for(const key of options[select.selectedIndex][3].split(" ").filter(Boolean)){
        const label=el("label",key.replaceAll("_"," "));
        const field=el(["body","content"].includes(key)?"textarea":"input");
        field.name=key;field.placeholder=hints[key]||key;
        label.append(field);fields.append(label);
      }
    };
    select.onchange();
    box.append(select,fields,btn("Run or preview",async()=>{
      const [,name,action]=options[select.selectedIndex];
      const args={action};
      for(const field of fields.querySelectorAll("input,textarea")){
        if(field.value!=="")args[field.name]=field.name==="minutes"?Number(field.value):field.value;
      }
      const response=await request("tools",{name,args},true);
      result(out,response);await refresh();
      if(response.status==="pending")say("Prepared. Open Review to approve or reject.");
    },"primary"),out);
  }
  function drawReview(){
    const box=block("Review changes","Use your PIN to see private previews. Enter it again to approve or reject an individual change. Reviews expire after 10 minutes.");
    box.append(btn("Load previews and receipts",async()=>{
      const version=stamp;
      const data=await request("inbox",{},true);
      if(version!==stamp)return;
      while(box.nextSibling)box.nextSibling.remove();
      const pending=data.jobs.filter(j=>j.status==="pending");
      if(!pending.length)block("No pending actions");
      for(const job of pending){
        const card=block(job.summary,job.scope+" · expires "+new Date(job.expires*1000).toLocaleTimeString());
        result(card,job.payload);
        for(const approve of [true,false]) card.append(btn(approve?"Approve this change":"Reject",async()=>{
          const data=await request("review",{id:job.id,nonce:job.nonce,approve},true);
          card.replaceChildren(el("h3",data.status),el("p",data.receipt||"Cancelled."));
          await refresh();
        },approve?"primary":""));
      }
      const history=block("Recent operations");
      for(const job of data.jobs.filter(j=>j.status!=="pending").slice(0,12)){
        history.append(el("p",job.summary+" · "+job.status+" · "+(job.receipt||"Check destination before retrying.")));
      }
    },"primary"));
  }
  function drawFiles(){
    const box=block("macOS workspace","Use relative paths inside the selected Mac’s Workspace folder. Changes are previewed. Replaced and trashed files get a recovery ID. No permanent deletion.");
    actionForm(box,[["List folder","list","path"],["Search","search","path pattern"],["Read text","read","path"],
      ["Find duplicates","duplicates","path pattern"],["New folder","mkdir","path"],["Write text","write","path content"],
      ["Append text","append","path content"],["Copy","copy","path destination"],["Move or rename","move","path destination"],
      ["Move to recovery","trash","path"],["Restore","restore","path recovery"]].map(([title,action,keys])=>[title,"workspace_files",action,keys]));
  }
  function drawMemory(){
    const box=block("Owner memory","Keep short preferences here. Do not enter passwords or private message contents. Forgetting a record leaves the original conversation intact.");
    actionForm(box,[["Search saved memory","assistant_memory","query","query"],["Remember or correct","assistant_memory","remember","key value"],["Forget by ID","assistant_memory","forget","id"]]);
  }
  function drawHealth(){
    const box=block("macOS health","Read-only diagnostics on the selected Mac. While the server is awake and the Mac is connected, monitoring checks once per minute. Repeated CPU or memory pressure, low disk space and low battery trigger dashboard alerts.");
    box.append(btn("Check now",async()=>result(box,await request("health")),"primary"),
      btn(state.monitor?"Disable monitoring":"Enable monitoring",async()=>{
        await request("monitor",{enabled:!state.monitor},true);await show("health");
      }));
    for(const obs of state.observations)block(obs.data.comparison,obs.scope.device_id+" · "+new Date(obs.updated_at).toLocaleString());
  }
  async function show(page){
    active=page;const v=++stamp;view.replaceChildren();say("Loading…");
    modal.classList.remove("hidden");
    for(const b of modal.querySelectorAll("[data-page]"))b.classList.toggle("selected",b.dataset.page===page);
    try{await refresh();if(v!==stamp)return;say("");
      ({google:drawGoogle,review:drawReview,files:drawFiles,memory:drawMemory,health:drawHealth})[page]();
    }catch(e){say(e.message,true);}
  }
  function close(){stamp++;pin.value="";view.replaceChildren();modal.classList.add("hidden");}
  for(const b of modal.querySelectorAll("[data-page]"))b.onclick=()=>{pin.value="";show(b.dataset.page);};
  $("ah-open").onclick=()=>show("google");
  document.querySelectorAll("[data-hub]").forEach(b=>b.onclick=()=>show(b.dataset.hub));
  $("ah-close").onclick=close;
  document.addEventListener("keydown",e=>{if(e.key==="Escape"&&!modal.classList.contains("hidden"))close();});
  window.addEventListener("pagehide",close);
};
