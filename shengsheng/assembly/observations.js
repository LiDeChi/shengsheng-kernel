// 仅选择本次获准的记录。每项为原序号、分数、最多读取字符数。
const sources = JSON.parse(view_file("desk/current.json")).sources || {};
const observations = {};
for (const [name, rule] of Object.entries(channels)) {
  if (rule.capture === "off" || rule.delivery === "off") continue;
  const items = sources[name] || [];
  const start = Math.max(0, items.length - rule.window);
  const picks = [];
  for (let i = start; i < items.length; ++i) {
    const rank = 100 * (i + 1 - start) / (items.length - start);
    // 与旧记录相同，恰好一半时舍入到偶数。
    const score = rank % 1 === .5 ? Math.round(rank / 2) * 2 : Math.round(rank);
    picks.push([i + 1, score, rule.delivery === "brief" ? 80 : null]);
  }
  observations[name] = rule.order === "newest" ? picks.reverse() : picks;
}
return {observations};
