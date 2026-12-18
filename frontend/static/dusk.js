(()=>{
const $=id=>document.getElementById(id), body=document.body;
const icons={
home:"M3 10L12 3L21 10V21H15V14H9V21H3Z",
chat:"M21 11.5a9 9 0 0 1-13 8L3 21l1.5-5A9 9 0 1 1 21 11.5Z M8 10h8 M8 14h5",
monitor:"M4 4h16q2 0 2 2v9q0 2-2 2H4q-2 0-2-2V6q0-2 2-2Z M12 17v4 M8 21h8",
tasks:"M5 3h14q2 0 2 2v14q0 2-2 2H5q-2 0-2-2V5q0-2 2-2Z M7 12l3 3 7-7",
mail:"M4 5h16q2 0 2 2v10q0 2-2 2H4q-2 0-2-2V7q0-2 2-2Z M3 7l9 6 9-6",
folder:"M2 6q0-2 2-2h5l3 3h8q2 0 2 2v9q0 2-2 2H4q-2 0-2-2Z M2 10h20",
memory:"M6 6a3 3 0 0 1 6-1v14a3 3 0 0 1-6-1 4 4 0 0 1-2-7 4 4 0 0 1 2-5Zm12 0a3 3 0 0 0-6-1v14a3 3 0 0 0 6-1 4 4 0 0 0 2-7 4 4 0 0 0-2-5ZM4 11h3m10 0h3",
review:"M12 2l8 3v6q0 7-8 11-8-4-8-11V5Z M8 12l3 3 5-6",
pulse:"M2 12h5l3-9 4 18 3-9h5",
bell:"M5 10a7 7 0 0 1 14 0q0 5 2 7H3q2-2 2-7M10 20q2 3 4 0",
settings:"M3 7h5m4 0h9M3 17h9m4 0h5M8 7a2 2 0 1 0 4 0 2 2 0 1 0-4 0m4 10a2 2 0 1 0 4 0 2 2 0 1 0-4 0",
menu:"M3 6h18M3 12h18M3 18h18",phone:"M5 3h4l2 5-3 2q2 4 6 6l2-3 5 2v4q0 3-4 2A20 20 0 0 1 3 7Q2 3 5 3Z",
video:"M4 5h10q2 0 2 2v10q0 2-2 2H4q-2 0-2-2V7q0-2 2-2ZM16 10l6-4v12l-6-4",
slides:"M2 4h20M4 4v12h16V4M12 16v5m-4 0 4-3 4 3M8 12l3-3 2 2 3-3",
calendar:"M3 5h18v16H3ZM7 3v4m10-4v4M3 10h18M7 15h3",
send:"M12 20V4M5 11l7-7 7 7",plus:"M12 4v16M4 12h16",x:"M5 5l14 14M5 19 19 5",refresh:"M20 4v6h-6M20 10a8 8 0 1 0 0 5"
};
document.querySelectorAll('[data-icon]').forEach(b=>{
 const svg=document.createElementNS('http://www.w3.org/2000/svg','svg');
 svg.setAttribute('viewBox','0 0 24 24');svg.setAttribute('aria-hidden','true');
 svg.innerHTML='<path d="'+icons[b.dataset.icon]+'"/>';b.prepend(svg);
});
const hour=new Date().getHours();
$('welcome').firstChild.textContent='Good '+(hour<12?'morning':hour<17?'afternoon':'evening')+', ';
const home=document.querySelector('[data-tab="voice"]'),feed=$('chat-feed');
function sync(){
 const tab=document.querySelector('.tab-btn.active');
 const thread=body.classList.contains('thread')&&tab===home;
 $('heading').textContent=thread?'Conversation':tab?.textContent.trim()||'Home';
 $('history').classList.toggle('current',thread);
 if(thread)requestAnimationFrame(()=>feed.scrollTop=feed.scrollHeight);
}
document.querySelectorAll('.tab-btn').forEach(b=>new MutationObserver(sync).observe(b,{attributes:true,attributeFilter:['class']}));
window.showThread=()=>{if(!home.classList.contains('active'))home.click();body.classList.add('thread');sync()};
$('history').onclick=window.showThread;
home.onclick=()=>{body.classList.remove('thread');sync()};
$('back-home').onclick=()=>home.click();
$('menu-open').onclick=()=>body.classList.add('drawer');
$('shade').onclick=()=>body.classList.remove('drawer');
$('rail').addEventListener('click',e=>{if(e.target.closest('button'))body.classList.remove('drawer')});
document.addEventListener('keydown',e=>{if(e.key==='Escape')body.classList.remove('drawer')});
for(const [button,id] of [['alerts-open','alerts'],['actions-open','shortcuts']]){
 $(button).onclick=()=>$(id).showModal();
 $(id).addEventListener('click',e=>{if(e.target===$(id)||e.target.closest('.chip,[data-hub]'))$(id).close()});
}
new MutationObserver(()=>{if(!$('incoming-call-modal').classList.contains('hidden'))document.querySelectorAll('dialog[open]').forEach(d=>d.close())}).observe($('incoming-call-modal'),{attributes:true,attributeFilter:['class']});
const screenBox=document.querySelector(".screen-box");
$("leave-screen").onclick=()=>$("expand-screen-btn").click();
new MutationObserver(()=>$("leave-screen").classList.toggle("hidden",!screenBox.classList.contains("fullscreen"))).observe(screenBox,{attributes:true,attributeFilter:["class"]});
const canvas=$('aura'),orb=$('voice-orb');
const ctx=canvas.getContext('2d');
const reduced=matchMedia('(prefers-reduced-motion: reduce)');
let visible=false,frame=0,previous=0,phase=0,flow=0;
let mic=0,reply=0,gradient;

// Reuse one sample buffer per Web Audio tap. No recording or extra microphone request.
const taps={};
function tap(name,source){
  try{
    let meter=taps[name];
    if(!meter || meter.node.context!==source.context){
      const node=source.context.createAnalyser();
      node.fftSize=1024;
      meter=taps[name]={node,samples:new Float32Array(node.fftSize)};
    }
    source.connect(meter.node);
    if(!frame)wake();
  }catch(_){ delete taps[name]; } // Visualization must never interrupt a call.
}
let muted=false;
window.cruciAura={
  input(source){tap('mic',source)},
  output(source){tap('reply',source)},
  mute(on){muted=on;if(on)mic=0},
  interrupt(){delete taps.reply;reply=0},
  reset(){delete taps.mic;delete taps.reply;mic=reply=0;muted=false}
};
function level(meter,gate){
  if(!meter || meter.node.context.state!=='running')return 0;
  const a=meter.samples;
  meter.node.getFloatTimeDomainData(a);
  let sum=0;
  for(let k=0;k<a.length;k++)sum+=a[k]*a[k];
  const rms=Math.sqrt(sum/a.length);
  return Math.min(1,Math.log1p(32*Math.max(0,rms-gate))/1.8);
}
function follow(value,target,dt){
  return value+(target-value)*(1-Math.exp(-dt/(target>value ? .040 : .205)));
}

// Shared angular basis. Each ribbon only needs multiply-adds inside its path loop.
const segments=108,points=[];
for(let j=0;j<segments;j++){
  const a=2*Math.PI*j/segments;
  points.push({x:Math.cos(a),y:Math.sin(a),c:Math.cos(2*a),s:Math.sin(2*a),
    p:Math.cos(3*a),q:Math.sin(3*a),u:Math.cos(5*a),v:Math.sin(5*a)});
}
const ribbons=Array.from({length:64},(_,i)=>{
  const v=i/63;
  return {v,fold:Math.sin(v*Math.PI),alpha:.28+.45*Math.cos(v*Math.PI)**12,width:i%10===0?1.12:.57};
});
function draw(now){
  frame=0;
  if(!visible||document.hidden)return;
  const dt=previous?Math.min(.05,(now-previous)/1000):1/60;
  previous=now;
  mic=follow(mic,muted?0:level(taps.mic,.008),dt);
  reply=follow(reply,level(taps.reply,.003),dt);
  const energy=Math.min(1,mic+reply*.95);
  if(!reduced.matches){
    phase+=dt*(.50+mic*.95+reply*.65+(orb.classList.contains('working') ? .6 : 0));
    flow+=dt*(.9+energy*2);
  }
  const strength=reduced.matches?0:energy;
  const t=phase,scale=canvas.width/400;
  ctx.setTransform(scale,0,0,scale,canvas.width/2,canvas.height/2);
  ctx.clearRect(-200,-200,400,400);
  ctx.globalCompositeOperation='lighter';
  ctx.strokeStyle=gradient;
  const depth=14.5+strength*4;
  const wx=depth*Math.cos(.9*t),wy=-depth*Math.sin(.9*t);
  const base=103+strength*10;
  for(const line of ribbons){
    const v=line.v;
    const a=t+v*4,b=v*3-1.4*t,c=t+v*3,d=t+v*5;
    const bend=14+strength*4,ripple=6+strength*4;
    const A=bend*Math.sin(a),B=bend*Math.cos(a);
    const C=8*Math.sin(b)+line.fold*wx,D=8*Math.cos(b)+line.fold*wy;
    const E=ripple*Math.cos(c+flow*.36),F=-ripple*Math.sin(c+flow*.36);
    const G=11*Math.cos(d),H=-11*Math.sin(d),R=base-line.fold*depth;
    ctx.beginPath();
    for(let j=0;j<segments;j++){
      const z=points[j];
      const r=R+A*z.p+B*z.q+C*z.c+D*z.s+E*z.u+F*z.v;
      ctx.lineTo(r*z.x,r*z.y+G*z.c+H*z.s);
    }
    ctx.closePath();
    ctx.globalAlpha=Math.min(1,line.alpha*(1+.58*energy));
    ctx.lineWidth=line.width;
    ctx.stroke();
  }
  if(!reduced.matches||taps.mic||taps.reply||energy>.001)frame=requestAnimationFrame(draw);
}
function wake(){
  if(frame)cancelAnimationFrame(frame);
  previous=0;
  frame=visible&&!document.hidden?requestAnimationFrame(draw):0;
}
new ResizeObserver(([entry])=>{
  const width=entry.contentRect.width;
  visible=width>0;
  if(visible){
    const size=Math.min(840,Math.round(width*Math.min(2.5,Math.max(1.6,devicePixelRatio))));
    canvas.width=canvas.height=size;
    const scale=size/400;
    ctx.setTransform(scale,0,0,scale,size/2,size/2);
    gradient=ctx.createLinearGradient(-80,-92,73,104);
    ['#ffde95','#ff9456','#ff6183','#e75ac1','#9660ff','#8997ff'].forEach((c,i)=>gradient.addColorStop(i/5,c));
  }
  wake();
}).observe(canvas);
document.addEventListener('visibilitychange',wake);
reduced.addEventListener?.('change',wake);
new MutationObserver(()=>{if(reduced.matches)wake()}).observe(orb,{attributes:true,attributeFilter:['class']});
})();
