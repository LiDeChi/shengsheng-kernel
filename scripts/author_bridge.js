(async()=>{
  const $=id=>document.getElementById(id), frame=$('piece');
  const trial=new URLSearchParams(location.search).get('walkthrough')==='1';
  const load=async path=>(await fetch(path)).json();
  const {target}=await load('/experience/state');
  window.mountAuthorPaper($('authorPaper'));
  const study=$('authorPaper').querySelector('details');
  study.open=innerWidth>900;
  const post=async(path,data)=>{
    const res=await fetch('/experience/'+path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({...data,trial})});
    if(!res.ok)throw Error('没有收到有效回执。');return res.json();
  };
  let top=0, start=performance.now(), touches=[], exit=null, visible={说明:'九片木帘，尚未操作'};
  let latest, current='numbers', plan, before;
  const sample=action=>({event_id:crypto.randomUUID(),elapsed_ms:Math.round(performance.now()-start),action,touches:touches.slice(-6)});
  const enter=()=>{
    top=scrollY;start=performance.now();exit=null;document.body.classList.add('focus');scrollTo(0,0);frame.focus();
  };
  const leave=()=>{
    if(!document.body.classList.contains('focus'))return;
    exit=sample('exit');document.body.classList.remove('focus');scrollTo(0,top);$('enter').focus({preventScroll:true});
  };
  $('enter').onclick=enter;$('back').onclick=leave;
  onkeydown=e=>{if(e.key==='Escape')leave()};
  window.addEventListener('message',e=>{
    if(e.source!==frame.contentWindow)return;
    const d=e.data;
    if(d?.type==='curtain-leave')leave();
    if(d?.type==='curtain-touch'){
      if(d.op==='clip') touches=[];
      const clip=d.view.touch.find(f=>f.resistance!==null);
      touches.push([d.view.t,d.op,clip?.resistance]);exit=null;
    }
    if(d?.type==='curtain-view') visible={
      夹住不动且读数的板号:d.held??'还没有夹住',
      另一指轻推的板号:d.pushed??'未揭示，不能推断',
      夹住处的两次读数:d.values,
      画面文字:d.visible
    };
    if(d?.type==='curtain-confirm' && d.key===latest && plan){
      const display=plan.display;
      if(display==='curves'||display==='numbers')current=display;
      post('applied',{event_id:latest,display,before,numbersVisible:d.numbersVisible}).then(()=>{
        if(!trial)localStorage.setItem(target.manifest_sha256,current);
      });
    }
  });
  $('pick').onclick=()=>$('picture').click();
  $('picture').onchange=()=>{$('pick').textContent=$('picture').files[0]?.name||'附图'};
  $('askform').onsubmit=async e=>{
    e.preventDefault();
    const user=$('words').value.trim();if(!user)return;
    const file=$('picture').files[0], key=latest=crypto.randomUUID();
    if(file&&(!['image/png','image/jpeg'].includes(file.type)||file.size>2800000)){
      $('answer').textContent='只支持小于 2.8 MB 的 PNG 或 JPEG。';return;
    }
    const observe=$('share').checked?(exit||sample('play')):null;
    const dest=$('answer');dest.textContent='生生在听…';
    try{
      const picture=file?await new Promise((ok,fail)=>{const r=new FileReader();r.onload=()=>ok(r.result);r.onerror=fail;r.readAsDataURL(file)}):null;
      let r=await post('ask',{event_id:key,target,observe,user,picture,visible:observe?{...visible,display:current}:{display:current,说明:'未分享动作，无法得知板号和读数'}});
      while(key===latest){
        if(r.status==='error'||r.status==='missing')throw Error(r.error||'请求未完成');
        if(r.status==='done'){
          plan=r.plan;before=current;
          dest.textContent=plan.reply;
          const reasons=document.createElement('details'), title=document.createElement('summary'), text=document.createElement('p');
          title.textContent='生生为什么这样选';text.textContent=[r.quick,plan.question,plan.method,r.decision?.next].filter(Boolean).join('\n');
          reasons.append(title,text);dest.append(reasons);
          if(plan.display==='compare'){study.open=true;study.scrollIntoView({block:'nearest'})}
          frame.contentWindow.postMessage({kind:'curtain-view',display:plan.display,key},'*');
          return;
        }
        if(r.quick)dest.textContent=r.quick;
        await new Promise(ok=>setTimeout(ok,400));r=await post('result',{event_id:key});
      }
    }catch(error){if(latest===key)dest.textContent=error.message;}
  };
  if(!trial&&localStorage.getItem(target.manifest_sha256)==='curves'){
    current='curves';
    const restore=()=>frame.contentWindow.postMessage({kind:'curtain-view',display:'curves',key:'resume'},'*');
    frame.addEventListener('load',restore,{once:true});restore();
  }
})();
