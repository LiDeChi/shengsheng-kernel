/* Same-origin adapter between the Freestyle paper and the isolated #6 desk. */
(() => {
  const trial = new URLSearchParams(location.search).get('walkthrough')==='1';
  const paper = window.LightnessCreationPaper;
  const support = document.querySelector('#support');
  const note = document.createElement('span');
  note.style.display='block';
  note.textContent='发送会通过 Codex 订阅处理本次输入和所指对象。';
  support.append(note);
  const consent=document.createElement('label'), checkbox=document.createElement('input');
  checkbox.type='checkbox';
  consent.append(checkbox, ' 让生生参考刚才的试玩');
  support.append(consent);
  consent.hidden=true;
  let exit, latest;
  const keyName = 'paper:' + paper.target.manifest_sha256;
  if (!trial) {
    const last = localStorage.getItem(keyName);
    if (last) paper.respond({...JSON.parse(last),event_id:undefined});
  }
  const post = async (endpoint, data) => {
    const response = await fetch('/experience/'+endpoint,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({...data,trial})});
    const value=await response.json();
    if (!response.ok) throw Error(value.error);
    return value;
  };
  fetch('/experience/state').then(r=>r.json()).then(state=>{
    paper.setInputSource(state.test||trial?'synthetic-test':'local-replay');
    paper.enableImages();
  });
  window.addEventListener('lightness:experience', async e=>{
    const d=e.detail;
    latest=d.event_id;
    if (d.action==='exit') {
      exit=d;
      consent.hidden=false;
      checkbox.checked=false;
      return;
    }
    if (d.action!=='ask') return;
    e.preventDefault();
    const key=d.event_id;
    const respond=change=>paper.respond({...paper.target,event_id:key,...change});
    const id={event_id:key};
    try {
      const {image,...request}=d;
      let result=await post('ask',{...request,picture:image,allow:true,exit:checkbox.checked?exit:null});
      let spoke=false;
      while (latest===key) {
        if (result.status==='done') {
          const plan=result.plan;
          const applied=respond({reply:plan.reply,material:plan.material,paused:plan.paused});
          if (applied) {
            const {material,paused}=paper.state();
            const proof=document.createElement('details');
            const title=document.createElement('summary');
            title.textContent='生生为什么这样做';
            const body=document.createElement('div');
            body.textContent=['听到的意思 · '+result.quick,plan.question,plan.method,result.decision?.next].filter(Boolean).join('\n');
            proof.append(title,body);
            document.querySelector('#reply').append(proof);
            if (!trial) localStorage.setItem(keyName, JSON.stringify({material,paused}));
            await post('applied',{...id,material,paused});
          }
          return;
        }
        if (result.status==='error' || result.status==='missing') throw Error(result.error || '刚才的请求已失效。');
        if (!spoke && result.quick) { respond({reply:result.quick}); spoke=true; }
        await new Promise(done=>setTimeout(done,450));
        result=await post('result',id);
      }
    } catch (err) { respond({reply:err.message}); }
  });
})();
