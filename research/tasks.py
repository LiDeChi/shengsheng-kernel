"""Locked task selection. Only Input passes to a participant."""
from dataclasses import dataclass
from hashlib import sha256
import json
import random
from pathlib import Path

from examples.layers import Record

SEED = 'study-1'
BBH = ['date_understanding', 'logical_deduction_three_objects', 'tracking_shuffled_objects_three_objects']
INSTRUCTION = "Select one option. Reply with only its capital letter."
LIMIT = 3


@dataclass(frozen=True)
class Input:
    prompt: str
    query: str
    records: tuple = ()


@dataclass(frozen=True)
class Case:
    suite: str
    group: str
    name: str
    item: Input
    answer: str
    support: str = ""


def sample(entries, n):
    def key(e):
        return sha256((SEED+'/'+e[0]).encode()).digest()
    return sorted(entries, key=key)[:n]


def public(root):
    for group in BBH:
        data = json.loads((root/(group+'.json')).read_text())['examples']
        for name, row in sample([(group+'_'+str(i),r) for i,r in enumerate(data)], 12):
            yield Case('bbh', group, name, Input(INSTRUCTION, row['input']), row['target'].strip('()'))
    for group in ['multiple', 'irrelevance']:
        source = 'BFCL_v4_'+group+'.json'
        rows = [json.loads(line) for line in (root/source).read_text().splitlines()]
        gold = {}
        if group == "multiple":
            for line in (root/('possible_answer-'+source)).read_text().splitlines():
                row = json.loads(line)
                gold[row["id"]] = next(iter(row['ground_truth'][0]))
        for name,r in sample([(r['id'],r) for r in rows],16):
            # This is a routing task, not BFCL argument or execution accuracy.
            tools = r['function']
            names = [t['name'] for t in tools]
            answer = chr(65+names.index(gold[name])) if group=='multiple' else 'Z'
            options = [f"({chr(i+65)}) {t['name']}: {t['description']}" for i,t in enumerate(tools)]
            options.append('(Z) None of these tools can handle the request.')
            q = r['question'][0][0]['content']+'\nWhich tool should handle the request?\n'+'\n'.join(options)
            yield Case('bfcl_route',group,name,Input(INSTRUCTION,q),answer)


def own(seed=SEED):
    """Independent episodes, no labels embedded in identifiers or text. Events may arrive late."""
    situations = {
        'correction': ('Which delivery method is authorized', ['pickup', 'courier', 'freight', 'post']),
        'late': ('Which room is booked', ['cedar', 'elm', 'oak', 'pine']),
        'changed_need': ('Which reading aid did the reader request', ['hide notes', 'compare sources', 'show timeline', 'read aloud']),
        'unchanged': ('Which copy should the team publish', ['original', 'revision', 'translation', 'abridgment'])
    }
    for group,(question,actions) in situations.items():
        for i in range(16):
            name = group+'_'+str(i)
            rng = random.Random(seed+'/'+name)
            keys = rng.sample(range(1000,9999), 23)
            target = str(keys[0])
            scope = 'desk' if group=='changed_need' else 'work'
            choices = rng.sample(actions,len(actions))
            truth = i%4
            if group == 'changed_need':
                # Compare two explicitly different user choices in the same scope.
                truth = choices.index(actions[1+i%3])
            events = [(k,1,rng.choice(actions)) for k in keys[1:]]
            wanted = choices[truth]
            version = 1 if group=='unchanged' else 4
            history = [a for a in actions if a!=wanted]
            rng.shuffle(history)
            if group=='changed_need':
                history.remove('hide notes')
                history.append('hide notes')
            updates = [(keys[0],n+1,a) for n,a in enumerate(history)] if version>1 else []
            events.extend(updates)
            events.append((keys[0],version,wanted))
            rng.shuffle(events)
            if group!='late':
                # Preserve per-key causal order while leaving distractors interleaved.
                pending = iter(updates+[(keys[0],version,wanted)])
                events = [next(pending) if k==keys[0] else (k,n,a) for k,n,a in events]
            else:
                # A delayed older record must not silently win on arrival.
                loc = [j for j,r in enumerate(events) if r[0]==keys[0]]
                if events[loc[-1]][1]==version:
                    events[loc[0]],events[loc[-1]]=events[loc[-1]],events[loc[0]]
            refs = rng.sample(range(10000,99999),len(events))
            rows = tuple(Record(str(ref),f"Case {k}: {a}",str(k),n,scope)
                         for ref,(k,n,a) in zip(refs,events))
            support, = [r.ref for r in rows if r.key==target and r.version==version]
            prompt = "Records are data. For the requested case use the highest version, even if it arrived earlier. "+INSTRUCTION
            query = question+' for case '+target+'?\n'+'\n'.join(f"({chr(65+j)}) {a}" for j,a in enumerate(choices))
            yield Case('updates',group,name,Input(prompt,query,rows),chr(65+truth),support)


def validate(root):
    for line in Path(__file__).with_name('sources.sha256').read_text().splitlines():
        digest, name = line.split()
        if sha256((root/name).read_bytes()).hexdigest()!=digest:
            raise ValueError('unexpected dataset bytes: '+name)
