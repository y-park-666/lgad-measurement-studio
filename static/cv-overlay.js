/* C and inverse C squared share voltage, with independent labeled Y axes. */
(() => {
  'use strict';
  const finite = value => value !== null && value !== undefined && value !== '' && Number.isFinite(Number(value));
  function inverse(value) {
    if (!finite(value) || Number(value) <= 0) return null;
    const result = 1 / (Number(value) * 1e12) ** 2;
    return Number.isFinite(result) && result > 0 ? result : null;
  }
  function axis(min, max, count = 4) {
    if (min === max) {const extra = Math.abs(min) * .1 || 1; min -= extra; max += extra;}
    const rough = (max - min) / count, power = 10 ** Math.floor(Math.log10(rough));
    const step = [1,2,2.5,5,10].find(factor => factor * power >= rough) * power;
    const low = Math.floor(min / step) * step, high = Math.ceil(max / step) * step, ticks = [];
    for (let i=0; i<=count+3 && low + i*step<=high + step*1e-8; i++) ticks.push(low + i*step);
    return {min:low,max:high,ticks};
  }
  function yAxis(values, log) {
    const usable = values.filter(Number.isFinite);
    let low = usable.length ? Math.min(...usable) : log ? -1 : 0, high = usable.length ? Math.max(...usable) : 1;
    if (!log) return axis(Math.min(0,low),Math.max(0,high));
    if (low === high) {low -= 1; high += 1;}
    low = Math.floor(low); high = Math.ceil(high);
    const step = Math.max(1,Math.ceil((high-low)/5)), ticks=[];
    for (let v=low;v<=high;v+=step) ticks.push(v);
    return {min:low,max:high,ticks};
  }
  function draw(canvas, points, options = {}) {
    const box = canvas.getBoundingClientRect(); if (box.width<10 || box.height<10) return;
    const ratio=Math.min(window.devicePixelRatio||1,2), width=box.width, height=box.height;
    if (canvas.width!==Math.round(width*ratio)) canvas.width=Math.round(width*ratio);
    if (canvas.height!==Math.round(height*ratio)) canvas.height=Math.round(height*ratio);
    const c=canvas.getContext('2d'); c.setTransform(ratio,0,0,ratio,0,0); c.clearRect(0,0,width,height);
    const palette=getComputedStyle(document.documentElement), log=Boolean(options.logY);
    const cColor=options.capacitanceColor||'#39ff7a', inverseColor=options.inverseColor||'#c7ff68';
    const gridColor=palette.getPropertyValue('--chart-grid').trim()||'#12301d', axisColor=palette.getPropertyValue('--chart-axis').trim()||'#285d38', textColor=palette.getPropertyValue('--chart-label').trim()||'#8bc79a';
    const transform = value => finite(value) ? log ? Math.abs(value)>0 ? Math.log10(Math.abs(value)) : NaN : Number(value) : NaN;
    const rows=points.map(p=>({x:finite(p.voltage)?Number(p.voltage):NaN,c:transform(finite(p.capacitance)?Number(p.capacitance)*1e12:null),inverse:transform(inverse(p.capacitance))}));
    const start=finite(options.startVoltage)?Number(options.startVoltage):0, end=finite(options.endVoltage)?Number(options.endVoltage):-100;
    let low=Math.min(start,end),high=Math.max(start,end);
    for (const p of rows) if (Number.isFinite(p.x)) {low=Math.min(low,p.x); high=Math.max(high,p.x);}
    const xAxis=axis(low,high,5), left=yAxis(rows.map(p=>p.c),log), right=yAxis(rows.map(p=>p.inverse),log);
    const pad={left:53,right:67,top:23,bottom:31}, pw=width-pad.left-pad.right, ph=height-pad.top-pad.bottom;
    if (pw<20 || ph<20) return;
    const x=v=>pad.left+(v-xAxis.min)/(xAxis.max-xAxis.min)*pw, y=(v,a)=>pad.top+(a.max-v)/(a.max-a.min)*ph;
    const label=v=>log?`1e${v>=0?'+':''}${v}`:v===0?'0':Number(v.toPrecision(3)).toString();
    c.font='9px Consolas,monospace'; c.lineWidth=1; c.textBaseline='middle';
    for (const v of left.ticks) {
      const py=y(v,left); c.strokeStyle=gridColor; c.beginPath(); c.moveTo(pad.left,py); c.lineTo(width-pad.right,py); c.stroke();
      c.fillStyle=cColor; c.textAlign='right'; c.fillText(label(v),pad.left-7,py);
    }
    for (const v of right.ticks) {c.fillStyle=inverseColor; c.textAlign='left'; c.fillText(label(v),width-pad.right+7,y(v,right));}
    for (const v of xAxis.ticks) {
      const px=x(v); c.strokeStyle=gridColor; c.beginPath(); c.moveTo(px,pad.top); c.lineTo(px,height-pad.bottom); c.stroke();
      c.fillStyle=textColor; c.textAlign='center'; c.fillText(String(Number(v.toPrecision(10))),px,height-pad.bottom+16);
    }
    c.fillStyle=cColor; c.textAlign='left'; c.fillText('C / pF',5,9);
    c.fillStyle=inverseColor; c.textAlign='right'; c.fillText('1/C² / pF⁻²',width-5,9);
    c.strokeStyle=axisColor; c.beginPath(); c.moveTo(pad.left,pad.top); c.lineTo(pad.left,height-pad.bottom); c.lineTo(width-pad.right,height-pad.bottom); c.lineTo(width-pad.right,pad.top); c.stroke();
    c.save(); c.beginPath(); c.rect(pad.left,pad.top,pw,ph); c.clip();
    function curve(key,a,color,dash) {
      c.strokeStyle=color; c.lineWidth=1.8; c.setLineDash(dash); c.beginPath(); let started=false;
      for (const p of rows) {
        if (!Number.isFinite(p.x)||!Number.isFinite(p[key])) {started=false;continue;}
        if (started) c.lineTo(x(p.x),y(p[key],a)); else {c.moveTo(x(p.x),y(p[key],a));started=true;}
      }
      c.stroke();
    }
    curve('c',left,cColor,[]); curve('inverse',right,inverseColor,[5,3]);
    c.restore(); c.setLineDash([]);
  }
  window.LGADCV=Object.freeze({draw,inverse});
})();
