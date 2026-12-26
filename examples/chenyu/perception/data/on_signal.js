const x = signal, p = x.project, local = x.stage;
if (!p || (!local && !x.component?.some(w => w.kind === "stage") && !x.layout_feedback))
  return {wake: !!x.upward_signal || x.kind === "timer"};
if (local && !local.objects?.some(o => o.triggers > 0)) return {wake:false};
const dir = "data/perception/", root = dir + "p-" + p + "/";
const config = JSON.parse(read(dir + "policy.json")), writes = {};
const fresh = !state?.[root], load = key => fresh ? {} : JSON.parse(read(root + key + ".json"));
const s = fresh ? config.initial : load("state");
const adopted = s.pending && load("adopted");
const issued = s.pending && (adopted.id === s.pending.id ? adopted : load("decision").issued);
if (fresh) for (let name of ["decision", "review"]) {
  writes[root + name + ".js"] = "const root=" + JSON.stringify(root) + ";\n" + read(dir + name + ".js");
  writes[root + name + ".json"] = "{}";
}
if (fresh) writes[root + "adopted.json"] = "{}";
let wake = false, retract = false;
function finish(at, result, e) {
  const action = issued?.id === e.id ? {...issued, read:adopted === issued} : null;
  if (action && config.retract && ["undo","checking"].includes(result)) retract = true;
  if (config.learn && (result === "checking" || action?.channel === "repeat" && ["keep","undo"].includes(result)))
    s.calibration[e.scope] = result;
  s.history.push({at, result, prediction:s.prediction, evidence:e, action, after:s.calibration[e.scope]});
  s.history = s.history.slice(-config.history);
  s.pending = s.prediction = s.evidence = null;
  wake = false;
}
const f = x.layout_feedback;
if (f && issued && f.targetId === issued.id && issued.id === s.evidence?.id &&
    ["keep", "undo"].includes(f.action)) finish(null, f.action, s.evidence);
for (let w of local ? [local] : x.component || []) {
  if (w.kind !== "stage" || !(local ? w.objects : w.events)?.length) continue;
  const events = local ? w.objects.filter(o => o.triggers > 0).map(o => o.object_id)
    : w.events.map(e => e.type === "interact" ? e.target : e.type);
  const has = e => events.includes(e);
  const a = has("source_a"), b = has("source_b"), help = has("help");
  const result = config.outcomes.find(has);
  if (!a && !b && !help && !result && !has("retry_loop") && !has("hesitation")) continue;
  const scope = JSON.stringify(local ? [w.id, w.hash] : [w.stageId, w.revision, w.events[0].scene]);
  if (!local && w.events.some(e => e.scene !== w.events[0].scene)) continue;
  const at = w.at;
  if (!Number.isSafeInteger(at) || at <= s.times[scope]) continue;
  s.times[scope] = at;
  let e = s.evidence;
  if (e && (scope !== e.scope || at - e.at > config.gapMs)) {
    finish(at, "unobserved", e);
    e = null;
  }
  if (result) {
    if (e) finish(at, result, e);
    continue;
  }
  if (!e) {
    if (!a && !b && !help) continue;
    const id = "compare-" + (++s.seq);
    e = s.evidence = {id, seq:s.seq, scope, at, pairs:0, windows:0};
    const prior = config.learn && s.calibration[scope] || "uncertain";
    s.prediction = help ? null : {id, at, scope, expected:config.expected, prior};
    if (s.prediction) writes[root + "forecast.json"] = JSON.stringify(s.prediction);
  }
  e.at = at;
  e.windows++;
  if (has("retry_loop")) e.retry = at;
  if (has("hesitation")) e.hesitation = at;
  if (help) {
    e.help = at;
    if (s.pending && issued?.id !== e.id) s.pending.channel = "help";
  }
  if (a || b) {
    const one = a === b ? null : a ? "a" : "b";
    if (!one || e.last && e.last !== one) e.pairs++;
    e.last = one;
  }
  const ready = e.pairs >= config.pairs || e.pairs && at > s.prediction?.at && has("retry_loop");
  if (!s.pending && (help || ready && !["checking","undo"].includes(s.prediction?.prior)
      && load("review").channels?.repeat?.enabled !== false)) {
    s.pending = {id:e.id, at, channel:help ? "help" : "repeat"};
    wake = true;
  }
}
writes[root + "state.json"] = JSON.stringify(s);
return {state:{...state,[root]:true}, writes, wake:wake || retract};
