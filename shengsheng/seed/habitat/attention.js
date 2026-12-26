// Runs inside the same bounded QuickJS invocation as on_signal. No network or timers.
const {reading:r,favorite}=signal
const pins=f.pins ||= {}, assets=s.assets ||= {}
if (favorite) {
  const {path,enabled,stageId}=favorite
  s.saved=s.saved.filter(p=>p!==path)
  if (enabled) {
    if (!assets[path]) fine(stageId)
    s.saved.unshift(path)
    assets[path]=stageId
    f.activeStageId=stageId
  } else delete assets[path]
}
if (r) {
  const {kind,target_id:id,ts,payload}=r
  const stageId=payload.stageId||id, key=':'+stageId+':'+id
  if (kind==='attention_pin') {
    if (payload.pinned) pins[key]={...payload,stageId,target_id:id}
    else delete pins[key]
  } else if (kind==='param_change') {
    f.diff={...payload,stageId,target_id:id,ts}
  } else if (kind==='object_move') {
    f.move={...payload,stageId,target_id:id}
  } else {
    const rules=JSON.parse(read('data/habitat/signals.json'))[':'+project]||{}
    const seen=s.unknown ||= {}
    if (!rules[':'+kind]) {
      const count=seen[':'+kind]=(seen[':'+kind]||0)+1
      if (count%3===0) proposed['data/habitat/'+project+'/candidate/'+kind+'.json']=json({kind,count,keys:Object.keys(payload).sort()})
      if (Object.keys(seen).length>64) delete seen[Object.keys(seen)[0]]
    }
    // Keep every observation in the journal, limit model-facing text per project.
    if (!s.lastBrief || ts-s.lastBrief>=3000) {
      s.lastBrief=ts
      const keys=(rules[':'+kind]||Object.keys(payload).slice(0,3)).filter(k=>Object.hasOwnProperty.call(payload,k))
      f.observation=json([kind,id,keys.map(k=>[k,payload[k]])]).slice(0,180)
    }
  }
  f.activeStageId=stageId
}
const held=new Set([...Object.values(pins).map(x=>x.stageId),...Object.values(assets)])
for (const id of held) {
  zoom[id]='fine'
  s.away[':'+id]=0
}
for (const id of s.held||[]) if (!held.has(id)) zoom[id]='coarse'
s.held=[...held]
