// Project an order or a verified workshop return. The host never supplies storage paths.
const {project:p,actions,requested,callId,ts}=signal, writes={}, out=[]
const ledger='data/habitat/residents.json', json=JSON.stringify
const get=path=>JSON.parse(writes[path] || read(path) || 'null')
const book=get(ledger), lens=get('data/habitat/focus.json')
const focus=lens.projectId===p?lens:state?.['p:'+p]?.focus
const cooling=id=>Number(focus?.cooldowns?.[id])>0
const valid=id=>typeof id==='string' && id!=='prototype' && !(id in Object.prototype) && /^[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,95}$/.test(id)
const find=id=>book.items.find(r=>r.projectId===p && r.resident_id===id)
const workPath=id=>'data/works/'+p+'/'+id+'.json'
const registry=id=>'data/stages/'+p+'/'+id+'.json'
const released=id=>'data/memories/residents/'+p+'/'+id+'/released.json'
let reading

function inhabit(a,old) {
  const id=a.resident_id, last=old||get(released(id))
  const revision=(last?.revision||0)+1
  const base=p+'/'+id+'/'+revision
  const spec_path='data/works/residents/'+base+'.json', memory='data/memories/residents/'+base+'.md'
  const anchor=old?.anchor||{slot:['top','rail','stage'].includes(a.anchor?.slot)?a.anchor.slot:'rail',
    order:Number.isSafeInteger(a.anchor?.order)?a.anchor.order:book.items.length+1}
  const row={resident_id:id,projectId:p,kind:old?.kind||a.kind||'thread',title:a.title||old?.title||id,
    anchor,pinnedMorphLevel:old?.pinnedMorphLevel||(a.pinnedMorphLevel==='L2'?'L2':'L1'),
    stageId:a.stageId,object_id:a.object_id,pinned:a.pinned,revision,spec_path,
    memory_pointer:memory+'#L1-L40',unread_note:a.unread_note||''}
  const bindings=Object.create(null)
  for(const match of (a.html||'').matchAll(/\bdata-stage-state\s*=\s*["']([a-zA-Z_][\w.-]*)["'][^>]*>([^<]*)/g))
    if(valid(match[1])) bindings[match[1]]=match[2].slice(0,240)
  row.bindings=Object.keys(bindings)
  Object.assign(a,row,{state:{...bindings,...a.state},permanence:'resident'})
  writes[memory]=[row.unread_note||row.title,last?.memory_pointer].filter(Boolean).join('\n')
  if(old) Object.assign(old,row)
  else book.items.push(row)
  writes[spec_path]=json(a)
  writes[ledger]=json(book,null,1)
}

// Keep mutable facts out of the versioned body. User edits made during production
// win over defaults, including edits to other actors on the same stage.
function hydrate(a) {
  const objects=Object.create(null)
  for(const o of a.objects) {
    const id=o.object_id
    if(!valid(id)||!['character','item'].includes(o.kind)||objects[id]) throw Error('invalid object')
    const path='data/souls/'+p+'/'+id+'.json'
    const soul=get(path)||{entity_id:id,lineage:[],state:{},memory:[]}
    if(!soul.lineage.includes(a.stageId)) soul.lineage.push(a.stageId)
    if(a.unread_note && !soul.memory.includes(a.unread_note)) soul.memory.push(a.unread_note)
    soul.name=o.name
    const {memory,lineage,...values}={...o.state,...a.state?.objects?.[id],...soul.state}
    soul.memory=soul.memory.slice(-8)
    soul.lineage=soul.lineage.slice(-32)
    soul.state=values
    objects[id]={...soul.state,memory:soul.memory,lineage:soul.lineage}
    writes[path]=json(soul)
  }
  a.state={...a.state,objects}
}

for(const [index,action] of actions.entries()){
  let a=action.args
  const name=action.name
  if(name==='adjust_channel' && (!['memory','history','workspace','environment','component','tools','interactions'].includes(a.channel)
    || !Number.isInteger(a.budget) || a.budget<0 || a.budget>20000 || typeof a.reason!=='string')) continue
  if(name==='stop'){
    const {ticketId,stageId,resident_id}=a
    action.args={ticketId,stageId,resident_id}
    out.push(action)
    continue
  }
  if(name==='pin'||name==='unpin'){
    const {stageId,object_id,resident_id}=a, old=find(resident_id)
    const source=get(workPath(stageId))
    const o=source?.objects?.find(o=>o.object_id===object_id)
    if(!o && !old) continue
    const pinned=name==='pin'
    reading={source:'paper',kind:'attention_pin',target_id:object_id,ts,
      payload:{stageId,instanceId:stageId,pinned,edge:'right',morphLevel:'L1'}}
    if(pinned){
      const {ticketId,phase,...copy}=source||{}
      action.name='evolve_resident'
      a=action.args=old?get(old.spec_path):{...copy,...a,pinned,originTicket:ticketId,title:o.name,kind:o.kind,objects:[o],state:{...source.state,object_id}}
      if(!old){ hydrate(a); inhabit(a) }
    } else {
      if(old) writes[released(resident_id)]=json({revision:old.revision,memory_pointer:old.memory_pointer})
      book.items=book.items.filter(r=>r!==old)
      writes[ledger]=json(book,null,1)
    }
    out.push(action)
    continue
  }
  if(!['stage_work','evolve_resident'].includes(name)){ out.push(action); continue }
  // All modules of a project's data-bound application share the host's stable ticket namespace.
  if(name==='stage_work' && !requested && a.world?.facts?.length) a.stageId='studio-app'
  const resident=name==='evolve_resident', id=resident?a.resident_id:a.stageId
  const sealed=action.status==='sealed'
  if(!valid(id)) continue
  const quiet=cooling(id) && (!requested || sealed && a.origin!=='human')
  if(quiet && !sealed && !a.intent) continue
  if(!sealed && !requested && !resident && a.world?.facts?.length){
    const conflict=a.world.facts.find(f=>f.superseded?.source && f.source!==f.superseded.source && f.value!==f.superseded.value)
    if(conflict && !a.world.decisions?.[id]){
      a.decision={question:conflict.entity+' 的'+conflict.attribute+'，两份记录不一致。采用哪一条？',
        choices:[conflict.superseded.value,conflict.value].map(v=>v.slice(0,80))}
      a.morphLevel='L3'
    }else if(a.world.decisions?.[id]) delete a.decision
  }
  if(quiet) a.morphLevel='L1'
  const old=resident && find(id)
  // A role already commissioned on a new stage does not need a second, competing ticket.
  if(resident && !old && actions.some(x=>x.name==='stage_work' && x.args.stageId===a.stageId &&
    x.args.objects?.some(o=>a.objects?.some(b=>b.object_id===o.object_id)))) continue
  if(resident && !old && (!requested || a.kind && !['thread','workbench','character','item'].includes(a.kind))) continue
  const summary='index/'+p+'/works/'+(resident?'resident-':'stage-')+id+'.json'
  const prev=get(summary)||(resident?(old && get(old.spec_path)):get(workPath(id)))||{}
  const stageId=resident?(prev.stageId||a.stageId||id):id
  if(!valid(stageId)) continue
  const order=!sealed && typeof a.intent==='string' && !!a.intent.trim()
  // Only untagged legacy publishers may provide an already-rendered work.
  if(!order && !sealed && action.status) continue
  if(!order && !sealed && !resident && (typeof a.html!=='string'||!a.html || a.revision<=prev.revision)) continue
  if(!sealed){
    // Phase, provenance, lock state and body digests are never model arguments.
    const {title,kind,intent,setting,sources,anchor,pinnedMorphLevel,unread_note,html}=a
    let objects=(a.objects?.length?a.objects:prev.objects)||[]
    if(resident && prev.object_id && !objects.some(o=>o.object_id===prev.object_id))
      objects=[{...prev.objects[0],...objects[0],object_id:prev.object_id},...objects.slice(1)]
    if(!objects.length && (order||resident)) objects.push({object_id:prev.object_id||id,
      name:title||id,kind:kind==='character'?'character':'item',appearance:setting||title||id})
    a=action.args={stageId,world:a.world,origin:a.origin,decision:a.decision,morphLevel:a.morphLevel,sessionId:a.sessionId,requestId:a.requestId,focus:a.focus,invariants:a.invariants,user:a.user,guests:a.guests,title,kind,intent,setting,sources,anchor,pinnedMorphLevel,unread_note,objects,
      state:{...prev.state,...a.state},html:order?undefined:(html||prev.html)}
    if(resident) Object.assign(a,{resident_id:id,pinned:prev.pinned,object_id:prev.object_id||objects[0].object_id})
    if(order) {
      // A pin may originate on an ensemble stage. The prior cast is context,
      // never an instruction to reintroduce the other characters on this order.
      const previousScene=prev.scene && {...prev.scene,
        actors:prev.scene.actors?.filter(actor=>objects.some(o=>o.object_id===actor.object_id))}
      Object.assign(a,{ticketId:callId+'-'+index,phase:'outline',previousScene})
    } else a.phase='complete'
  }
  hydrate(a)
  if(resident) inhabit(a,old)
  else {
    a.permanence='ephemeral'
    a.revision=(prev.revision||0)+1
    const version=p+'/'+id+'/'+a.revision
    const spec='data/works/'+version+'.json', history='data/memories/'+version+'.md'
    const register=Object.create(null)
    for(const o of a.objects){
      register[o.object_id]={type:o.kind,name:o.name,appearance:o.appearance||o.name||o.object_id,spec_path:spec,
        source_work:a.title||id,history_pointer:history+'#L1-L40'}
    }
    writes[registry(id)]=json(register)
    writes[spec]=writes[workPath(id)]=json(a)
    writes[history]=[a.title||id,...a.objects.map(o=>o.name||o.object_id)].join('\n')
  }
  const {stageId:key,revision,object_id,pinned,state:currentState,objects:cast,scene}=a
  writes[summary]=json({stageId:key,revision,object_id,pinned,state:currentState,objects:cast,scene})
  out.push(action)
  if(!resident && sealed){
    for(const row of book.items.filter(r=>r.projectId===p && r.stageId===id && r.pinned)){
      const current=get(row.spec_path)
      if(current.originTicket!==a.ticketId || current.ticketId) continue
      const {html,scene,artifact_sha256}=a
      Object.assign(current,{html,scene,artifact_sha256})
      hydrate(current)
      inhabit(current,row)
      out.push({name:'evolve_resident',status:'done',args:current})
    }
  }
}
if(out.length){
  const last=out[out.length-1], a=last.args||{}
  writes['index/'+p+'/recent.json']=json({callId,last_seq:a.world?.last_seq,action:last.name,phase:a.phase,
    target:a.resident_id||a.stageId||a.instanceId,title:a.title,revision:a.revision,decision:a.decision})
}
return {writes,actions:out,reading}
