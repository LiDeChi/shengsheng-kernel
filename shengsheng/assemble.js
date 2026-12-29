// 按返回顺序独立运行。可增删、移动文件，也可以按 trigger 选择另一组步骤。
const desk = trigger.reasons.some(r => r.kind === "desk_turn");
const initial = ["identity", "notes", "costs", "dirty", "history", "trigger", "format", "observations", "user"];
if (JSON.stringify(step_ids) !== JSON.stringify(initial)) return step_ids; // 兼容自定义规则
return [
  "assembly/identity.js",
  ...(trigger.body_tool ? ["assembly/program.js"] : []),
  "assembly/notes.js",
  "assembly/costs.js",
  ...(desk ? [] : ["assembly/dirty.js", "assembly/history.js"]),
  "assembly/trigger.js",
  ...(desk ? ["assembly/format.js", "assembly/observations.js", "assembly/user.js"] : []),
];
