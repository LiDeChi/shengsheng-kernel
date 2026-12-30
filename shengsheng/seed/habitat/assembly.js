// 本作者只拿到本次委托的材料，无身体、事件日志或书案读取接口。
// 可删减或重排。反馈不足以改变环境时可返回 {adjust:false, reason:"..."}。
const {prompt, materials} = signal;
if (!materials) return {text:prompt};
const {measurements, ...chosen} = materials;
if (!measurements) return {text:prompt+"\n"+JSON.stringify(chosen)};
const {metric, mean, threshold} = measurements;
const assessment = {metric, mean, threshold, reached:mean >= threshold};
return {text:prompt+"\n"+JSON.stringify({...chosen, assessment}), assessment};
