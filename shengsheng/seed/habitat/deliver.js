const {project:p,actions,requested,revisions={}}=signal, writes={}, out=[]
const ledger='data/habitat/residents.json', parse=path=>JSON.parse(writes[path]||read(path))
const book=parse(ledger), f=parse('data/habitat/focus.json')
const cooling=f.projectId===p && Object.values(f.cooldowns||{}).some(n=>n>0)
const valid=id=>typeof id==='string' && /^[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,95}$/.test(id)
const json=JSON.stringify
for (const action of actions) {
  const a=action.args
  if(action.name==='adjust_channel'){
    if(!['memory','history','workspace','environment','component','tools','interactions'].includes(a.channel)
      || !Number.isInteger(a.budget) || a.budget<0 || a.budget>20000 || typeof a.reason!=='string') continue
  }
  const pin=action.name==='pin'
  if(action.name==='pin'){
    const o=parse(a.path)
    if(!o.linked || o.projectId!==p) continue
    Object.assign(a,{resident_id:'pin-'+a.path.split('/').pop().slice(1,-5),title:o.name||o.object_id,
      kind:o.type,stageId:o.stageId,html:parse(o.spec_path).html,state:{object_id:o.object_id}})
    delete a.path
    action.name='evolve_resident'
  }
  if(action.name==='stage_work'){
    const id=a.stageId
    const draft=action.status==='draft'
    if(!valid(id)||typeof a.html!=='string'||!draft&&!a.html||cooling&&!requested) continue
    a.permanence='ephemeral'
    let rev=Object.hasOwnProperty.call(revisions,id)?revisions[id]:0
    const building=signal.pending.includes(id)
    if (rev && !building && (draft || a.revision<=rev)) continue
    if (draft && rev>=(a.objects.length?2:1)) continue
    if ((!rev || building) && rev<2 && !draft && a.objects?.length) {
      for (const objects of [[],a.objects].slice(rev)) {
        const args={stageId:id,title:a.title,objects,revision:++rev,html:'',permanence:'ephemeral',phase:objects.length?'draft':'outline'}
        out.push({...action,args})
        writes['data/works/'+p+'/'+id+'/'+rev+'.json']=json(args)
      }
    }
    a.revision=Math.max(rev+1,Number.isSafeInteger(a.revision)?a.revision:1)
    revisions[id]=a.revision
    a.phase=draft?(a.objects.length?'draft':'outline'):'complete'
    if (f.projectId===p) {
      const diff=f.diff?.stageId===id && f.diff
      if (diff) a.state={...a.state,[diff.paramKey]:diff.nextValue,objects:{[diff.target_id]:{[diff.paramKey]:diff.nextValue}}}
      if (f.move?.stageId===id) a.state={...a.state,position:f.move}
    }
    const version=p+'/'+id+'/'+a.revision
    const spec='data/works/'+version+'.json', history='data/memories/'+version+'.md'
    const registry=Object.create(null)
    for(const o of a.objects||[]){
      if(!valid(o.object_id)||!['item','character'].includes(o.kind)||registry[o.object_id]) throw Error('invalid object')
      registry[o.object_id]={type:o.kind,appearance:o.appearance||o.name||o.object_id,spec_path:spec,
        source_work:a.title||id,history_pointer:history+'#L1-L40'}
    }
    writes['data/stages/'+p+'/'+id+'.json']=json(registry)
    writes[spec]=writes['data/works/'+p+'/'+id+'.json']=json(a)
    writes[history]=[a.title||id,...(a.objects||[]).map(o=>o.name||o.object_id)].join('\n')
  }
  if(action.name==='evolve_resident'){
    const id=a.resident_id
    if(!valid(id)) continue
    const old=book.items.find(r=>r.projectId===p && r.resident_id===id)
    if(!old && (!requested && !pin || a.kind && !['thread','workbench','character','item'].includes(a.kind))) continue
    const revision=(old?.revision||0)+1
    const base=p+'/'+id+'/'+revision
    const spec_path='data/works/residents/'+base+'.json', memory='data/memories/residents/'+base+'.md'
    const anchor=old?.anchor||{slot:['top','rail','stage'].includes(a.anchor?.slot)?a.anchor.slot:'rail',
      order:Number.isSafeInteger(a.anchor?.order)?a.anchor.order:book.items.length+1}
    const row={resident_id:id,projectId:p,kind:old?.kind||a.kind||'thread',title:a.title||old?.title||id,
      anchor,pinnedMorphLevel:old?.pinnedMorphLevel||(a.pinnedMorphLevel==='L2'?'L2':'L1'),
      revision,spec_path,memory_pointer:memory+'#L1-L40',unread_note:a.unread_note||''}
    const prev=old?parse(old.spec_path):{}
    writes[memory]=[row.unread_note||row.title,old?.memory_pointer].filter(Boolean).join('\n')
    if(old) Object.assign(old,row)
    else book.items.push(row)
    action.args={...prev,...a,...row,state:{...prev.state,...a.state},stageId:prev.stageId||a.stageId||id,permanence:'resident'}
    // Each bound output has a defined initial value, even when its first update comes much later.
    const current=action.args
    const bindings=Object.create(null)
    for (const match of (current.html||'').matchAll(/\bdata-stage-state\s*=\s*["']([a-zA-Z_][\w.-]*)["'][^>]*>([^<]*)/g))
      if (valid(match[1])) bindings[match[1]]=match[2].slice(0,240)
    if (old && prev.bindings?.length) {
      current.html=prev.html
      for (const key of prev.bindings) bindings[key]=prev.state[key]
      const [key]=prev.bindings
      if (row.kind==='thread' && prev.bindings.length===1 && row.unread_note && !(key in (a.state||{})))
        current.state[key]=row.unread_note
    }
    current.state={...bindings,...current.state}
    current.bindings=(old||row).bindings=Object.keys(bindings)
    writes[spec_path]=json(current)
    writes[ledger]=json(book,null,1)
  }
  out.push(action)
}
return {writes,actions:out}
