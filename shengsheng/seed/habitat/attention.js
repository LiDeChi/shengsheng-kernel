// Runs inside the same bounded QuickJS invocation as on_signal. No network or timers.
const {reading:r,favorite}=signal
if(fb){
  const {targetId:id,action,value}=fb
  const recent='index/'+project+'/recent.json'
  proposed[recent]=json({...JSON.parse(read(recent)||'{}'),feedback:{target:id,action,value}})
  if(['undo','veto','dismiss'].includes(action)) f.cooldowns={...f.cooldowns,[id]:8}
  if(action==='decision' && typeof value==='string'){
    const path='index/'+project+'/world.json'
    const world=JSON.parse(read(path)||'null')
    if(world){
      world.decisions={...world.decisions,[id]:value.slice(0,160)}
      proposed[path]=json(world)
      wake=true
    }
  }
}
const pins=f.pins ||= {}, assets=s.assets ||= {}
if (favorite) {
  const {path,enabled,stageId}=favorite
  s.saved=s.saved.filter(p=>p!==path)
  if (enabled) {
    if (!assets[path] && zoom[stageId]!=='fine') fine(stageId)
    s.saved.unshift(path)
    s.saved=s.saved.slice(0,16)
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
  } else if (kind==='param_change'||kind==='object_move') {
    const path='data/souls/'+project+'/'+id+'.json'
    const soul=JSON.parse(read(path)||'null')
    const targetName=soul?.name||id
    const step={kind,stageId,target_id:id,targetName,ts}
    if(kind==='object_move'){
      const {x,y,prevX=soul?.state.x??0,prevY=soul?.state.y??0}=payload
      f.move=Object.assign(step,{prevX,prevY,x,y})
      if(soul) Object.assign(soul.state,{x,y})
    }else{
      const {paramKey,prevValue,nextValue}=payload
      f.diff=Object.assign(step,{paramKey,prevValue,nextValue})
      if(soul) soul.state={...soul.state,[paramKey]:nextValue}
    }
    f.actionTrail=[...f.actionTrail||[],step].slice(-5)
    if(soul && soul.lineage.includes(stageId)){
      soul.lastAction=step
      proposed[path]=json(soul)
    }
    zoom[stageId]='fine'
    s.away[':'+stageId]=0
  } else {
    const rules=JSON.parse(read('data/habitat/signals.json'))[':'+project]||{}
    const seen=s.unknown ||= {}
    if (!rules[':'+kind]) {
      const count=seen[':'+kind]=(seen[':'+kind]||0)+1
      if (count%3===0) proposed['data/habitat/'+project+'/candidate/'+kind+'.json']=json({kind,count,keys:Object.keys(payload).sort()})
      if (Object.keys(seen).length>16) delete seen[Object.keys(seen)[0]]
    }
    // Keep every observation in the journal, limit model-facing text per project.
    if (s.lastBrief==null || ts-s.lastBrief>=3000) {
      s.lastBrief=ts
      const keys=(rules[':'+kind]||Object.keys(payload)
        .sort((a,b)=>Number(typeof payload[b]==='number')-Number(typeof payload[a]==='number')).slice(0,3)).filter(k=>Object.hasOwnProperty.call(payload,k))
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
