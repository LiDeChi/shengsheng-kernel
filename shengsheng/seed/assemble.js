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
add('常驻',residents,'workspace',3200)
add('外观',ledger.appearance,'environment',160)
add('收藏与笔记',{favorites,notes},'memory',2400)
add('当前焦点',focus,'component',1600)
add('触发器',load('wake/triggers.json',[]).filter(t=>t.enabled!==false).slice(-6),'history',600)
const totals=Object.fromEntries(Object.entries(costs).filter(([k])=>k!=='files')
  .map(([k,{count,prompt_tokens,completion_tokens,wall_ms}])=>[k,{count,prompt_tokens,completion_tokens,ms:Math.round(wall_ms)}]))
totals.files=Object.fromEntries(Object.entries(costs.files).slice(-8))
add('资源消耗',totals,'tools',1200)
add('反馈',trigger.feedback,'interactions',240)
add('请求',requests,null,2200)
return messages
