// paired data/identity.md data/habitat/residents.json data/habitat/focus.json wake/signal.json wake/triggers.json
const project=trigger.project, json=JSON.stringify
const load=(path,fallback)=>JSON.parse((snapshot[path]??view_file(path))||'null')||fallback
const rules=params.channels||{}
const ledger=load('data/habitat/residents.json',{})
const residents=(ledger.items||[]).filter(r=>r.projectId===project)
const lens=load('data/habitat/focus.json',{})
const local=load('wake/signal.json',{})['p:'+project]||{}
const focus=lens.projectId===project?lens:local.focus
const saved=rules.memory?.capture==='off'?[]:local.saved||[]
const favorites=saved.slice(0,8).map(p=>load(p,{})).filter(o=>o.projectId===project)
  .map(({object_id,name,type,source_work,appearance,history_pointer,spec_path})=>
    ({object_id,name,type,source_work,appearance,history_pointer,spec_path}))
const memory=rules.memory||{}
const notes=memory.capture==='off'||!memory.budget?[]:Object.keys(costs.files)
  .filter(path=>path.startsWith('index/')).reverse().slice(0,Math.min(4,memory.window))
  .map(path=>[path,(view_file(path)||'').slice(0,300)])
const requests=trigger.reasons.map(r=>r.signal?.upward_signal||r.signal?.pointer||
  (r.kind==='inbox'?null:r.signal?.component?{stage:r.signal.component[0]?.stageId}:r)).filter(Boolean)
const messages=[]
function add(name,value,channel,limit) {
  const rule=rules[channel]||{}
  if(!value || rule.capture==='off' || rule.delivery==='off') return
  const budget=Math.min(rule.budget??limit,limit)
  if(budget) messages.push({role:'user',content:name+'\n'+json(value).slice(0,budget)})
}
messages.push({role:'system',content:snapshot['data/identity.md'].slice(0,300)})
if (trigger.paper) {
  const explicit=trigger.reasons.some(r=>r.signal?.upward_signal)
  const creative=trigger.reasons.some(r=>r.signal?.component)
  const stalled=focus?.recent?.slice().reverse().find(e=>e.type==='retry_loop')
  const followup=stalled?('practice-'+stalled.stageId+'-'+stalled.target).slice(0,96):null
  const task=!creative&&!explicit?'整理最近的收藏和现场记忆，不调用交付工具。只记一句简短观察。':explicit?'按需先查证。新作品（含收藏客串）用 stage_work。明确要求常驻或升级时，逐项核对已钉清单。每个指定对象都要独立调用一次 evolve_resident，全部并列交付，不能只更新首项。原样复制 resident_id，追加 unread_note 和 state。':
    '针对反复受阻的那一步，主动用 stage_work 做一个独立可操作的微型练习。保持独立练习的稳定标识，投递层处理冷却。' + (followup?'本练习 stageId 为 '+followup:'')
  messages.push({role:'system',content:task+'只派单，不写代码。用 intent、setting 描述目标、画面与玩法，只登记登场的独立角色与可玩物件，场景和操作控件不占角色位。老角色沿用 object_id，标识符用英文。'})
}
add('已钉住的常驻',residents.map(({resident_id,title,kind,object_id,revision,bindings})=>({resident_id,title,kind,object_id,revision,bindings})),'workspace',3200)
if (!trigger.paper) add('外观',ledger.appearance,'environment',160)
add('收藏与笔记',{favorites,notes},'memory',2400)
const context=trigger.paper && focus?{activeStageId:focus.activeStageId,diff:focus.diff,pins:focus.pins,
  recent:focus.recent?.slice(-2),observation:focus.observation,move:focus.move}:focus
add('当前焦点',context,'component',1600)
if (!trigger.paper) add('触发器',load('wake/triggers.json',[]).filter(t=>t.enabled!==false).slice(-6),'history',600)
const totals=Object.fromEntries(Object.entries(costs).filter(([k])=>k!=='files')
  .map(([k,{count,prompt_tokens,completion_tokens,wall_ms}])=>[k,{count,prompt_tokens,completion_tokens,ms:Math.round(wall_ms)}]))
totals.files=Object.fromEntries(Object.entries(costs.files).slice(-8))
if (!trigger.paper) add('资源消耗',totals,'tools',1200)
add('反馈',trigger.feedback,'interactions',240)
add('请求',requests,null,2200)
return messages
