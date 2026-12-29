const totals = Object.create(null);
for (const row of view_ledger()) {
  const t = totals[row.op] || (totals[row.op] = {count: 0, bytes: 0, tokens: 0});
  t.count++;
  t.bytes += row.bytes;
  t.tokens += (row.prompt_tokens || 0) + (row.completion_tokens || 0);
}
return [{role: "user", content: "## 资源消耗\n" + JSON.stringify(totals)}];
