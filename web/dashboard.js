"use strict";
const $ = id => document.getElementById(id);

let snapshot = {}, historyRows = [];
let activeTab = "watchlist";
let sqFilter = "ALL";
let setupFilter = "ALL";
let searchQ = "";
let sortKey = "default";
let sortDir = 1;

const WL_COLS = [
  {k:"symbol", label:"Coin", sticky:true},
  {k:"setup", label:"Setup"},
  {k:"price", label:"Price"},
  {k:"peak", label:"Peak"},
  {k:"day_gain", label:"Day %"},
  {k:"from_peak", label:"Peak %"},
  {k:"vol_x", label:"Vol x"},
  {k:"rsi_1h", label:"RSI 1H"},
  {k:"rsi_4h", label:"RSI 4H"},
  {k:"rsi_1d", label:"RSI 1D"},
  {k:"rsi_1w", label:"RSI 1W"},
  {k:"mfi_1d", label:"MFI 1D"},
  {k:"mfi_1w", label:"MFI 1W"},
  {k:"oi_usd", label:"OI"},
  {k:"mcap", label:"MCap"},
  {k:"fdv", label:"FDV"},
  {k:"spot_vol", label:"Spot Vol"},
  {k:"fut_vol", label:"Fut Vol"},
  {k:"oi_mcap", label:"OI/MCap"},
  {k:"supply", label:"Supply"},
  {k:"funding_rate", label:"Fund %"},
  {k:"prem_pct", label:"Prem %"},
  {k:"top10_pct", label:"Top10 %"},
  {k:"source", label:"Source"},
  {k:"age", label:"Age"},
];

function fmtUsd(v){
  if(v==null||!Number.isFinite(Number(v))) return "—";
  const n=Number(v);
  if(n>=1e9) return "$"+(n/1e9).toFixed(2)+"B";
  if(n>=1e6) return "$"+(n/1e6).toFixed(1)+"M";
  if(n>=1e3) return "$"+(n/1e3).toFixed(0)+"K";
  return "$"+n.toFixed(0);
}
function fmtPrice(v){
  if(v==null||!Number.isFinite(Number(v))) return "—";
  const n=Number(v);
  if(n===0) return "0";
  if(Math.abs(n)<0.0001) return n.toFixed(7);
  if(Math.abs(n)<0.01) return n.toFixed(6);
  if(Math.abs(n)<10) return n.toFixed(4);
  return n.toLocaleString("en-US",{maximumFractionDigits:2});
}
function fmtPct(v,d=1){
  if(v==null||!Number.isFinite(Number(v))) return "—";
  const p=Number(v)*100;
  return (p>0?"+":"")+p.toFixed(d)+"%";
}
function fmtRate(v,chg){
  const b=fmtUsd(v);
  if(b==="—") return "—";
  if(chg==null||!Number.isFinite(Number(chg))) return b;
  const p=Number(chg)*100;
  return b+" ("+(p>0?"+":"")+p.toFixed(1)+"%)";
}
function fmtSupply(c,m){
  const fn=x=>{
    if(x==null||!Number.isFinite(Number(x))) return null;
    const v=Number(x);
    if(v>=1e12) return (v/1e12).toFixed(1)+"T";
    if(v>=1e9) return v<10e9?(v/1e9).toFixed(2)+"B":(v/1e9).toFixed(1)+"B";
    if(v>=1e6) return (v/1e6).toFixed(1)+"M";
    if(v>=1e3) return (v/1e3).toFixed(0)+"K";
    return v.toFixed(0);
  };
  const a=fn(c),b=fn(m);
  return a&&b ? a+"/"+b : (a||b||"—");
}
function fmtAge(iso){
  if(!iso) return "—";
  const s=Math.max(0,Math.floor((Date.now()-new Date(iso).getTime())/1000));
  if(!Number.isFinite(s)) return "—";
  if(s<3600) return Math.max(1,Math.floor(s/60))+"m";
  if(s<86400) return Math.floor(s/3600)+"h";
  return Math.floor(s/86400)+"d";
}
function whenIst(iso){
  if(!iso) return "—";
  try{ return new Date(iso).toLocaleString("en-IN",{timeZone:"Asia/Kolkata",day:"2-digit",month:"short",hour:"2-digit",minute:"2-digit",hour12:false})+" IST"; }
  catch{ return iso; }
}
function setupInfo(m){
  const r1h=m?.["1h"]?.rsi, r4h=m?.["4h"]?.rsi, r1d=m?.["1d"]?.rsi, r1w=m?.["1w"]?.rsi;
  const macroHot=(r1d!=null&&r1d>=70)||(r1w!=null&&r1w>=70);
  const shortCool=(r1h!=null&&r1h<70)||(r4h!=null&&r4h<70);
  const localHot=(r1h!=null&&r1h>=70)||(r4h!=null&&r4h>=70);
  if(macroHot&&shortCool) return {tag:"SHORT WATCH",pri:0,cls:"t-red"};
  if(macroHot) return {tag:"PEAK HEAT",pri:1,cls:"t-amb"};
  if(localHot) return {tag:"LOCAL HEAT",pri:2,cls:"t-amb"};
  return {tag:"COOLED",pri:3,cls:"t-cool"};
}
function rsiArrow(m){
  if(!m||m.rsi==null) return {txt:"—",val:null};
  const v=Number(m.rsi), p=m.previous_rsi;
  let a="";
  if(p!=null){ if(v-p>=0.3) a=" ↑"; else if(v-p<=-0.3) a=" ↓"; }
  return {txt:v.toFixed(1)+a,val:v};
}
function heatCls(v){
  if(v==null) return "c-muted";
  if(v>=80) return "t-red";
  if(v>=70) return "t-amb";
  if(v<40) return "t-grn";
  return "";
}
function pctCls(v){
  if(v==null) return "c-muted";
  if(v>0.0001) return "c-grn";
  if(v<-0.0001) return "c-red";
  return "";
}
function el(tag,cls,txt){
  const e=document.createElement(tag);
  if(cls) e.className=cls;
  if(txt!=null) e.textContent=txt;
  return e;
}

function enrichCoins(){
  const ocMap = snapshot.onchain?.coins || {};
  return (snapshot.coins || []).map(c => {
    const m = c.metrics || {};
    const s = setupInfo(m);
    const t10 = c.top10_pct != null ? c.top10_pct : ocMap[c.symbol]?.top10_pct;
    const r1h = rsiArrow(m["1h"]), r4h = rsiArrow(m["4h"]);
    const volX = m["1h"]?.vol_ratio ?? m["4h"]?.vol_ratio ?? null;
    const macroMax = Math.max(m["1d"]?.rsi ?? -1, m["1w"]?.rsi ?? -1);
    const localMax = Math.max(m["1h"]?.rsi ?? -1, m["4h"]?.rsi ?? -1);
    return {
      ...c,
      _setup: s.tag, _pri: s.pri, _setupCls: s.cls,
      _macroMax: macroMax, _localMax: localMax,
      _r1h: r1h, _r4h: r4h,
      rsi_1h: r1h.val, rsi_4h: r4h.val,
      rsi_1d: m["1d"]?.rsi ?? null, rsi_1w: m["1w"]?.rsi ?? null,
      mfi_1d: m["1d"]?.mfi ?? null, mfi_1w: m["1w"]?.mfi ?? null,
      vol_x: volX, top10_pct: t10 ?? null,
      source: (c.exchange||"?")+" "+(String(c.market||"").toLowerCase()==="futures"?"Fut":"Spot"),
      supply: fmtSupply(c.circ_supply, c.max_supply),
      age: fmtAge(c.entered_at),
    };
  });
}

function sortCoins(list){
  if(sortKey==="default"){
    return list.sort((a,b)=>a._pri-b._pri || b._macroMax-a._macroMax || b._localMax-a._localMax || a.symbol.localeCompare(b.symbol));
  }
  return list.sort((a,b)=>{
    const va=a[sortKey], vb=b[sortKey];
    if(va==null && vb==null) return 0;
    if(va==null) return 1;
    if(vb==null) return -1;
    if(typeof va==="string") return va.localeCompare(vb)*sortDir;
    return (Number(va)-Number(vb))*sortDir;
  });
}

function buildWatchlistHead(){
  const tr=$("wl-head"); tr.replaceChildren();
  for(const col of WL_COLS){
    const th=el("th", (col.sticky?"sticky-1 ":"")+(sortKey===col.k?"sorted":""), col.label+(sortKey===col.k?(sortDir>0?" ▲":" ▼"):""));
    th.onclick=()=>{
      if(sortKey===col.k) sortDir=-sortDir; else { sortKey=col.k; sortDir=(col.k==="symbol"||col.k==="source")?1:-1; }
      buildWatchlistHead(); renderWatchlist();
    };
    tr.append(th);
  }
}

function openChart(sym){
  $("coin").value=sym;
  switchTab("chart");
  loadHistory();
}

function renderWatchlist(){
  const all = enrichCoins();
  const swN = all.filter(c=>c._setup==="SHORT WATCH").length;
  const heatN = all.filter(c=>c._setup==="PEAK HEAT"||c._setup==="LOCAL HEAT").length;
  $("kpi-sw").textContent = swN;
  $("kpi-heat").textContent = heatN + " / " + all.length;
  $("cnt-wl").textContent = all.length;

  let filtered = all.filter(c=>{
    if(setupFilter!=="ALL" && c._setup!==setupFilter) return false;
    if(searchQ && !c.symbol.toLowerCase().includes(searchQ)) return false;
    return true;
  });
  filtered = sortCoins(filtered);

  // Desktop table
  const tbody=$("wl-body"); tbody.replaceChildren();
  $("wl-empty").classList.toggle("hidden", filtered.length>0);
  for(const c of filtered){
    const tr=document.createElement("tr");
    tr.onclick=()=>openChart(c.symbol);

    const tdSym=el("td","sticky-1 sym",c.symbol);
    const tdSet=el("td"); tdSet.append(el("span","tag "+c._setupCls,c._setup));
    const tdP=el("td","num",fmtPrice(c.price));
    const tdPk=el("td","num c-muted",fmtPrice(c.peak));
    const tdDay=el("td","num "+pctCls(c.day_gain),fmtPct(c.day_gain));
    const tdPkP=el("td","num "+pctCls(c.from_peak),fmtPct(c.from_peak));
    const tdVx=el("td","num",c.vol_x!=null?Number(c.vol_x).toFixed(1)+"x":"—");

    const mkHeat=(txt,val)=>{ const td=el("td","num"); const cls=heatCls(val); if(cls&&cls.startsWith("t-")) td.append(el("span","tag "+cls,txt)); else { td.textContent=txt; if(cls) td.classList.add(cls); } return td; };
    const td1h=mkHeat(c._r1h.txt, c._r1h.val);
    const td4h=mkHeat(c._r4h.txt, c._r4h.val);
    const td1d=mkHeat(c.rsi_1d!=null?c.rsi_1d.toFixed(1):"—", c.rsi_1d);
    const td1w=mkHeat(c.rsi_1w!=null?c.rsi_1w.toFixed(1):"—", c.rsi_1w);
    const tdM1d=mkHeat(c.mfi_1d!=null?c.mfi_1d.toFixed(1):"—", c.mfi_1d);
    const tdM1w=mkHeat(c.mfi_1w!=null?c.mfi_1w.toFixed(1):"—", c.mfi_1w);

    const rateCls=chg=>chg==null?"":(chg>=0.02?"c-grn":(chg<=-0.02?"c-red":""));
    const tdOi=el("td","num "+rateCls(c.oi_chg),fmtRate(c.oi_usd,c.oi_chg));
    const tdMc=el("td","num",fmtUsd(c.mcap));
    const tdFdv=el("td","num c-muted",fmtUsd(c.fdv));
    const tdSv=el("td","num "+rateCls(c.spot_vol_chg),fmtRate(c.spot_vol,c.spot_vol_chg));
    const tdFv=el("td","num "+rateCls(c.fut_vol_chg),fmtRate(c.fut_vol,c.fut_vol_chg));
    const tdOm=el("td","num "+(c.oi_mcap>=0.5?"c-red":(c.oi_mcap>=0.25?"c-amb":"")), c.oi_mcap!=null?(c.oi_mcap*100).toFixed(1)+"%":"—");
    const tdSup=el("td","num c-muted",c.supply);

    const fCls=c.funding_rate==null?"c-muted":(c.funding_rate<=-0.0003?"c-red":(c.funding_rate>=0.0003?"c-amb":""));
    const tdFund=el("td","num "+fCls,fmtPct(c.funding_rate,3));
    const pCls=c.prem_pct==null?"c-muted":(c.prem_pct<=-0.003?"c-red":(c.prem_pct>=0.003?"c-amb":""));
    const tdPrem=el("td","num "+pCls,fmtPct(c.prem_pct,2));

    const tdT10=el("td","num");
    if(c.top10_pct!=null){
      const p=c.top10_pct*100;
      const cls=p>=70?"t-red":(p>=50?"t-amb":(p<30?"t-grn":"t-cool"));
      tdT10.append(el("span","tag "+cls,(p>=70?"⚠ ":"")+p.toFixed(0)+"%"));
    } else tdT10.textContent="—";

    const tdSrc=el("td","c-muted",c.source);
    const tdAge=el("td","num c-muted",c.age);

    tr.append(tdSym,tdSet,tdP,tdPk,tdDay,tdPkP,tdVx,td1h,td4h,td1d,td1w,tdM1d,tdM1w,tdOi,tdMc,tdFdv,tdSv,tdFv,tdOm,tdSup,tdFund,tdPrem,tdT10,tdSrc,tdAge);
    tbody.append(tr);
  }

  // Mobile cards
  const mc=$("wl-mobile"); mc.replaceChildren();
  if(!filtered.length){ mc.append(el("div","empty","No matching coins in watchlist.")); return; }
  for(const c of filtered){
    const card=el("div","mcard");
    const top=el("div","mcard-top");
    const left=el("div","mcard-left");
    left.append(el("span","mcard-sym",c.symbol), el("span","tag "+c._setupCls,c._setup));
    if(c.top10_pct!=null && c.top10_pct>=0.70){
      left.append(el("span","tag t-red","⚠ "+(c.top10_pct*100).toFixed(0)+"%"));
    }
    const right=el("div","mcard-right");
    right.append(el("div","mcard-price num","$"+fmtPrice(c.price)), el("div","num "+pctCls(c.day_gain),fmtPct(c.day_gain)));
    top.append(left,right);
    top.onclick=()=>card.classList.toggle("open");

    const rsis=el("div","mcard-rsi");
    for(const [lbl,txt,val] of [["1H",c._r1h.txt,c._r1h.val],["4H",c._r4h.txt,c._r4h.val],["1D",c.rsi_1d!=null?c.rsi_1d.toFixed(1):"—",c.rsi_1d],["1W",c.rsi_1w!=null?c.rsi_1w.toFixed(1):"—",c.rsi_1w]]){
      const box=el("div","rsi-box");
      const vcls=val==null?"c-muted":(val>=80?"c-red":(val>=70?"c-amb":(val<40?"c-grn":"")));
      box.append(el("span","tf","RSI "+lbl), el("span","rv num "+vcls,txt));
      rsis.append(box);
    }

    const meta=el("div","mcard-meta");
    meta.append(
      el("span","num","OI: "+fmtRate(c.oi_usd,c.oi_chg)),
      el("span","num","MCap: "+fmtUsd(c.mcap)),
      el("span","num","Tap for more ▾")
    );
    meta.onclick=()=>card.classList.toggle("open");

    const det=el("div","mcard-details");
    const kvs=[
      ["Peak / Off Peak", fmtPrice(c.peak)+" ("+fmtPct(c.from_peak)+")"],
      ["MFI 1D / 1W", (c.mfi_1d!=null?c.mfi_1d.toFixed(1):"—")+" / "+(c.mfi_1w!=null?c.mfi_1w.toFixed(1):"—")],
      ["Spot Vol", fmtRate(c.spot_vol,c.spot_vol_chg)],
      ["Fut Vol", fmtRate(c.fut_vol,c.fut_vol_chg)],
      ["FDV / OI-MCap", fmtUsd(c.fdv)+" · "+(c.oi_mcap!=null?(c.oi_mcap*100).toFixed(1)+"%":"—")],
      ["Fund / Prem", fmtPct(c.funding_rate,3)+" · "+fmtPct(c.prem_pct,2)],
      ["Supply", c.supply],
      ["Top10 / Src", (c.top10_pct!=null?(c.top10_pct*100).toFixed(0)+"%":"—")+" · "+c.source+" ("+c.age+")"],
    ];
    for(const [k,v] of kvs){
      const kv=el("div","kv"); kv.append(el("span",null,k), el("strong","num",v)); det.append(kv);
    }
    const foot=el("div","mcard-foot");
    const cbtn=el("button","btn btn-accent","View 7D Chart →");
    cbtn.onclick=e=>{ e.stopPropagation(); openChart(c.symbol); };
    foot.append(cbtn); det.append(foot);

    card.append(top,rsis,meta,det);
    mc.append(card);
  }
}

function renderGainers(){
  const raw = snapshot.gainers || [];
  const byCoin = {};
  for(const g of raw){
    if(!g.coin) continue;
    if(!byCoin[g.coin]) byCoin[g.coin]={...g, exs:new Set()};
    if(g.exchange) byCoin[g.coin].exs.add(g.exchange);
    if((g.day_gain??-99)>(byCoin[g.coin].day_gain??-99)) byCoin[g.coin].day_gain=g.day_gain;
  }
  const list = Object.values(byCoin).filter(g=>!searchQ||g.coin.toLowerCase().includes(searchQ)).sort((a,b)=>(b.day_gain??-99)-(a.day_gain??-99));
  $("cnt-tg").textContent = Object.keys(byCoin).length;

  const tb=$("tg-body"); tb.replaceChildren();
  $("tg-empty").classList.toggle("hidden", list.length>0);
  const mc=$("tg-mobile"); mc.replaceChildren();

  list.forEach((g,i)=>{
    const m=g.metrics||{};
    const r1h=rsiArrow(m["1h"]), r4h=rsiArrow(m["4h"]);
    const vx=m["1h"]?.vol_ratio??m["4h"]?.vol_ratio??null;
    const src=(g.exchange||"?")+" "+(g.market==="futures"?"Fut":"Spot");
    const tr=document.createElement("tr");
    tr.append(
      el("td","sticky-1 sym",(i+1)+". "+g.coin),
      el("td","c-muted",src),
      el("td","num",fmtPrice(g.price)),
      el("td","num "+pctCls(g.day_gain),fmtPct(g.day_gain)),
      el("td","num",fmtUsd(g.turnover)),
      el("td","num",fmtUsd(g.oi_usd)),
      el("td","num",fmtPct(g.funding_rate,3)),
      el("td","num",fmtPct(g.prem_pct,2)),
      el("td","num",vx!=null?Number(vx).toFixed(1)+"x":"—"),
      el("td","num",r1h.txt),
      el("td","num",r4h.txt),
      el("td","num",m["1d"]?.rsi!=null?m["1d"].rsi.toFixed(1):"—"),
      el("td","num",m["1w"]?.rsi!=null?m["1w"].rsi.toFixed(1):"—"),
      el("td","num",m["1d"]?.mfi!=null?m["1d"].mfi.toFixed(1):"—"),
      el("td","c-muted",[...g.exs].sort().join(", "))
    );
    tb.append(tr);

    const card=el("div","mcard");
    const top=el("div","mcard-top");
    top.append(el("div","mcard-left",null), el("div","mcard-right",null));
    top.firstChild.append(el("span","mcard-sym","#"+(i+1)+" "+g.coin), el("span","tag t-cool",src));
    top.lastChild.append(el("div","mcard-price num","$"+fmtPrice(g.price)), el("div","num "+pctCls(g.day_gain),fmtPct(g.day_gain)));
    const meta=el("div","mcard-meta");
    meta.append(el("span","num","Vol: "+fmtUsd(g.turnover)), el("span","num","OI: "+fmtUsd(g.oi_usd)), el("span","num","1D RSI: "+(m["1d"]?.rsi!=null?m["1d"].rsi.toFixed(1):"—")));
    card.append(top,meta);
    mc.append(card);
  });
}

function renderMacro(){
  const s = snapshot.sources || {};
  const btc = s["BTC regime"] || {};
  if(btc.price!=null){
    $("kpi-btc").textContent = "$"+Number(btc.price).toLocaleString("en-US",{maximumFractionDigits:0});
    const g = btc.day_gain;
    const tag = g==null?"":(g>=0.015?"BULLISH":(g<=-0.015?"DUMP":"NEUTRAL"));
    $("kpi-btc-sub").textContent = g!=null ? fmtPct(g)+" "+tag : "Live spot/fut";
    $("kpi-btc-sub").className = "kpi-sub num "+pctCls(g);
  }
  const fng = s["Fear & Greed"];
  if(fng && fng.value!=null){
    $("kpi-fng").textContent = fng.value;
    $("kpi-fng-sub").textContent = fng.label || "Index";
    $("kpi-fng").className = "kpi-val num "+(fng.value<=25?"c-red":(fng.value>=75?"c-grn":"c-amb"));
  }
  const mac = snapshot.onchain?.macro || {};
  const parts = [];
  if(mac.stable_mcap) parts.push("Stables "+fmtUsd(mac.stable_mcap));
  if(mac.btc_fee_sat!=null) parts.push("BTC "+mac.btc_fee_sat+" sat/vB");
  $("kpi-macro").textContent = parts.length ? parts.join(" · ") : "Live 6-exchange feed";
}

async function api(path){
  const r = await fetch(path,{credentials:"same-origin",cache:"no-store"});
  if(r.status===401){ location.href="/login"; throw Error("Session expired"); }
  if(!r.ok) throw Error("Server error ("+r.status+")");
  return r.json();
}

function flatten(v,p=""){
  if(v && typeof v==="object" && !Array.isArray(v)) return Object.entries(v).flatMap(([k,x])=>flatten(x,p?p+" / "+k:k));
  return [p+": "+(Array.isArray(v)?v.join(", "):v??"—")];
}

async function refresh(){
  try{
    snapshot = await api("/api/watchlist");
    const st = snapshot.status || "WAITING";
    $("status").textContent = st;
    $("sdot").className = "dot"+(st==="COMPLETE"?"":(st==="FAILED"?" err":" warn"));
    $("asof").textContent = "Updated "+whenIst(snapshot.scan_finished_at || snapshot.scheduled_ist);

    const sel=$("coin"), prev=sel.value || (snapshot.coins||[])[0]?.symbol || "";
    sel.replaceChildren();
    for(const c of (snapshot.coins||[])) sel.add(new Option(c.symbol, c.symbol));
    if(prev) sel.value=prev;

    renderMacro();
    buildWatchlistHead();
    renderWatchlist();
    renderGainers();

    // Sources & Health
    const srcEl=$("sources"); srcEl.replaceChildren();
    for(const [k,v] of Object.entries(snapshot.sources||{})){
      const card=el("div","hcard");
      card.append(el("strong",null,k), el("span",null,typeof v==="object"?flatten(v).join("; "):String(v)));
      srcEl.append(card);
    }
    try{
      const h = await api("/api/health");
      const age = h.scanner?.epoch ? Math.round(Date.now()/1000 - h.scanner.epoch) : null;
      $("health-line").textContent = "Scanner: "+(age==null?"—":age+"s ago")+" · Telegram: "+(h.telegram||"—")+" · Delivered: "+(h.daily_health?h.daily_health.delivered+"/48":"—");
    }catch{}
    $("err").textContent="";
    if(activeTab==="chart" && sel.value) await loadHistory();
  }catch(e){
    $("err").textContent = e.message;
  }
}

async function loadHistory(){
  try{
    const sym=$("coin").value;
    historyRows = sym ? await api("/api/history?coin="+encodeURIComponent(sym)) : [];
    drawChart();
  }catch(e){ $("err").textContent=e.message; }
}

function drawChart(){
  const canvas=$("chart"), rect=canvas.getBoundingClientRect();
  if(!rect.width) return;
  const dpr=window.devicePixelRatio||1;
  canvas.width=rect.width*dpr; canvas.height=rect.height*dpr;
  const ctx=canvas.getContext("2d"); ctx.scale(dpr,dpr);
  const w=rect.width, h=rect.height; ctx.clearRect(0,0,w,h);
  const series=$("series").value;
  const rows=historyRows.map(r=>({...r,v:series==="price"?r.price:r.metrics?.[series]?.rsi}));
  const valid=rows.filter(r=>r.v!=null && Number.isFinite(r.v));
  const muted=getComputedStyle(document.documentElement).getPropertyValue("--muted")||"#94a3b8";
  const border=getComputedStyle(document.documentElement).getPropertyValue("--border-hi")||"#334155";
  const accent=getComputedStyle(document.documentElement).getPropertyValue("--accent")||"#38bdf8";
  ctx.fillStyle=muted; ctx.font="12px ui-monospace,monospace";
  if(!valid.length){ ctx.fillText("No stored observations yet for this series.",20,40); return; }

  const minX=rows[0].epoch, maxX=rows[rows.length-1].epoch||minX+1;
  let minY=series==="price"?Math.min(...valid.map(r=>r.v)):0;
  let maxY=series==="price"?Math.max(...valid.map(r=>r.v)):100;
  if(minY===maxY){ minY*=0.99; maxY=maxY?maxY*1.01:1; }
  const pad={l:66,r:16,t:16,b:34};
  const x=t=>pad.l+(t-minX)/(maxX-minX||1)*(w-pad.l-pad.r);
  const y=v=>pad.t+(maxY-v)/(maxY-minY)*(h-pad.t-pad.b);

  for(let i=0;i<=4;i++){
    const v=minY+(maxY-minY)*i/4, yy=y(v);
    ctx.strokeStyle=border; ctx.lineWidth=1; ctx.beginPath(); ctx.moveTo(pad.l,yy); ctx.lineTo(w-pad.r,yy); ctx.stroke();
    ctx.fillText(series==="price"?fmtPrice(v):v.toFixed(0),4,yy+4);
  }
  if(series!=="price"){
    const y70=y(70);
    ctx.strokeStyle="rgba(248,113,113,.6)"; ctx.setLineDash([4,4]);
    ctx.beginPath(); ctx.moveTo(pad.l,y70); ctx.lineTo(w-pad.r,y70); ctx.stroke(); ctx.setLineDash([]);
  }
  ctx.strokeStyle=accent; ctx.lineWidth=2.2; ctx.beginPath();
  let prev=null;
  for(const r of rows){
    if(r.v==null){ prev=null; continue; }
    if(!prev || r.epoch-prev.epoch>2400) ctx.moveTo(x(r.epoch),y(r.v));
    else ctx.lineTo(x(r.epoch),y(r.v));
    prev=r;
  }
  ctx.stroke();
  const fmtT=t=>new Date(t*1000).toLocaleString("en-IN",{timeZone:"Asia/Kolkata",day:"2-digit",month:"short",hour:"2-digit",minute:"2-digit",hour12:false});
  ctx.fillStyle=muted;
  ctx.fillText(fmtT(minX),pad.l,h-10);
  ctx.textAlign="right"; ctx.fillText(fmtT(maxX)+" IST",w-pad.r,h-10); ctx.textAlign="left";
}


function fmtDur(sec){
  if(sec==null) return "—";
  const s=Math.max(0,Math.floor(Number(sec)));
  if(s<3600) return s>0 ? Math.max(1,Math.floor(s/60))+"m" : "New";
  const h=s/3600;
  if(h<48) return h.toFixed(1)+"h";
  const d=Math.floor(h/24), rh=Math.round(h-d*24);
  return rh ? d+"d "+rh+"h" : d+"d";
}
function fmtIstShort(ts){
  if(!ts) return "—";
  const s=String(ts);
  return s.length>=16 ? s.slice(5,16) : s;
}
function renderSqueezes(){
  const sq = snapshot.squeezes || {};
  const act = sq.active || [];
  const hist = sq.history || [];
  const stats = sq.stats || {};
  const all = [...act, ...hist];
  $("cnt-sq").textContent = act.length;

  const sN = act.filter(x=>x.type==="SHORT SQUEEZE").length;
  const lN = act.filter(x=>x.type==="LONG SQUEEZE").length;
  const exN = act.filter(x=>x.status==="EXHAUSTED").length;
  $("sq-k-live").textContent = act.length;
  $("sq-k-split").textContent = `Short: ${sN} · Long: ${lN}`;
  $("sq-k-exh").textContent = exN;
  const ss = stats.short || {}, sl = stats.long || {};
  $("sq-k-savg").textContent = ss.count ? `${fmtDur(ss.avg_dur_sec)} (${fmtPct(ss.avg_move_pct,0)})` : "—";
  $("sq-k-scnt").textContent = ss.count ? `${ss.count} squeezes (14d)` : "Tracking live";
  $("sq-k-lavg").textContent = sl.count ? `${fmtDur(sl.avg_dur_sec)} (${fmtPct(sl.avg_move_pct,0)})` : "—";
  $("sq-k-lcnt").textContent = sl.count ? `${sl.count} squeezes (14d)` : "Tracking live";

  const filtered = all.filter(ev=>{
    if(searchQ && !String(ev.symbol||"").toLowerCase().includes(searchQ)) return false;
    if(sqFilter==="ALL") return true;
    return ev.type===sqFilter || ev.status===sqFilter;
  });

  const tbody=$("sq-body"); tbody.replaceChildren();
  const mob=$("sq-mobile"); mob.replaceChildren();
  $("sq-empty").classList.toggle("hidden", filtered.length>0);

  const phaseCls = st => st==="EXHAUSTED" ? "t-grn" : (st==="ACTIVE" ? "t-red" : (st==="PRE-SQUEEZE" ? "t-amb" : "t-cool"));
  const fmtFund = (ef, fih) => {
    if(ef==null) return "—";
    const base=(Number(ef)*100>=0?"+":"")+(Number(ef)*100).toFixed(3)+"%";
    return (fih && Number(fih)<8) ? `${base} (${fih}h)` : base;
  };

  for(const ev of filtered){
    const tr=document.createElement("tr");
    tr.onclick=()=>openChart(ev.symbol);
    const tdSym=el("td","sticky-1 sym",ev.symbol);
    const tdType=el("td"); tdType.append(el("span","tag "+(ev.type==="SHORT SQUEEZE"?"t-grn":"t-red"),ev.type));
    const tdPh=el("td"); tdPh.append(el("span","tag "+phaseCls(ev.status),ev.status));
    const tdS=el("td","num c-muted",fmtIstShort(ev.start_at));
    const tdE=el("td","num "+(ev.status==="ENDED"?"c-muted":"c-amb"),ev.status==="ENDED"?fmtIstShort(ev.end_at):"LIVE");
    const tdD=el("td","num",fmtDur(ev.duration_sec));
    const tdSp=el("td","num",fmtPrice(ev.start_price));
    const tdEp=el("td","num",fmtPrice(ev.extreme_price));
    const tdCp=el("td","num",fmtPrice(ev.current_price));
    const tdMv=el("td","num "+pctCls(ev.move_pct),fmtPct(ev.move_pct));
    const fTxt=fmtFund(ev.extreme_fund, ev.fund_interval_h);
    const tdF=el("td","num "+(ev.fund_interval_h===1?"c-red":pctCls(ev.extreme_fund)),fTxt);
    const tdOi=el("td","num "+pctCls(ev.oi_chg_pct),ev.oi_chg_pct!=null?fmtPct(ev.oi_chg_pct):"—");
    const tb=ev.taker_buy_pct;
    const tdTb=el("td","num "+(tb!=null?(tb<=0.45?"c-red":(tb>=0.55?"c-grn":"")):""),tb!=null?(tb*100).toFixed(0)+"%":"—");
    const tdVx=el("td","num",ev.max_vol_x!=null?Number(ev.max_vol_x).toFixed(1)+"x":"—");
    const trig = (ev.trigger||"—") + (ev.status==="ENDED" && ev.end_reason ? " | End: "+ev.end_reason : "");
    const tdTr=el("td","c-muted",trig);
    tr.append(tdSym,tdType,tdPh,tdS,tdE,tdD,tdSp,tdEp,tdCp,tdMv,tdF,tdOi,tdTb,tdVx,tdTr);
    tbody.append(tr);

    // Mobile Card
    const card=el("div","m-card");
    const head=el("div","m-head");
    const hl=el("div","m-left");
    hl.append(el("span","sym",ev.symbol), el("span","tag "+phaseCls(ev.status),ev.status));
    const hr=el("div","m-right");
    hr.append(el("span","num "+pctCls(ev.move_pct),fmtPct(ev.move_pct)), el("span","c-muted num"," · "+fmtDur(ev.duration_sec)));
    head.append(hl,hr);
    const sub=el("div","m-sub");
    sub.append(el("span","tag "+(ev.type==="SHORT SQUEEZE"?"t-grn":"t-red"),ev.type),
               el("span","num c-muted",`${fmtPrice(ev.start_price)} → ${fmtPrice(ev.extreme_price)} (Now ${fmtPrice(ev.current_price)})`));
    const det=el("div","c-muted"); det.style.fontSize="11.5px"; det.style.marginTop="6px";
    det.textContent=`Fund: ${fTxt} · OI: ${ev.oi_chg_pct!=null?fmtPct(ev.oi_chg_pct):"—"} · Taker: ${tb!=null?(tb*100).toFixed(0)+"%":"—"} · ${trig}`;
    card.append(head,sub,det);
    card.onclick=()=>openChart(ev.symbol);
    mob.append(card);
  }
}

function switchTab(tab){
  activeTab=tab;
  document.querySelectorAll(".tab").forEach(b=>b.classList.toggle("active",b.dataset.tab===tab));
  for(const t of ["watchlist","gainers","squeezes","chart","health"]){
    $("view-"+t).classList.toggle("hidden",t!==tab);
  }
  $("filter-bar").classList.toggle("hidden", tab!=="watchlist" && tab!=="gainers" && tab!=="squeezes");
  $("chips").classList.toggle("hidden", tab!=="watchlist");
  if(tab==="chart") loadHistory();
}

// Theme persistence
const savedTheme = localStorage.getItem("dayrsi_theme") || "dark";
document.documentElement.setAttribute("data-theme", savedTheme);
$("themeBtn").textContent = savedTheme==="dark" ? "Light" : "Dark";
$("themeBtn").onclick = ()=>{
  const cur = document.documentElement.getAttribute("data-theme");
  const nxt = cur==="dark" ? "light" : "dark";
  document.documentElement.setAttribute("data-theme", nxt);
  localStorage.setItem("dayrsi_theme", nxt);
  $("themeBtn").textContent = nxt==="dark" ? "Light" : "Dark";
  if(activeTab==="chart") drawChart();
};

document.querySelectorAll(".tab").forEach(b=>b.onclick=()=>switchTab(b.dataset.tab));
document.querySelectorAll("#chips .chip").forEach(b=>b.onclick=()=>{
  setupFilter=b.dataset.setup;
  document.querySelectorAll("#chips .chip").forEach(x=>x.classList.toggle("active",x===b));
  renderWatchlist();
});
document.querySelectorAll("#sq-chips .chip").forEach(b=>b.onclick=()=>{
  sqFilter=b.dataset.sq;
  document.querySelectorAll("#sq-chips .chip").forEach(x=>x.classList.toggle("active",x===b));
  renderSqueezes();
});
$("kpi-sw-card").onclick=()=>{ switchTab("watchlist"); setupFilter="SHORT WATCH"; document.querySelectorAll(".chip").forEach(x=>x.classList.toggle("active",x.dataset.setup==="SHORT WATCH")); renderWatchlist(); };
$("kpi-heat-card").onclick=()=>{ switchTab("watchlist"); setupFilter="ALL"; document.querySelectorAll(".chip").forEach(x=>x.classList.toggle("active",x.dataset.setup==="ALL")); renderWatchlist(); };
$("search").oninput=e=>{ searchQ=e.target.value.trim().toLowerCase(); renderWatchlist(); renderGainers(); renderSqueezes(); };
$("refresh").onclick=refresh;
$("coin").onchange=loadHistory;
$("series").onchange=drawChart;
window.addEventListener("resize", ()=>{ if(activeTab==="chart") drawChart(); });

refresh();
setInterval(refresh, 60000);
