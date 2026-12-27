if (signal.kind) return {wake:signal.wake !== false}
const {project,component=[],stage,layout_feedback:fb}=signal
const focus='data/habitat/focus.json', residents='data/habitat/residents.json'
const parse=p=>JSON.parse(read(p)), json=JSON.stringify
const cache=state||{}, key='p:'+project, old=parse(focus)
const s=cache[key] ||= {away:{},streak:{},saved:[]}
const f={projectId:project,granularity:'coarse',recent:[],cooldowns:{},
  ...((old.projectId||'proj-default')===project ? old : s.focus)}
const zoom=Object.assign(Object.create(null), f.granularityByStage)
let wake=!!signal.upward_signal, longest=-1, observed
function attend(id,ms,at,span=0) {
  if(ms<longest) return
  observed=id
  longest=ms
  const prev=s.dwell
  if(ms && prev && prev.id!==id && at>=prev.at && at-prev.at<span && prev.ms>ms)
    f.activeStageId=prev.id
  else {
    f.activeStageId=id
    s.dwell=ms?{id,ms,at}:null
  }
}
function fine(id){
  wake=true
  zoom[id]='fine'
  s.away[':'+id]=0
}
for(const w of component){
  if(!w.events) continue
  const id=w.stageId
  let dwell=0
  for(const e of w.events){
    const {type,scene,target,value,fromTarget}=e
    if(type==='dwell') dwell+=e.sceneMs||0
    if(['tune','retry_loop','backtrack','draft_abort'].includes(type))
      f.recent=[...f.recent,{stageId:id,scene,type,target,fromTarget,value}].slice(-3)
    if(['dwell','anchor_select','morph'].includes(type)) continue
    const zone=id+'/'+scene
    if(s.streak.zone!==zone) s.streak={zone,r:0,b:0,d:0}
    const x=s.streak
    if(type==='backtrack'){
      const pair=[id,fromTarget||scene].sort().join('/')
      s.compare={pair,count:s.compare?.pair===pair?s.compare.count+1:1}
      x.b=s.compare.count
    }
    if(type==='hesitation') x.h=true
    x.r=type==='retry_loop'?(x.node===target?x.r+1:1):0
    x.node=target
    x.d=type==='draft_abort'?x.d+1:0
    if(x.r>=2 || x.d>=2 || x.b>=2 && x.h){
      fine(id)
      if(type==='retry_loop' && f.recent.slice(-2).every(v=>v.value===value)) wake=!!signal.upward_signal
      s.streak={}; delete s.compare
    } else if(['complete','tune','interact'].includes(type)){s.streak={}; delete s.compare}
    if(type==='complete') zoom[id]='coarse'
  }
  attend(id,dwell,w.at+Math.max(...w.events.map(e=>e.tMs)),w.windowMs)
}
if(stage) attend(stage.id,stage.objects.reduce((n,o)=>n+o.dwellMs,0),stage.at)
if(longest>=0){
  const active=component.some(w=>w.events?.some(e=>!['dwell','morph'].includes(e.type)))
  for(const id of Object.keys(zoom)){
    const k=':'+id
    if(id!==observed) s.away[k]=(s.away[k]||0)+1
    else if(active){ s.away[k]=0; zoom[id]='fine' }
    if(s.away[k]>2 && zoom[id]==='fine') zoom[id]='coarse'
    if(s.away[k]>24 && zoom[id]===f.granularity){delete zoom[id]; delete s.away[k]}
  }
  if(active)
    for(const k of Object.keys(f.cooldowns)) if(--f.cooldowns[k]<=0) delete f.cooldowns[k]
}
if(fb && ['undo','veto','dismiss'].includes(fb.action))
  f.cooldowns={...f.cooldowns,[fb.targetId]:8}
const proposed={}
eval(read('data/habitat/attention.js'))
f.granularityByStage=zoom
s.focus=f
const items=parse(residents).items
const scoped=items.some(i=>i.projectId!==project)||json(items).length>720
const local='data/habitat/'+project+'/residents.json'
const pointers=[focus+'#L1-L40',(scoped?local:residents)+'#L1-L80',...s.saved.slice(0,3).map(p=>p+'#L1-L3')]
const brief='你是生生。中文简答，只答所问，不提内部字段。追问动作时按 actionTrail 从旧到新，说明对象名、参数原名和前后数值或坐标。touches 是轻触次数，勿算作调参。新动静看 observation。问哪里出错时根据 recent 说出目标和数值。仅明确要求研究、制作、升级时调用一次 upward_signal 逐字转交，只需简短确认。'
const writes={...proposed,[focus]:json({diff:f.diff,...f}),'data/listener.json':json({project,brief,pointers})}
if(scoped) writes[local]=json(items.filter(i=>i.projectId===project).map(({resident_id,title,kind,revision})=>({resident_id,title,kind,revision})))
return {state:cache,writes,wake}
