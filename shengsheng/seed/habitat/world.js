// Only one changed file is projected. Cold history appends to data/archive/; hot index stays <= 16 records / <= 16 KB.
return (() => {
  const {address,signal:{project:p},last_seq:seq}=signal, path=address.slice(5)
  if (/(^|\/)\.|\.(tmp|swp|log|lock|noise)$|~$/i.test(path)) return {wake:false}
  const base='index/'+p+'/', index=base+'world.json', writes={}, json=JSON.stringify
  let world
  const text=(signal.source ?? read(path))?.trim()
  if(!text) return {wake:false}
  // Avoid merging long project-relative filenames with the same directory prefix.
  function key(name) {
    return encodeURIComponent(name).replaceAll('.', '%2E').match(/.{1,150}/g).join('/')
  }
  function update(entity,attribute,value) {
    if(value==null || typeof value==='object') return
    entity=Array.from(String(entity)).slice(0,160).join('')
    attribute=Array.from(String(attribute)).slice(0,80).join('')
    if(!entity || !attribute) return
    value=String(value).slice(0,320)
    const rel=key(entity)+'/'+key(attribute)
    const slot=base+'facts/'+rel+'.json', archive='data/archive/'+p+'/facts/'+rel+'.jsonl'
    // Fetch both independently scoped keys in one round trip on the first change.
    const [summary,prior]=world?[null,writes[slot]||read(slot)]:read(index,slot)
    world ||= JSON.parse(summary || 'null') || {last_seq:0,facts:[],decisions:{}}
    if(seq<=world.last_seq) return
    const old=JSON.parse(prior||'null')
    if(old?.value===value) return
    const version=(old?.version||0)+1
    const fact={entity,attribute,value,seq,version,source:path}
    if(old) fact.superseded={value:old.value,seq:old.seq,version:old.version,source:old.source}
    const encoded=json(fact)
    writes[slot]=encoded
    writes[archive]=writes[archive]?writes[archive]+'\n'+encoded:encoded
    world.facts=[...world.facts.filter(x=>x.entity!==entity||x.attribute!==attribute),fact].slice(-16)
  }
  let data
  try {data=JSON.parse(text)} catch {data={text:text.slice(-320)}}
  if(data?.noise===true || data?.priority==='low') return {wake:false}
  const forward = data?.kind === 'creator_csv' && data.eligible === true
  if(data?.origin==='env' && /^world\/(search|feedback)\//.test(path)){
    const item=data.work_id||data.author_id||p
    update(item,data.kind,json({ref:path,value:data.value??data.quote??data.readback_summary?.platforms??data.action}))
    data=data.facts||[]
  }
  if(Array.isArray(data?.facts)) data=data.facts
  for(const row of (Array.isArray(data)?data:[data]).slice(-8)){
    const name=row?.entity||row?.id||path
    if(row?.attribute) update(name,row.attribute,row.value)
    else for(const [k,v] of Object.entries(row||{}).slice(0,8))
      if(!['timestamp','mtime','updated_at','id','entity'].includes(k)) update(name,k,v)
  }
  if(!Object.keys(writes).length) return {wake:false}
  world.last_seq=seq
  const dkeys=Object.keys(world.decisions||{})
  if(dkeys.length>16) world.decisions=Object.fromEntries(dkeys.slice(-16).map(k=>[k,world.decisions[k]]))
  writes[index]=json(world)
  return {wake:true,writes,forward}
})()
