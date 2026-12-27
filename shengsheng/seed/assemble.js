// paired data/identity.md data/habitat/residents.json data/habitat/focus.json wake/signal.json wake/triggers.json data/habitat/context.js
const project=trigger.project, json=JSON.stringify, order=trigger.reasons[0]?.signal
const load=(path,fallback)=>JSON.parse((snapshot[path]??view_file(path))||'null')||fallback
const rules=params.channels||{}
const ledger=load('data/habitat/residents.json',{})
const residents=(ledger.items||[]).filter(r=>r.projectId===project)
const lens=load('data/habitat/focus.json',{})
const local=load('wake/signal.json',{})['p:'+project]||{}
const focus=(lens.projectId===project?lens:local.focus)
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
if (trigger.paper && (!trigger.unified||order?.upward_signal||order?.component||order?.favorite)) {
  const explicit=trigger.reasons.some(r=>r.signal?.upward_signal)
  const creative=trigger.reasons.some(r=>r.signal?.component)
  const stalled=focus?.recent?.slice().reverse().find(e=>e.type==='retry_loop')
  const followup=stalled?('practice-'+stalled.stageId+'-'+stalled.target).slice(0,96):null
  const task=!creative&&!explicit?'只整理收藏和记忆，不交付作品。':explicit?'作品创作与修改一律用 stage_work，应用和工作台沿用 stageId=studio-app，邀请收藏角色也一样。只在明确要升级常驻对象时逐个调用 evolve_resident，沿用 resident_id。':
    '针对卡住的步骤用 stage_work 做独立练习。' + (followup?'本练习 stageId 为 '+followup:'')
  messages.push({role:'system',content:task+'用 intent、setting 说明目的、画面和玩法。角色和物件用英文标识，沿用 object_id。'})
  messages[0].content=messages[0].content.slice(0,300-messages[1].content.length)
}
if(trigger.unified) eval(snapshot['data/habitat/context.js'])
add('已钉住的常驻',residents.map(({resident_id,title,kind,object_id,revision,bindings})=>({resident_id,title,kind,object_id,revision,bindings})),'workspace',3200)
if (!trigger.paper) add('外观',ledger.appearance,'environment',160)
add('收藏与笔记',{favorites,notes},'memory',2400)
const context=order?.focus||(!trigger.paper||!focus?focus:{activeStageId:focus.activeStageId,diff:focus.diff,pins:focus.pins,
  recent:focus.recent?.slice(-2),observation:focus.observation,move:focus.move})
add('当前焦点',context,'component',1600)
if (!trigger.paper) add('触发器',load('wake/triggers.json',[]).filter(t=>t.enabled!==false).slice(-6),'history',600)
if (!trigger.paper||trigger.unified){
const totals=Object.fromEntries(Object.entries(costs).filter(([k])=>k!=='files')
  .map(([k,{count,prompt_tokens,completion_tokens,wall_ms}])=>[k,{count,prompt_tokens,completion_tokens,ms:Math.round(wall_ms)}]))
totals.files=Object.fromEntries(Object.entries(costs.files).slice(-8))
add('资源消耗 ledger_summary',totals,'tools',1200)
}
add('反馈',trigger.feedback,'interactions',240)
if(order?.user) add('创作原文',[order.user,order.invariants],null,1200)
add('请求',requests,null,2200)
return messages
