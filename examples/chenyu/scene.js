// Installed inside Freestyle's existing isolated env-stage. All copy is text.
const el = (tag, value, parent = api.root) => {
  const node = document.createElement(tag);
  node.textContent = value;
  parent.append(node);
  return node;
};
api.root.style.cssText = 'display:block;max-width:66ch;margin:auto;line-height:1.8;overflow-wrap:anywhere';
const [title, ...paragraphs] = article.trim().split(/\n\s*\n/);
el("small", "陈隅   ·   " + edition + "   /   阿根廷 2001—2002");
el("h2", title.replace(/^#\s*/, ""));
const bar = el("nav", "");
bar.setAttribute("aria-label", "查档与阅读反馈");
bar.style.cssText = 'display:flex;flex-wrap:wrap;gap:.4em';
const note = el("p", "点开两道法令的摘记，或直接读下去。");
note.setAttribute("aria-live","polite");
for (const obj of api.objects) {
  const button = el("button", obj.name, bar);
  button.type = "button";
  button.className = "py-btn";
  button.dataset.objectId = obj.object_id;
  button.onclick = () => {
    for (const sibling of bar.children) sibling.setAttribute("aria-pressed", String(button===sibling));
    note.textContent = obj.roleSummary;
  };
}
for (const paragraph of paragraphs) el("p", paragraph.replace(/\[([^\]]+)\]\(https:\/\/[^)]+\)/g,"$1"));
el("small", "文中付款为假设。查档依据为阿根廷政府第 1570/2001 号与第 214/2002 号法令颁布时原文。");
