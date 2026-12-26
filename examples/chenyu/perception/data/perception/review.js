// A read is not a useful outcome. Neither silence nor an unconsumed proposal is a rejection.
const config = params;
const {history, seq} = params.start && !state?.channels ? {history:[], seq:0} : JSON.parse(read(root + "state.json"));
const since = params.restore ? seq : state?.since ?? 0;
function account(name) {
  const trials = history.filter(h => h.action?.channel === name && h.evidence.seq > since);
  const rows = trials.filter(h => h.action.read);
  const count = result => rows.filter(h => h.result === result).length;
  return {proposed:trials.length, read:rows.length, kept:count("keep"), undone:count("undo"), corrected:count("checking")};
}
const repeat = account("repeat"), help = account("help");
const ineffective = repeat.undone + repeat.corrected >= config.minRejected && !repeat.kept;
const paused = !params.restore && config.learn && (ineffective || state?.channels?.repeat?.enabled === false);
const channels = {
  repeat:{...repeat, enabled:!paused, reason:since && !repeat.proposed ? "restored" :
    paused ? "rejected_without_retention" : ineffective ? "frozen" : "insufficient_negative_evidence"},
  help:{...help, enabled:true, reason:"explicit_request"}
};
return {channels, since, readsAtLastAudit:params.reads ?? state?.readsAtLastAudit};
