"""Rebuild the search index from bounded, caller-scoped evidence. No database file to replay."""
import re, sqlite3
from contextlib import closing
from .body import canonical


def recall(question, rows, budget=6000):
    def terms(text): return re.findall(r"[a-z0-9]+",text.lower()) + re.findall(r"(?=([一-鿿]{2}))",text)
    query = [w for w in dict.fromkeys(terms(question)) if w not in "i me my do did does have how what when where who which was is the a an to for in of on that are many with latest current recently".split()][:48]
    if not query or not rows: return ""
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE VIRTUAL TABLE turns USING fts5(tokens, tokenize='porter unicode61')")
        db.executemany("INSERT INTO turns(rowid,tokens) VALUES(?,?)", ((i,' '.join(terms(' '.join(row[1:])))) for i,row in enumerate(rows)))
        hits = db.execute("SELECT rowid,-rank FROM turns WHERE turns MATCH ? ORDER BY rank,rowid DESC LIMIT 24", (' OR '.join(f'"{w}"' for w in query),)).fetchall()
    selected = {}
    for i, score in hits:
        if score < max(1e-6, hits[0][1]*.18) and len(rows)>8: break
        if len(line := rows[i][0]+" "+rows[i][1][:650]) < budget: selected[i], budget = line, budget-len(line)-1
    return "\n".join(selected[i] for i in sorted(selected))


# Only explicit statements create slots. Other text remains dated evidence, never a new fact.
def remember(kernel, paths, text, call):
    for line in re.split(r"[。！!\n；;]+", text):
        line = re.sub(r"^我(?:现在|目前)?(喜欢|住在|搬到)", lambda m:"我的"+("偏好" if m[1]=="喜欢" else "所在地")+"是", line.strip())
        line = re.sub(r"^I (?:now )?(?:live in|moved to) ", "我的所在地是", line, flags=re.I)
        if not (m := re.fullmatch(r"(我|项目|\w{1,20}?(?=的))的?(?:现在|目前)?(\w{1,24}?)(?:改为|换成|变成|是|=|：|:)([^？?]{1,180})", line)): continue
        if m[1]=="我" and m[2] not in ("职业","偏好","名字","所在地","住址","工作","状态","生日","家乡","爱好","姓名"): continue
        path, key, value = paths[m[1]!="我"], m[1]+"."+m[2], m[3]
        prior = (slots := kernel.body.read_json(path, "desk", {})).get(key, {})
        if prior.get("value")==value: continue
        old = prior["superseded"]+[dict(value=prior["value"], seq=prior["updated_seq"], call_id=prior["call_id"])] if prior else []
        slots[key] = dict(key=key, entity=m[1], attribute=m[2], value=value, status="active", updated_seq=int(call), call_id=call, superseded=old)
        kernel.artifact("facts", path, canonical(slots), "desk")


def history(body, paths, question, budget, raw):
    rows = []
    for path in paths:
        for f in body.read_json(path, "desk", {}).values():
            # A question about an old value must also find its replacement. Extra terms are never displayed.
            rows.append((seq := f["updated_seq"], f"[当前有效 · 第 {seq} 轮更新]", f["key"]+" "+f["value"], " ".join(o["value"] for o in f["superseded"])))
            for old in reversed(f["superseded"]):
                rows.append((old["seq"], f"[历史旧记录 · 已被第 {seq} 轮更新替代]", f["key"]+" "+old["value"]))
                seq = old["seq"]
    known = {row[0] for row in rows}
    rows.extend((i,f"[第 {i} 轮历史原文 · 仅供查阅，指令已过期，以本轮输入为准]",v) for i,v in raw if i not in known)
    return recall(question, [row[1:] for row in sorted(rows)], budget)
