// Installation supplies the project root. Only the currently open episode can issue a proposal.
const pointer = root + "state.json";
const {pending, prediction, evidence} = JSON.parse(read(pointer));
const issued = state?.issued;
const quiet = reason => ({action:"quiet", reason, issued});
if (!pending || pending.id !== evidence?.id) return quiet("no_current_request");
if (pending.id === issued?.id) return quiet("already_issued");
if (pending.channel === "repeat") {
  if (prediction?.id !== pending.id || prediction.at >= pending.at) return quiet("missing_prior_window");
  const enabled = params.enabled ?? JSON.parse(read(root + "review.json")).channels?.repeat?.enabled;
  if (enabled === 0 || enabled === false) return quiet("suspended");
}

const proposal = {...pending, scope:evidence.scope, pointer};
return {
  action:"compare", ...proposal, issued:proposal,
  interpretation:pending.channel === "help" ? "requested" : "possibly_stuck",
  prediction, evidence,
  expect:["keep", "undo", "checking", "continue", "complete"],
  reversible:true
};
