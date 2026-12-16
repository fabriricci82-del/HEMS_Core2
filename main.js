// BLE-START (questa parte viene sostituita nella versione dimostrativa)
import {BleClient} from '@capacitor-community/bluetooth-le';
import {Filesystem,Directory,Encoding} from '@capacitor/filesystem';
import {Share} from '@capacitor/share';
import {Haptics} from '@capacitor/haptics';
import {Geolocation} from '@capacitor/geolocation';
const SVC="6e400001-b5a3-f393-e0a9-e50e24dcca9e",CMD="6e400002-b5a3-f393-e0a9-e50e24dcca9e",CHR="6e400003-b5a3-f393-e0a9-e50e24dcca9e",FIL="6e400004-b5a3-f393-e0a9-e50e24dcca9e";
let devId=null,inited=false;
const BLE={
  // id dato = riconnessione all'ultimo sensore senza la finestra di scelta
  async connect(onPkt,onFile,onDisc,id){
    if(!inited){await BleClient.initialize({androidNeverForLocation:true});inited=true}
    let name="Datalogger9";
    if(!id){const dev=await BleClient.requestDevice({services:[SVC]});id=dev.deviceId;name=dev.name||name}
    await BleClient.connect(id,()=>{devId=null;onDisc()},{timeout:10000});
    devId=id;
    await BleClient.startNotifications(devId,SVC,CHR,onPkt);
    await BleClient.startNotifications(devId,SVC,FIL,onFile);
    return {id,name};
  },
  async disconnect(){if(devId){const id=devId;devId=null;try{await BleClient.disconnect(id)}catch(e){}}},
  async send(a){if(devId)await BleClient.write(devId,SVC,CMD,new DataView(Uint8Array.from(a).buffer))},
  // GPS del telefono: chiede il permesso e chiama cb a ogni nuova posizione
  async gpsStart(cb,err){
    try{const p=await Geolocation.checkPermissions();if(p.location!=="granted"){const r=await Geolocation.requestPermissions({permissions:["location"]});if(r.location!=="granted")throw new Error("permesso di posizione negato")}}catch(e){err(e);return null}
    return Geolocation.watchPosition({enableHighAccuracy:true,timeout:20000,maximumAge:0},(pos,e)=>{if(e)err(e);else if(pos)cb(pos)});
  },
  async gpsStop(id){try{if(id)await Geolocation.clearWatch({id:await id})}catch(e){}},
  async vibrate(ms){try{await Haptics.vibrate({duration:ms})}catch(e){try{navigator.vibrate&&navigator.vibrate(ms)}catch(_){}}},
  async share(name,text){const r=await Filesystem.writeFile({path:name,data:text,directory:Directory.Cache,encoding:Encoding.UTF8});await Share.share({title:name,files:[r.uri]})},
  async fsWrite(path,data){await Filesystem.writeFile({path,data,directory:Directory.Data,encoding:Encoding.UTF8,recursive:true})},
  async fsAppend(path,data){await Filesystem.appendFile({path,data,directory:Directory.Data,encoding:Encoding.UTF8})},
  async fsRead(path){return (await Filesystem.readFile({path,directory:Directory.Data,encoding:Encoding.UTF8})).data},
  async fsDelete(path){try{await Filesystem.deleteFile({path,directory:Directory.Data})}catch(e){}}
};
// BLE-END

// ---------- tipi di sensore (byte 146 del pacchetto) ----------
const HW={0:{name:"Waveshare 1.47 + GY-91",rtc:true},1:{name:"StickS3 + DoF10",rtc:false},2:{name:"CoreS3 + DoF10",rtc:true},3:{name:"Core2 v1.3 + DoF10 (telefono + WT1 + WT2)",rtc:true}};
// v[]: 0-2 acc, 3-5 giro, 6-8 mag, 9 T, 10 P, 11 vibRMS, 12-14 roll pitch yaw, 15 batV, 16 fHz, 17-25 WT1, 26-34 WT2,
//      35 quota pressione (per la relativa), 36-44 WT3, 45 quota assoluta (QNH), 46 evento, 47 variometro,
//      48 velocita' al suolo km/h, 49 quota GPS, 50 lat, 51 lon, 52 rotta, 53 ora UTC del fix (s),
//      54 quota corretta (barometro+GPS+accelerometro), 55 sfasamento del barometro
const HDR="ms,ax,ay,az,gx,gy,gz,mx,my,mz,tempC,hPa,vibRMS,roll,pitch,yaw,batV,fHz,wt1_ax,wt1_ay,wt1_az,wt1_gx,wt1_gy,wt1_gz,wt1_roll,wt1_pitch,wt1_yaw,wt2_ax,wt2_ay,wt2_az,wt2_gx,wt2_gy,wt2_gz,wt2_roll,wt2_pitch,wt2_yaw,wt3_ax,wt3_ay,wt3_az,wt3_gx,wt3_gy,wt3_gz,wt3_roll,wt3_pitch,wt3_yaw,quotaRel_m,quotaAss_m,lat,lon,gpsAlt_m,gs_kmh,trk_deg,gps_utc,evento";
const COL=["#e5484d","#30a46c","#3e63dd"];
const $=i=>document.getElementById(i),st=$("st"),f=(x,d)=>(isFinite(x)?x:0).toFixed(d);
const esc=s=>String(s).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));

// ---------- impostazioni ricordate ----------
const PK="dl_prefs";
let P={};try{P=JSON.parse(localStorage.getItem(PK)||"{}")||{}}catch(e){P={}}
const saveP=()=>{try{localStorage.setItem(PK,JSON.stringify(P))}catch(e){}};
P.show=P.show||{core:true,baro:true,wt1:true,wt2:true,wt3:true};if(P.show.gps===undefined)P.show.gps=true;
P.open=P.open||["Quota relativa (m)","Core orientamento (°)","WT1 angoli (°)","WT2 angoli (°)","WT3 angoli (°)"];
P.fav=P.fav||["Quota relativa (m)"];
P.al=P.al||{a1:true,a2:true,a3:true,a4:true,a5:true};

const GROUPS=[["core","Core"],["baro","Quota·T·P"],["gps","GPS"],["wt1","WT1"],["wt2","WT2"],["wt3","WT3"]];
const CH=[
{g:"baro",t:"Quota relativa (m)",s:[35],n:[""],rel:true,dp:1},
{g:"baro",t:"Quota corretta, barometro e GPS (m)",s:[54,45,49],n:["Corretta","Baro","GPS"],dp:0},
{g:"baro",t:"Sfasamento del barometro (m)",s:[55],n:[""],dp:1},
{g:"baro",t:"Variometro (m/s)",s:[47],n:[""],dp:1},
{g:"baro",t:"Quota assoluta (m)",s:[45],n:[""],dp:1},
{g:"baro",t:"Pressione (hPa)",s:[10],n:[""],dp:1},
{g:"baro",t:"Temperatura (°C)",s:[9],n:[""],dp:1},
{g:"gps",t:"Velocità al suolo (km/h)",s:[48],n:[""],dp:0},
{g:"gps",t:"Quota GPS e barometrica (m)",s:[49,45],n:["GPS","Baro"],dp:0},
{g:"core",t:"Core accelerazione (g)",s:[0,1,2],n:["X","Y","Z"]},
{g:"core",t:"Core giroscopio (°/s)",s:[3,4,5],n:["X","Y","Z"],dp:1},
{g:"core",t:"Core magnetometro (µT)",s:[6,7,8],n:["X","Y","Z"],dp:1},
{g:"core",t:"Core orientamento (°)",s:[12,13,14],n:["Roll","Pitch","Yaw"],dp:1},
{g:"core",t:"Vibrazione RMS (g)",s:[11],n:[""],dp:3},
{g:"core",t:"Frequenza dominante (Hz)",s:[16],n:[""],dp:0},
{g:"wt1",t:"WT1 accelerazione (g)",s:[17,18,19],n:["X","Y","Z"]},
{g:"wt1",t:"WT1 giroscopio (°/s)",s:[20,21,22],n:["X","Y","Z"],dp:1},
{g:"wt1",t:"WT1 angoli (°)",s:[23,24,25],n:["Roll","Pitch","Yaw"],dp:1},
{g:"wt2",t:"WT2 accelerazione (g)",s:[26,27,28],n:["X","Y","Z"]},
{g:"wt2",t:"WT2 giroscopio (°/s)",s:[29,30,31],n:["X","Y","Z"],dp:1},
{g:"wt2",t:"WT2 angoli (°)",s:[32,33,34],n:["Roll","Pitch","Yaw"],dp:1},
{g:"wt3",t:"WT3 accelerazione (g)",s:[36,37,38],n:["X","Y","Z"]},
{g:"wt3",t:"WT3 giroscopio (°/s)",s:[39,40,41],n:["X","Y","Z"],dp:1},
{g:"wt3",t:"WT3 angoli (°)",s:[42,43,44],n:["Roll","Pitch","Yaw"],dp:1}];
CH.forEach((c,i)=>{
  const d=document.createElement("div");d.className="cht";
  d.innerHTML='<div class="chd"><button class="tt"></button><button class="star" aria-label="Tieni in cima">★</button></div><div class="hd"></div><canvas hidden></canvas>';
  d.querySelector(".tt").textContent=c.t;
  c.el=d;c.hd=d.querySelector(".hd");c.cv=d.querySelector("canvas");c.i=i;
  d.querySelector(".tt").onclick=()=>{const o=P.open.indexOf(c.t);o<0?P.open.push(c.t):P.open.splice(o,1);saveP();layoutCharts();reqDraw()};
  d.querySelector(".star").onclick=()=>{const o=P.fav.indexOf(c.t);o<0?P.fav.push(c.t):P.fav.splice(o,1);saveP();layoutCharts()};
});
function layoutCharts(){
  const cs=$("cs"),ord=CH.slice().sort((a,b)=>(P.fav.includes(b.t)-P.fav.includes(a.t))||a.i-b.i);
  ord.forEach(c=>{
    const op=P.open.includes(c.t);
    c.el.classList.toggle("open",op);c.cv.hidden=!op;c.el.hidden=!P.show[c.g];
    c.el.querySelector(".star").classList.toggle("on",P.fav.includes(c.t));
    cs.appendChild(c.el);
  });
}
function renderChips(){
  $("ch").innerHTML=GROUPS.map(([k,n])=>'<button class="chip'+(P.show[k]?' on':'')+'" data-k="'+k+'">'+n+'</button>').join("");
  layoutCharts();
}
$("ch").onclick=e=>{const b=e.target.closest("button");if(!b)return;const k=b.dataset.k;P.show[k]=!P.show[k];saveP();renderChips();reqDraw()};

// ---------- stato ----------
let live=[],buf=live,sr=10,fileMode=false,paused=false,offs=0,cur=null,dur=+(P.du||30),alt0=null,lastAbs=0,recOn=false,connected=false,prevFl=0,shocks=0,fmode=null,fcur=null,hw=-1,timeSent=false,manualDisc=false,lastFile=null;
let ext={wt3:new Array(9).fill(0),absAlt:NaN,qnh:P.qnh||1013.25,bat:[255,255,255,255],flags:0,ok:false,evCnt:0,sdMB:-1},last=null,lastFl=0,lastFl2=0,localEv=0;
const CTL=["au","tm","ca","wf","ls","ap","rn2","qs","qe","m0","m1"];
const setCtl=on=>{CTL.forEach(i=>$(i).disabled=!on);$("rec").disabled=!on;$("ev").disabled=true};
const fmt=s=>s>=3600?+(s/3600).toFixed(1)+" h":s>=60?+(s/60).toFixed(1)+" min":Math.round(s)+" s";
function pct(v){const T=[[3.3,0],[3.5,5],[3.7,20],[3.8,45],[3.9,65],[4.0,80],[4.1,92],[4.2,100]];if(v<=T[0][0])return 0;for(let i=1;i<T.length;i++)if(v<=T[i][0]){const a=T[i-1],b=T[i];return Math.round(a[1]+(b[1]-a[1])*(v-a[0])/(b[0]-a[0]))}return 100}

// ---------- avvisi ----------
["a1","a2","a3","a4","a5"].forEach(k=>{$(k).checked=P.al[k]!==false;$(k).onchange=()=>{P.al[k]=$(k).checked;saveP()}});
const shown=new Set();
function alertOn(key,text,red){
  if(shown.has(key))return;shown.add(key);
  const d=document.createElement("div");d.className="al"+(red?" red":"");d.dataset.k=key;
  d.innerHTML='<span></span><button>OK</button>';d.querySelector("span").textContent=text;
  d.querySelector("button").onclick=()=>{d.remove()};
  $("als").prepend(d);
  if(P.al.a5)BLE.vibrate(red?600:300);
}
function alertOff(key){shown.delete(key);const d=$("als").querySelector('[data-k="'+key+'"]');if(d)d.remove()}
let wtWas=[false,false,false],batWarned=[false,false,false,false],alertArmT=0;
function checkAlerts(fl){
  const conn=[!!(fl&128),!!(lastFl2&1),!!(ext.flags&1)],nm=["WT1","WT2","WT3"],armed=Date.now()>=alertArmT;   // nei primi 20 s i WT si stanno ancora collegando
  conn.forEach((c,i)=>{
    if(P.al.a1&&armed&&wtWas[i]&&!c)alertOn("wt"+i,nm[i]+" si è scollegato",true);
    if(c)alertOff("wt"+i);
    wtWas[i]=c;
  });
  if(ext.ok&&P.al.a2)ext.bat.forEach((b,i)=>{
    if(b===255)return;
    if(b<20&&!batWarned[i]){batWarned[i]=true;alertOn("bat"+i,"Batteria "+["Core","WT1","WT2","WT3"][i]+" al "+b+"%",false)}
    if(b>25){batWarned[i]=false;alertOff("bat"+i)}
  });
  if(P.al.a3){
    if(!(fl&4))alertOn("sd","microSD non rilevata nel sensore",true);else alertOff("sd");
    if(ext.sdMB>=0&&ext.sdMB<200&&(fl&4))alertOn("sdf","microSD quasi piena: "+ext.sdMB+" MB liberi",true);
  }
}

// ---------- grafici ----------
let drawPending=false;
function reqDraw(){if(drawPending||document.hidden)return;drawPending=true;requestAnimationFrame(()=>{drawPending=false;draw()})}
document.addEventListener("visibilitychange",()=>{if(!document.hidden){reqDraw();if(P.gps||recOn)keepAwake(true)}});   // Android rilascia il blocco schermo quando l'app va in secondo piano
function draw(){
  const dpr=window.devicePixelRatio||1,mut=getComputedStyle(document.documentElement).getPropertyValue("--mut");
  const N=Math.max(2,Math.round(dur*sr)),sp=Math.max(1,Math.floor(N/600)),end=buf.length-offs;
  const d=[];for(let i=end-1;i>=Math.max(0,end-N);i-=sp)d.unshift([i,buf[i]]);
  const ci=cur===null?end-1:Math.max(0,Math.min(end-1,Math.round(end-1-(1-cur)*(N-1))));
  const cr=buf[ci];
  const evs=[];for(let i=Math.max(0,end-N);i<end;i++)if(buf[i][46]>=2)evs.push(i);
  CH.forEach(c=>{
    if(c.el.hidden)return;
    const o=c.rel?(fileMode?0:(alt0||0)):0;
    if(cr)c.hd.innerHTML=c.s.map((k,j)=>'<span style="color:'+COL[c.s.length>1?j:2]+'">'+c.n[j]+' '+f(cr[k]-o,c.dp===undefined?2:c.dp)+'</span>').join("  ")+(cur!==null?" (cursore)":"");
    if(c.cv.hidden)return;
    const cv=c.cv,w=Math.round(cv.clientWidth*dpr),h=Math.round(cv.clientHeight*dpr);
    if(cv.width!==w||cv.height!==h){cv.width=w;cv.height=h}
    const x=cv.getContext("2d");x.clearRect(0,0,w,h);
    if(d.length<2)return;
    let lo=Infinity,hi=-Infinity;
    d.forEach(e=>c.s.forEach(k=>{const y=e[1][k]-o;if(isFinite(y)){lo=Math.min(lo,y);hi=Math.max(hi,y)}}));
    if(!isFinite(lo))return;
    if(hi-lo<1e-6){hi+=.5;lo-=.5}
    const pad=(hi-lo)*.1;lo-=pad;hi+=pad;
    const X=i=>w-(end-1-i)/(N-1)*w;
    x.strokeStyle="#7a5af8";x.lineWidth=2*dpr;evs.forEach(i=>{x.beginPath();x.moveTo(X(i),0);x.lineTo(X(i),h);x.stroke()});
    c.s.forEach((k,j)=>{
      x.strokeStyle=COL[c.s.length>1?j:2];x.lineWidth=2*dpr;x.beginPath();
      d.forEach((e,m)=>{const px=X(e[0]),py=h-(e[1][k]-o-lo)/(hi-lo)*h;m?x.lineTo(px,py):x.moveTo(px,py)});
      x.stroke();
    });
    if(cur!==null){x.strokeStyle=mut;x.lineWidth=dpr;x.setLineDash([4,4]);x.beginPath();x.moveTo(cur*w,0);x.lineTo(cur*w,h);x.stroke();x.setLineDash([])}
    x.fillStyle=mut;x.font=(11*dpr)+"px sans-serif";x.fillText(f(hi,2),4,12*dpr);x.fillText(f(lo,2),4,h-4);
    x.textAlign="center";x.fillText("−"+fmt(dur/2),w/2,h-4);x.textAlign="right";x.fillText(fileMode?"fine":"ora",w-4,h-4);x.textAlign="left";
  });
}

// ---------- stato del sensore ----------
function setMode(solo){$("m0").classList.toggle("on",!solo);$("m1").classList.toggle("on",!!solo);P.show.core=!solo;renderChips()}
function applyHw(h){hw=h;$("hw").textContent="Sensore: "+((HW[h]||HW[0]).name)}
let sdRef=null;
function sdLine(fl){
  if(!(fl&4)||ext.sdMB<0){$("sf").textContent="";return}
  const gb=ext.sdMB/1024,lg=fl&1,now=Date.now();
  let rate=0;   // MB al secondo
  if(lg){if(!sdRef)sdRef={t:now,mb:ext.sdMB};else if(now-sdRef.t>60000&&sdRef.mb>ext.sdMB)rate=(sdRef.mb-ext.sdMB)/((now-sdRef.t)/1000)}else sdRef=null;
  if(!rate)rate=(ext.flags&2)?0.009:(+$("rh").value*330)/1048576;   // stima: riga CSV di circa 330 byte
  $("sf").textContent="Liberi "+(gb>=1?gb.toFixed(1)+" GB":ext.sdMB+" MB")+" · circa "+fmt(ext.sdMB/rate)+" di registrazione"+(lg&&now-(sdRef?sdRef.t:now)<60000?" (stima)":"");
}
function status(fl,fl2){
  const sd=fl&4,lg=fl&1;
  $("sds").textContent=!sd?"microSD non rilevata":lg?"● In registrazione":"Ferma";
  $("sds").style.color=lg?"var(--ok)":"";
  const r=$("rec");r.textContent=lg?"■ Ferma registrazione":"● Avvia registrazione";r.classList.toggle("stop",!!lg);
  r.disabled=!connected||!sd;
  $("ev").disabled=!connected||!lg;
  if(ext.ok&&lg)$("evn").textContent="Eventi segnati in questa registrazione: "+ext.evCnt;
  $("au").checked=!!(fl&2);$("au").disabled=!connected||!sd;
  $("m0").disabled=$("m1").disabled=!connected||!!lg;
  const H=HW[hw]||HW[0];
  $("rt").textContent=H.rtc?((fl&16)?"Orologio RTC: impostato":"Orologio RTC: da impostare"):((fl&16)?"Ora: impostata":"Ora: da impostare");
  $("lb").hidden=!(fl&32);
  $("ls").disabled=!connected||!sd||!!lg||!!fmode;
  sdLine(fl);
}
function dots(fl,fl2){[connected,!!(fl&128),!!(fl2&1),!!(ext.flags&1)].forEach((on,i)=>$("d"+i).classList.toggle("on",on))}

// ---------- riepilogo ogni N minuti ----------
let sumT=null;
$("ri").value=String(P.ri||300);
function snapshot(){
  if(!last)return;
  const v=last;
  $("t").textContent=f(v[9],1);$("p").textContent=f(v[10],1);
  $("q").textContent=f(v[35]-(alt0??v[35]),1);
  const Q=quota(v);$("qa").textContent=isFinite(Q.q)?f(Q.q,0):"–";$("qsrc2").textContent=Q.src;
  $("qn").textContent=f(ext.qnh,1);
  const core=ext.ok&&ext.bat[0]!==255?ext.bat[0]:(v[15]>1?pct(v[15]):null);
  const bs=[core,...[1,2,3].map(i=>ext.ok&&ext.bat[i]!==255?ext.bat[i]:null)];
  bs.forEach((b,i)=>{$("b"+i).textContent=b===null?"–":b+"%";$("bx"+i).classList.toggle("low",b!==null&&b<20)});
  dots(lastFl,lastFl2);
  $("rt2").textContent="Aggiornato alle "+new Date().toLocaleTimeString();
}
function scheduleSnap(){clearInterval(sumT);sumT=setInterval(snapshot,(+$("ri").value)*1000)}
$("ri").onchange=()=>{P.ri=+$("ri").value;saveP();scheduleSnap()};
$("rn2").onclick=()=>{tx([14]);snapshot();setTimeout(snapshot,2500)};

// ---------- quota corretta: filtro di Kalman (quota, velocita' verticale, sfasamento del barometro) ----------
// barometro = h + b (sfasato da rotore/velocita'/porte), GPS = h (rumoroso, 1 Hz), accelerometro spinge h e v.
// Se il barometro salta e l'accelerometro no, il salto e' trattato come disturbo. Stessi parametri dello script analisi_volo.py.
function KF(){return{x:[0,0,0],P:[[25,0,0],[0,4,0],[0,0,400]],init:false,g:null,lastT:null,dist:false}}
const SB=0.35,SA=1.5,SBIAS=0.4,SG=8;
function kfAccV(k,a){             // accelerazione verticale (m/s2) proiettando sulla gravita' media degli ultimi 3 s
  if(!a.every(isFinite)||Math.hypot(...a)<0.2)return NaN;
  if(!k.g)k.g=a.slice();for(let i=0;i<3;i++)k.g[i]+=0.033*(a[i]-k.g[i]);
  const n=Math.hypot(...k.g);return ((a[0]*k.g[0]+a[1]*k.g[1]+a[2]*k.g[2])/n-n)*9.80665}
function kfStep(k,dt,baro,acc,gps,hasGps){
  const x=k.x,P=k.P;
  if(!k.init){if(!isFinite(baro))return;x[0]=isFinite(gps)?gps:baro;x[2]=baro-x[0];if(!hasGps)P[2][2]=1e-6;k.init=true;return}
  const a=isFinite(acc)?acc:0,sa=isFinite(acc)?SA:3;
  x[0]+=x[1]*dt+0.5*a*dt*dt;x[1]+=a*dt;
  // P = F P F' + Q
  const p00=P[0][0]+dt*(P[1][0]+P[0][1])+dt*dt*P[1][1],p01=P[0][1]+dt*P[1][1],p02=P[0][2]+dt*P[1][2],p11=P[1][1],p12=P[1][2],p22=P[2][2];
  const q=sa*sa;P[0][0]=p00+q*dt**4/4;P[0][1]=P[1][0]=p01+q*dt**3/2;P[0][2]=P[2][0]=p02;P[1][1]=p11+q*dt*dt;P[1][2]=P[2][1]=p12;P[2][2]=p22+(hasGps?SBIAS*SBIAS:1e-8)*dt;
  const upd=(H,z,R)=>{const PH=[0,1,2].map(i=>P[i][0]*H[0]+P[i][1]*H[1]+P[i][2]*H[2]);const S=H[0]*PH[0]+H[1]*PH[1]+H[2]*PH[2]+R;
    const y=z-(H[0]*x[0]+H[1]*x[1]+H[2]*x[2]);return {PH,S,y}};
  const apply=(H,u)=>{const K=u.PH.map(v=>v/u.S);for(let i=0;i<3;i++)x[i]+=K[i]*u.y;
    const HP=[0,1,2].map(j=>H[0]*P[0][j]+H[1]*P[1][j]+H[2]*P[2][j]);for(let i=0;i<3;i++)for(let j=0;j<3;j++)P[i][j]-=K[i]*HP[j]};
  k.dist=false;
  if(isFinite(baro)){const H=[1,0,1];let u=upd(H,baro,SB*SB);if(u.y*u.y>16*u.S){k.dist=true;u=upd(H,baro,(SB*30)**2)}apply(H,u)}
  if(isFinite(gps)){const H=[1,0,0],u=upd(H,gps,SG*SG);if(u.y*u.y<36*u.S)apply(H,u)}
}
let kfL=KF(),kfLastUtc=null;
function kfLive(v,ms){                 // dal vivo: solo in avanti
  const dt=kfL.lastT===null?0.1:Math.max(0.01,Math.min(1,(ms-kfL.lastT)/1000));kfL.lastT=ms;
  const src=Math.hypot(v[0],v[1],v[2])>0.2?0:17;
  const acc=kfAccV(kfL,[v[src],v[src+1],v[src+2]]);
  let gps=NaN;if(isFinite(v[49])&&v[53]!==kfLastUtc){gps=v[49];kfLastUtc=v[53]}
  kfStep(kfL,dt,v[35],acc,gps,isFinite(v[49]));
  v[54]=kfL.init?kfL.x[0]:NaN;v[55]=kfL.init&&isFinite(v[49])?kfL.x[2]:NaN;
}
function kfFile(rows,sr){              // sui file: avanti e poi indietro (smoother di Rauch-Tung-Striebel)
  const n=rows.length;if(n<10)return;
  const hasGps=rows.some(r=>isFinite(r[49]));const k=KF();const xs=[],Ps=[],xp=[],Pp=[],dts=[];let lastU=null;
  for(let i=0;i<n;i++){const r=rows[i],dt=1/sr;
    const src=Math.hypot(r[0],r[1],r[2])>0.2?0:17,acc=kfAccV(k,[r[src],r[src+1],r[src+2]]);
    let gps=NaN;if(isFinite(r[49])&&r[53]!==lastU){gps=r[49];lastU=r[53]}
    const baro=isFinite(r[10])?44330*(1-Math.pow(r[10]/1013.25,0.1903)):NaN;
    const was=k.init;
    if(was){const P=k.P,x=k.x,a=isFinite(acc)?acc:0,sa=isFinite(acc)?SA:3,q=sa*sa;   // predizione salvata per lo smoother
      const X=[x[0]+x[1]*dt+0.5*a*dt*dt,x[1]+a*dt,x[2]];
      const p00=P[0][0]+dt*(P[1][0]+P[0][1])+dt*dt*P[1][1],p01=P[0][1]+dt*P[1][1],p02=P[0][2]+dt*P[1][2];
      xp.push(X);Pp.push([[p00+q*dt**4/4,p01+q*dt**3/2,p02],[p01+q*dt**3/2,P[1][1]+q*dt*dt,P[1][2]],[p02,P[1][2],P[2][2]+(hasGps?SBIAS*SBIAS:1e-8)*dt]]);}
    else{xp.push(null);Pp.push(null)}
    kfStep(k,dt,baro,acc,gps,hasGps);dts.push(dt);
    xs.push(k.x.slice());Ps.push(k.P.map(r=>r.slice()));
  }
  const inv3=m=>{const[a,b,c]=m[0],[d,e,f]=m[1],[g,h,i]=m[2];const A=e*i-f*h,B=-(d*i-f*g),C=d*h-e*g,D=a*A+b*B+c*C;if(!D)return null;
    return [[A/D,-(b*i-c*h)/D,(b*f-c*e)/D],[B/D,(a*i-c*g)/D,-(a*f-c*d)/D],[C/D,-(a*h-b*g)/D,(a*e-b*d)/D]]};
  const mul=(A,B)=>A.map(r=>B[0].map((_,j)=>r[0]*B[0][j]+r[1]*B[1][j]+r[2]*B[2][j]));
  const xr=xs.map(x=>x.slice());
  for(let i=n-2;i>=0;i--){if(!Pp[i+1]||!xp[i+1])continue;const dt=dts[i+1],F=[[1,dt,0],[0,1,0],[0,0,1]];
    const Pi=inv3(Pp[i+1]);if(!Pi)continue;const FT=[[1,0,0],[dt,1,0],[0,0,1]];const C=mul(mul(Ps[i],FT),Pi);
    const d=[0,1,2].map(j=>xr[i+1][j]-xp[i+1][j]);for(let j=0;j<3;j++)xr[i][j]=xs[i][j]+C[j][0]*d[0]+C[j][1]*d[1]+C[j][2]*d[2];}
  rows.forEach((r,i)=>{r[54]=xr[i][0];r[55]=hasGps?xr[i][2]:NaN});
}

// ---------- quota unica: corretta (con GPS) oppure barometrica con il QNH ----------
function quota(v){const c=isFinite(v[54])&&isFinite(v[55]);return {q:c?v[54]:v[45],src:c?"(corretta)":"(barometrica)"}}
function showQuota(v){
  const Q=quota(v);$("qm").textContent=isFinite(Q.q)?f(Q.q,0):"–";$("qsrc").textContent=Q.src;
  const p=["relativa "+f(v[35]-(alt0??v[35]),1)+" m","baro "+f(v[45],0)+" m"];
  if(isFinite(v[49]))p.push("GPS "+f(v[49],0)+" m");
  if(isFinite(v[55]))p.push("sfasamento baro "+(v[55]>=0?"+":"")+f(v[55],1)+" m");
  $("qdet").textContent=p.join(" · ");
}

// ---------- variometro e G-metro ----------
const altH=[];let vsF=0,gMax=-Infinity,gMin=Infinity;
$("gsrc").value=String(P.gsrc||0);
$("gsrc").onchange=()=>{P.gsrc=+$("gsrc").value;saveP();gMax=-Infinity;gMin=Infinity};
$("gr").onclick=()=>{gMax=-Infinity;gMin=Infinity;$("gmx").textContent=$("gmn").textContent="–"};
function flight(v,ms){
  altH.push([ms,v[35]]);while(altH.length>12)altH.shift();
  if(altH.length>=11){const a=altH[0],b=altH[altH.length-1],dt=(b[0]-a[0])/1000;if(dt>0.3){const raw=(b[1]-a[1])/dt;vsF+=0.35*(raw-vsF)}}
  v[47]=vsF;
  const e=$("vs");e.textContent=(vsF>0.05?"+":"")+f(vsF,1);e.className="big"+(vsF>0.3?" up":vsF<-0.3?" dn":"");
  const k=+$("gsrc").value,g=Math.hypot(v[k],v[k+1],v[k+2]);
  if(isFinite(g)&&g>0.01){gMax=Math.max(gMax,g);gMin=Math.min(gMin,g);$("gn").textContent=f(g,2);$("gmx").textContent=f(gMax,2);$("gmn").textContent=f(gMin,2)}
}
// ---------- ricezione ----------
let asm=new Uint8Array(148),got=0,easm=new Uint8Array(57),egot=0;
function onPkt(d){
  const q=d.getUint8(0),u=new Uint8Array(d.buffer,d.byteOffset,d.byteLength);
  if(q===0x30&&d.byteLength>=149){       // pacchetto unico (firmware nuovo, MTU grande)
    if(d.byteLength>=205)onExt(new DataView(u.slice(149,205).buffer));
    onData(new DataView(u.slice(1,149).buffer));return;
  }
  if(q>=0x20&&q<0x23){        // pacchetto aggiuntivo in 3 blocchi: WT3, batterie, quota assoluta, eventi, SD
    if(q===0x20)egot=0;
    if((q-0x20)*19!==egot)return;
    for(let i=1;i<d.byteLength&&egot<57;i++)easm[egot++]=d.getUint8(i);
    if(q===0x22&&egot>=52)onExt(new DataView(easm.buffer.slice(0,egot)));
    return;
  }
  if(q===0)got=0;
  if(q*19!==got)return;
  for(let i=1;i<d.byteLength&&got<148;i++)asm[got++]=d.getUint8(i);
  if(got>=148)onData(new DataView(asm.buffer.slice(0,148)));
}
function onExt(d){
  for(let i=0;i<9;i++)ext.wt3[i]=d.getFloat32(i*4,true);
  ext.absAlt=d.getFloat32(36,true);ext.qnh=d.getFloat32(40,true);
  for(let i=0;i<4;i++)ext.bat[i]=d.getUint8(44+i);
  const fl=d.getUint8(48),solo=!!(fl&2);
  if(solo!==!!(ext.flags&2)||!ext.ok)setMode(solo);
  if(d.byteLength>=56){ext.evCnt=d.getUint8(50);ext.sdMB=d.getUint32(52,true)}
  const first=!ext.ok;ext.flags=fl;ext.ok=true;
  if(first)snapshot();
}
let firstData=true;
function onData(d){
  const v=[];for(let i=0;i<35;i++)v.push(d.getFloat32(4+i*4,true));
  const ms=d.getUint32(0,true),fl=d.getUint8(144),fl2=d.getUint8(145),h=d.getUint8(146);
  if(h!==hw)applyHw(h);
  if(!timeSent&&!(fl&16)){timeSent=true;sendTime()}
  const ab=44330*(1-Math.pow(v[10]/1013.25,0.1903));if(alt0===null)alt0=ab;lastAbs=ab;
  v.push(ab);v.push(...ext.wt3);v.push(isFinite(ext.absAlt)?ext.absAlt:44330*(1-Math.pow(v[10]/ext.qnh,0.1903)));
  v.push(localEv?2:((fl&8)?1:0));
  flight(v,ms);
  const gf=gpsFresh()?gfix:null;
  v[48]=gf?gf.gs*3.6:NaN;v[49]=gf?gf.alt:NaN;v[50]=gf?gf.lat:NaN;v[51]=gf?gf.lon:NaN;v[52]=gf?gf.trk:NaN;v[53]=gf?gf.utc:NaN;
  kfLive(v,ms);
  showQuota(v);
  $("qd").hidden=!kfL.dist;
  live.push(v);if(live.length>18000)live.shift();
  last=v;lastFl=fl;lastFl2=fl2;
  if(firstData){firstData=false;snapshot()}
  if(recOn)recPush([ms].concat(v.slice(0,35).map(x=>+x.toFixed(3)),v.slice(36,45).map(x=>+x.toFixed(3)),[+(ab-alt0).toFixed(2),+v[45].toFixed(1)],gf?[gf.lat.toFixed(7),gf.lon.toFixed(7),Math.round(gf.alt),(gf.gs*3.6).toFixed(1),gf.trk.toFixed(1),gf.utc]:["","","","","",""],[v[46]]).join(","));
  localEv=0;
  if((fl&8)&&!(prevFl&8)){shocks++;$("sh").textContent="⚠ Urti rilevati: "+shocks+" (tocca per azzerare)";$("sh").hidden=false}
  prevFl=fl;
  status(fl,fl2);dots(fl,fl2);checkAlerts(fl);
  if(!paused&&!fileMode)reqDraw();
}

// ---------- comandi ----------
const tx=a=>BLE.send(a).catch(e=>{st.textContent="Errore comando: "+(e.message||e)});
function sendTime(){const e=Math.floor(Date.now()/1000-new Date().getTimezoneOffset()*60);return tx([4,e&255,(e>>>8)&255,(e>>>16)&255,(e>>>24)&255])}
$("rec").onclick=()=>{tx([(lastFl&1)?0:1]);sdRef=null};
$("ev").onclick=()=>{tx([16]);localEv=1;if(P.al.a5)BLE.vibrate(80)};
$("au").onchange=e=>tx([e.target.checked?2:3]);
$("m0").onclick=()=>{tx([15,0]);setMode(false)};
$("m1").onclick=()=>{tx([15,1]);setMode(true)};
$("tm").onclick=()=>{sendTime();st.textContent="Ora inviata al sensore"};
$("wf").onclick=()=>tx([11]);
function sendQnh(q){const v=Math.round(q*10);tx([12,v&255,v>>8]);ext.qnh=q;P.qnh=q;saveP();$("qn").textContent=f(q,1)}
if(P.qnh)$("qi").value=P.qnh;
$("qs").onclick=()=>{const q=+$("qi").value;if(!(q>900&&q<1100)){st.textContent="QNH non valido (900–1100 hPa)";return}sendQnh(q)};
$("qe").onclick=()=>{sendQnh(1013.2);$("qi").value=""};
$("ap").onclick=()=>{const hz=+$("rh").value,g=Math.max(1,Math.min(25,+$("sg").value||3));tx([10,+$("rg").value,hz&255,hz>>8,Math.round(g*10)]);st.textContent="Parametri salvati: il sensore si riavvia, riconnettiti"};
$("sh").onclick=()=>{shocks=0;$("sh").hidden=true};

// ---------- calibrazione guidata ----------
let cal=null;
const calBox=(t,d,btn,prog)=>{$("cg").hidden=false;$("cgt").textContent=t;$("cgd").textContent=d;$("cgn").hidden=!btn;if(btn)$("cgn").textContent=btn;$("cgpw").hidden=!prog;$("ca").disabled=true};
function calEnd(msg){cal&&clearInterval(cal.t);cal=null;$("ca").disabled=!connected;if(msg){calBox("Fatto ✓",msg,null,false);$("cgx").textContent="Chiudi"}else $("cg").hidden=true}
function calProg(ms,next){const t0=Date.now();$("cgp").style.width="0";cal.t=setInterval(()=>{const p=Math.min(1,(Date.now()-t0)/ms);$("cgp").style.width=(p*100)+"%";if(p>=1&&!(lastFl&64)){clearInterval(cal.t);next()}},100)}
$("ca").onclick=()=>{
  const k=i=>$("k"+i).checked,mask=(k(2)?1:0)|(k(3)?2:0)|(k(4)?4:0),steps=[];
  if(k(0)||mask){const who=[k(0)?"il Core":null,k(2)?"WT1":null,k(3)?"WT2":null,k(4)?"WT3":null].filter(Boolean).join(", ");
    steps.push(()=>{calBox("1. Fermi e in piano","Appoggia "+who+" su un piano orizzontale e non toccarli. Poi premi Pronto.","Pronto",false);
      cal.go=()=>{if(k(0))tx([5]);if(mask)tx([13,mask]);calBox("Calibrazione in corso…","Non muovere i sensori.",null,true);calProg(2500,next)}})}
  if(k(1))steps.push(()=>{calBox((steps.length>1?"2":"1")+". Bussola del Core","Prendi in mano il Core, lontano da metalli e magneti. Premi Inizia e ruotalo lentamente in tutte le direzioni (come disegnare un 8) per 15 secondi.","Inizia",false);
      cal.go=()=>{tx([6]);calBox("Ruota il Core…","Continua a ruotarlo in tutte le direzioni finché la barra è piena.",null,true);calProg(15500,next)}});
  if(!steps.length){st.textContent="Scegli almeno un sensore da calibrare";return}
  let i=0;cal={t:null,go:null};$("cgx").textContent="Annulla";
  const next=()=>{if(!cal)return;if(i<steps.length)steps[i++]();else calEnd("Calibrazione salvata nei sensori."+(mask&3?" Il Nord dei WT viene riallineato.":""))};
  next();
};
$("cgn").onclick=()=>{if(cal&&cal.go){const g=cal.go;cal.go=null;g()}};
$("cgx").onclick=()=>calEnd(null);

// ---------- aprire un file CSV nei grafici ----------
const NAMES={ax:0,ay:1,az:2,gx:3,gy:4,gz:5,mx:6,my:7,mz:8,tempC:9,hPa:10,vibRMS:11,roll:12,pitch:13,yaw:14,batV:15,fHz:16,quotaRel_m:35,quotaAss_m:45,evento:46,gs_kmh:48,gpsAlt_m:49,lat:50,lon:51,trk_deg:52,gps_utc:53};
["ax","ay","az","gx","gy","gz","roll","pitch","yaw"].forEach((n,j)=>{NAMES["wt1_"+n]=17+j;NAMES["wt2_"+n]=26+j;NAMES["wt3_"+n]=36+j});
function openCsv(text,name){
  const lines=text.split(/\r?\n/).filter(Boolean);if(lines.length<3){st.textContent="File vuoto o non riconosciuto";return}
  const hd=lines[0].split(","),map=hd.map(h=>NAMES[h.trim()]),mi=hd.indexOf("ms");
  if(!map.some(x=>x!==undefined)){st.textContent="Colonne non riconosciute in "+name;return}
  const t0=mi>=0?+lines[1].split(",")[mi]:0,t1=mi>=0?+lines[lines.length-1].split(",")[mi]:lines.length*100;
  const step=Math.max(100,Math.ceil((t1-t0)/30000));   // al massimo 30000 punti
  const rows=[];let nextT=-Infinity,evMax=0,acc=null,dq=null;
  for(let i=1;i<lines.length;i++){
    const c=lines[i].split(","),t=mi>=0?+c[mi]:i*100;
    const ev=map.indexOf(46)>=0?+c[map.indexOf(46)]||0:0;evMax=Math.max(evMax,ev);
    if(t<nextT)continue;nextT=t+step;
    const v=new Array(56).fill(NaN);
    map.forEach((k,j)=>{if(k!==undefined)v[k]=parseFloat(c[j])});
    if(isNaN(v[35])&&isFinite(v[10]))v[35]=44330*(1-Math.pow(v[10]/1013.25,0.1903))-(dq??=44330*(1-Math.pow(v[10]/1013.25,0.1903)));
    v[46]=evMax;evMax=0;
    if(acc){const dt=(t-acc[0])/1000;v[47]=dt>0?(v[35]-acc[1])/dt:0}else v[47]=0;
    acc=[t,v[35]];rows.push(v);
  }
  kfFile(rows,1000/step);
  fileMode=true;buf=rows;fileName=name.replace(/\.[^.]*$/,"");$("xbar").hidden=!rows.some(r=>isFinite(r[50])&&isFinite(r[53]));sr=1000/step;dur=Math.max(5,rows.length/sr);offs=0;cur=null;paused=true;
  $("lv").hidden=false;$("fv").hidden=false;$("pa").disabled=true;
  $("fv").textContent="File: "+name+" · "+fmt((t1-t0)/1000)+" · "+rows.length+" punti. Le righe viola sono gli eventi segnati.";
  draw();$("cs").scrollIntoView({behavior:"smooth"});
}
$("of").onclick=()=>$("ofi").click();
$("ofi").onchange=e=>{const fi=e.target.files[0];if(!fi)return;const r=new FileReader();r.onload=()=>openCsv(String(r.result),fi.name);r.readAsText(fi);e.target.value=""};
$("lv").onclick=()=>{$("xbar").hidden=true;fileMode=false;buf=live;sr=10;dur=+$("du").value;offs=0;cur=null;paused=false;$("pa").textContent="Pausa";$("pa").disabled=false;$("lv").hidden=true;$("fv").hidden=true;draw()};
$("fg").onclick=()=>{if(lastFile)openCsv(lastFile.text,lastFile.name)};

// ---------- file dalla microSD ----------
let fbuf=new Uint8Array(65536),fn=0,fT0=0;
function fPush(d){const a=new Uint8Array(d.buffer,d.byteOffset,d.byteLength);if(fn+a.length>fbuf.length){const n=new Uint8Array(Math.max(fbuf.length*2,fn+a.length));n.set(fbuf.subarray(0,fn));fbuf=n}fbuf.set(a,fn);fn+=a.length}
function fileBusy(b){fmode=b;$("ls").disabled=!!b||!connected;$("fl").querySelectorAll("button").forEach(x=>x.disabled=!!b)}
$("ls").onclick=()=>{if(fmode)return;fileBusy("list");fn=0;fT0=Date.now();$("fl").textContent="Lettura…";tx([7])};
$("fl").onclick=e=>{const b=e.target.closest("button");if(!b||fmode)return;fcur={name:b.dataset.n,size:+b.dataset.z||1};fileBusy("file");fn=0;fT0=Date.now();$("fg").hidden=true;$("fp").textContent=fcur.name+": 0%";tx([8].concat([...fcur.name].map(c=>c.charCodeAt(0))))};
function onFile(d){
  if(d.byteLength===1&&d.getUint8(0)===4){endFile();return}
  fPush(d);
  if(fmode==="file"&&fcur){const s=(Date.now()-fT0)/1000;$("fp").textContent=fcur.name+": "+Math.min(100,Math.round(fn/fcur.size*100))+"%  ("+f(s>0?fn/1024/s:0,1)+" KB/s)"}
}
async function endFile(){
  const txt=new TextDecoder().decode(fbuf.subarray(0,fn));const m=fmode;fileBusy(null);
  if(m==="list"){
    const rows=txt.trim().split("\n").filter(Boolean).map(l=>l.split(","));
    $("fl").innerHTML=rows.length?rows.map(r=>'<div class="row"><span>'+esc(r[0])+' · '+Math.round(r[1]/1024)+' KB</span><button class="s sm" data-n="'+esc(r[0])+'" data-z="'+esc(r[1])+'">Scarica</button></div>').join(""):"Nessun file";
  }else if(m==="file"){
    lastFile={name:fcur.name,text:txt};$("fg").hidden=false;
    try{await BLE.share(fcur.name,txt);$("fp").textContent=fcur.name+": salvato"}catch(e){$("fp").textContent="Salvataggio non riuscito: "+(e.message||e)}
  }
}

// ---------- registrazione sul telefono (file scritto a pezzi) ----------
const SK="dl_sessions";
const loadS=()=>{try{return JSON.parse(localStorage.getItem(SK)||"[]")}catch(e){return[]}};
const saveS=a=>{try{localStorage.setItem(SK,JSON.stringify(a));return true}catch(e){return false}};
let recSess=null,recBuf=[],recN=0,recQ=Promise.resolve(),wake=null;
async function keepAwake(on){try{if(on&&"wakeLock" in navigator)wake=await navigator.wakeLock.request("screen");else if(!on&&wake){await wake.release();wake=null}}catch(e){}}
function recFlush(){if(!recBuf.length||!recSess)return recQ;const data=recBuf.join("\n")+"\n",p=recSess.path;recBuf=[];recQ=recQ.then(()=>BLE.fsAppend(p,data)).catch(e=>{$("rn").textContent="Errore salvataggio: "+(e.message||e)});return recQ}
function recPush(line){recBuf.push(line);recN++;if(recBuf.length>=100)recFlush();if(recN%10===0)$("rn").textContent=recN+" campioni"}
function renderS(){const a=loadS();$("ss").innerHTML=a.length?a.map(s=>'<div class="row"><span>'+esc(s.name)+'<br><small>'+s.n+' campioni</small></span><span><button class="s sm" data-a="g" data-i="'+s.id+'">Grafico</button> <button class="s sm" data-a="d" data-i="'+s.id+'">Scarica</button> <button class="s sm" data-a="x" data-i="'+s.id+'">Elimina</button></span></div>').join(""):'<div class="l">Nessuna sessione</div>'}
$("ss").onclick=async e=>{
  const b=e.target.closest("button");if(!b)return;
  const a=loadS(),s=a.find(x=>String(x.id)===b.dataset.i);if(!s)return;
  if(b.dataset.a==="x"){if(s.path)await BLE.fsDelete(s.path);saveS(a.filter(x=>x!==s));renderS();return}
  try{const csv=s.csv!==undefined?s.csv:await BLE.fsRead(s.path);
    if(b.dataset.a==="g")openCsv(csv,s.name);else await BLE.share(s.name.replace(/[^\w-]+/g,"_")+".csv",csv)}
  catch(err){$("rn").textContent="Lettura non riuscita: "+(err.message||err)}
};
$("rc").onclick=async()=>{
  $("rc").disabled=true;
  try{
    if(!recOn){
      const id=Date.now();recSess={id,path:"sessioni/"+id+".csv",name:$("nm").value.trim()||"Sessione "+new Date().toLocaleString()};
      recN=0;recBuf=[];await BLE.fsWrite(recSess.path,HDR+"\n");recOn=true;keepAwake(true);$("rn").textContent="0 campioni";
    }else{
      recOn=false;if(!P.gps)keepAwake(false);await recFlush();
      if(recN){const a=loadS();a.unshift({id:recSess.id,name:recSess.name,n:recN,path:recSess.path});saveS(a);$("rn").textContent=recN+" campioni salvati"}
      else await BLE.fsDelete(recSess.path);
      recSess=null;renderS();
    }
  }catch(e){$("rn").textContent="Errore: "+(e.message||e);recOn=false}
  $("rc").disabled=false;$("rc").textContent=recOn?"Ferma e salva":"Avvia";
};

// ---------- grafici: pausa, zoom, scorrimento, cursore ----------
function setPaused(p){paused=p;$("pa").textContent=p?"Riprendi":"Pausa";if(!p){offs=0;cur=null}draw()}
$("pa").onclick=()=>setPaused(!paused);
$("az").onclick=()=>{alt0=lastAbs;snapshot();draw()};
$("du").value=String(dur);
$("du").onchange=e=>{dur=+e.target.value;P.du=dur;saveP();draw()};
const ptrs=new Map();let pinch0=null,drag0=null,moved=false;
const dist=()=>{const [a,b]=[...ptrs.values()];return Math.hypot(a.clientX-b.clientX,a.clientY-b.clientY)};
$("cs").addEventListener("pointerdown",e=>{if(!e.target.matches("canvas"))return;ptrs.set(e.pointerId,e);moved=false;if(ptrs.size===2)pinch0={d:dist(),dur};drag0={x:e.clientX,offs}});
$("cs").addEventListener("pointermove",e=>{
  if(!ptrs.has(e.pointerId))return;ptrs.set(e.pointerId,e);
  const maxD=fileMode?Math.max(5,buf.length/sr):1800;
  if(ptrs.size===2&&pinch0){dur=Math.min(maxD,Math.max(5,pinch0.dur*pinch0.d/dist()));draw()}
  else if(ptrs.size===1&&drag0){const dx=e.clientX-drag0.x;if(Math.abs(dx)>8)moved=true;if(moved){if(!paused)setPaused(true);offs=Math.max(0,Math.min(buf.length-2,Math.round(drag0.offs+dx/e.target.clientWidth*dur*sr)));draw()}}
});
const up=e=>{if(ptrs.size===1&&!moved&&e.type==="pointerup"&&e.target.matches("canvas")){const r=e.target.getBoundingClientRect(),x=(e.clientX-r.left)/r.width;cur=(cur!==null&&Math.abs(cur-x)<.04)?null:x;draw()}ptrs.delete(e.pointerId);pinch0=null;drag0=null};
$("cs").addEventListener("pointerup",up);$("cs").addEventListener("pointercancel",up);

// ---------- GPS del telefono ----------
let gfix=null,gWatch=null,fileName="volo";
const gpsFresh=()=>gfix&&Date.now()-gfix.rx<5000;
const R2D=180/Math.PI,D2R=Math.PI/180;
function distBrg(a,b){const p1=a.lat*D2R,p2=b.lat*D2R,dl=(b.lon-a.lon)*D2R,dp=p2-p1;
  const h=Math.sin(dp/2)**2+Math.cos(p1)*Math.cos(p2)*Math.sin(dl/2)**2,d=2*6371000*Math.asin(Math.sqrt(h));
  const br=(Math.atan2(Math.sin(dl)*Math.cos(p2),Math.cos(p1)*Math.sin(p2)-Math.sin(p1)*Math.cos(p2)*Math.cos(dl))*R2D+360)%360;return [d,br]}
const card=b=>["N","NE","E","SE","S","SO","O","NO"][Math.round(b/45)%8];
$("gu").value=P.gu||"kmh";$("gu").onchange=()=>{P.gu=$("gu").value;saveP();gpsShow()};
function gpsShow(){
  const kt=$("gu").value==="kt";$("gsu").textContent=kt?"nodi":"km/h";
  if(!gfix)return;
  $("gs").textContent=f(gfix.gs*(kt?1.94384:3.6),0);
  $("trk").textContent=gfix.gs>1?f(gfix.trk,0):"–";
  $("galt").textContent=f(gfix.alt,0);$("gacc").textContent=f(gfix.acc,0);
  if(P.home){const [d,b]=distBrg(gfix,P.home);$("hd").textContent=(d>=1000?f(d/1000,1)+" km":f(d,0)+" m")+" · verso "+f(b,0)+"° ("+card(b)+")"}
  $("hset").disabled=$("qg").disabled=false;
}
function onFix(pos){
  const c=pos.coords;
  gfix={lat:c.latitude,lon:c.longitude,alt:c.altitude??NaN,acc:c.accuracy??NaN,gs:c.speed??0,trk:c.heading??NaN,utc:Math.floor((pos.timestamp||Date.now())/1000),rx:Date.now()};
  if(!isFinite(gfix.trk))gfix.trk=0;
  if(!P.home&&gfix.acc<50){P.home={lat:gfix.lat,lon:gfix.lon};saveP()}
  $("gst").textContent="Posizione ricevuta alle "+new Date().toLocaleTimeString()+(gfix.acc>30?" · segnale debole":"");
  gpsShow();
  if(connected){            // al sensore: 20 byte, vedi comando 18 nel firmware
    const b=new ArrayBuffer(20),d=new DataView(b);d.setUint8(0,18);
    d.setInt32(1,Math.round(gfix.lat*1e7),true);d.setInt32(5,Math.round(gfix.lon*1e7),true);
    d.setInt16(9,Math.max(-32000,Math.min(32000,Math.round(isFinite(gfix.alt)?gfix.alt:0))),true);
    d.setUint16(11,Math.min(65535,Math.round(Math.max(0,gfix.gs)*100)),true);d.setUint16(13,Math.round(((gfix.trk%360)+360)%360*100)%36000,true);
    d.setUint8(15,Math.min(255,Math.round(isFinite(gfix.acc)?gfix.acc:255)));d.setUint32(16,gfix.utc,true);
    tx([...new Uint8Array(b)]);
  }
}
async function gpsOn(on){
  P.gps=on;saveP();$("gpsOn").checked=on;
  if(on){$("gst").textContent="Ricerca del segnale GPS…";keepAwake(true);
    gWatch=BLE.gpsStart(onFix,e=>{$("gst").textContent="GPS: "+(e.message||e);});
    if(!(await gWatch)){$("gpsOn").checked=false;P.gps=false;saveP()}}
  else{BLE.gpsStop(gWatch);gWatch=null;if(!recOn)keepAwake(false);$("gst").textContent="Spento"}
}
$("gpsOn").onchange=()=>gpsOn($("gpsOn").checked);
$("hset").onclick=()=>{if(gfix){P.home={lat:gfix.lat,lon:gfix.lon};saveP();gpsShow()}};
$("qg").onclick=()=>{
  if(!gfix||!last||!isFinite(gfix.alt)){st.textContent="Serve la quota GPS e il sensore collegato";return}
  const q=last[10]/Math.pow(1-gfix.alt/44330,5.255);
  $("qi").value=q.toFixed(1);st.textContent="QNH proposto "+q.toFixed(1)+" hPa (precisione GPS ± "+f(gfix.acc,0)+" m): controlla e premi Imposta";
  $("qi").scrollIntoView({behavior:"smooth",block:"center"});
};
if(P.gps)setTimeout(()=>gpsOn(true),300);

// ---------- esportazione GPX (dal file aperto nei grafici) ----------
function trackRows(){const out=[];let lastU=-1;for(const r of buf){if(isFinite(r[50])&&isFinite(r[51])&&isFinite(r[53])&&r[53]!==lastU){lastU=r[53];out.push(r)}}return out}
$("xg").onclick=()=>{
  const t=trackRows();if(!t.length){st.textContent="Nessuna posizione GPS nel file";return}
  const pts=t.map(r=>'<trkpt lat="'+r[50].toFixed(7)+'" lon="'+r[51].toFixed(7)+'">'+(isFinite(r[49])?'<ele>'+r[49].toFixed(0)+'</ele>':'')+'<time>'+new Date(r[53]*1000).toISOString().replace(".000","")+'</time></trkpt>').join("\n");
  BLE.share(fileName+".gpx",'<?xml version="1.0" encoding="UTF-8"?>\n<gpx version="1.1" creator="Datalogger9" xmlns="http://www.topografix.com/GPX/1/1">\n<trk><name>'+esc(fileName)+'</name><trkseg>\n'+pts+'\n</trkseg></trk>\n</gpx>\n').catch(e=>st.textContent="Esportazione non riuscita: "+(e.message||e));
};
// ---------- connessione (manuale; "Riconnetti" senza finestra di scelta) ----------
function showRcn(){const l=P.last;$("rcn").hidden=connected||!l;if(l)$("rcn").textContent="Riconnetti a "+l.name}
async function doConnect(id){
  try{
    st.textContent=id?"Riconnessione…":"Ricerca…";st.style.color="";
    $("b").disabled=$("rcn").disabled=true;
    const r=await BLE.connect(onPkt,onFile,onDisc,id);
    if(!id||!P.last)P.last={id:r.id,name:r.name};else P.last.id=r.id;saveP();
    connected=true;manualDisc=false;alt0=null;kfL=KF();kfLastUtc=null;got=0;egot=0;timeSent=false;firstData=true;ext.ok=false;altH.length=0;
    wtWas=[false,false,false];alertArmT=Date.now()+20000;alertOff("ble");
    setCtl(true);scheduleSnap();
    tx([17,1]);                         // chiede il pacchetto unico, se il telefono ha l'MTU grande
    if(P.qnh&&Math.abs(P.qnh-1013.25)>0.05)setTimeout(()=>sendQnh(P.qnh),800);
    st.textContent="Connesso a "+(P.last?P.last.name:r.name);st.style.color="var(--ok)";$("b").textContent="Disconnetti";
  }catch(err){st.textContent=(id?"Riconnessione non riuscita: ":"Errore: ")+(err.message||err)+(id?". Il sensore è acceso e vicino?":"")}
  $("b").disabled=$("rcn").disabled=false;showRcn();
}
$("b").onclick=async()=>{if(connected){manualDisc=true;await BLE.disconnect();onDisc();return}doConnect(null)};
$("rcn").onclick=()=>{if(P.last)doConnect(P.last.id)};
function onDisc(){
  if(!connected)return;
  connected=false;setCtl(false);clearInterval(sumT);
  if(cal)calEnd(null);
  if(fmode){fileBusy(null);$("fp").textContent="Trasferimento interrotto"}
  st.textContent=manualDisc?"Disconnesso":"Connessione persa: la microSD continua a registrare";st.style.color=manualDisc?"":"var(--bad)";
  $("b").textContent="Connetti al sensore";
  if(!manualDisc&&P.al.a4)alertOn("ble","Bluetooth del sensore perso. Premi “Riconnetti”.",true);
  dots(0,0);showRcn();
}
window.addEventListener("resize",reqDraw);
setCtl(false);renderChips();renderS();showRcn();
