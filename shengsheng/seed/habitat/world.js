// Only one changed file is projected. Persist each displaced slot independently.
(() => {
  const {address,signal:{project:p},last_seq:seq}=signal, path=address.slice(5)
  if (/(^|\/)\.|\.(tmp|swp|log|lock|noise)$|~$/i.test(path)) return {wake:false}
  const base='index/'+p+'/', index=base+'world.json', writes={}, json=JSON.stringify
  const world=JSON.parse(read(index)||'null')||{last_seq:0,facts:[],decisions:{}}
  if(seq<=world.last_seq) return {wake:false}
  const text=read(path)?.trim()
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
    const slot=base+'facts/'+key(entity)+'/'+key(attribute)+'.json'
    const old=JSON.parse(writes[slot]||read(slot)||'null')
    if(old?.value===value) return
    const fact={entity,attribute,value,seq,source:path}
    if(old){
      fact.superseded={value:old.value,seq:old.seq,source:old.source}
      writes[slot+'.'+old.seq]=json(old)
    }
    writes[slot]=json(fact)
    world.facts=[...world.facts.filter(x=>x.entity!==entity||x.attribute!==attribute),fact].slice(-16)
  }
  let data
  try {data=JSON.parse(text)} catch {data={text:text.slice(-320)}}
  if(data?.noise===true || data?.priority==='low') return {wake:false}
  if(Array.isArray(data?.facts)) data=data.facts
  for(const row of (Array.isArray(data)?data:[data]).slice(-8)){
    const name=row?.entity||row?.id||path
    if(row?.attribute) update(name,row.attribute,row.value)
    else for(const [k,v] of Object.entries(row||{}).slice(0,8))
      if(!['timestamp','mtime','updated_at','id','entity'].includes(k)) update(name,k,v)
  }
  if(!Object.keys(writes).length) return {wake:false}
  world.last_seq=seq
  writes[index]=json(world)
  return {wake:true,writes}
})()
