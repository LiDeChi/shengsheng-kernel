"""Render the paired evidence offline. No task text, user files or hosted assets in this page."""
import argparse
import csv
import json
from pathlib import Path

NAMES={'shengsheng':'生生','langchain':'LangChain','openai_sdk':'OpenAI SDK','pi':'Pi','lookup':'LangChain 查表'}
TITLES={'updates':'自建更新任务','bbh':'BBH 子集','bfcl_route':'BFCL 路由','locomo_retrieval':'LoCoMo 检索','matched':'等候选数复核'}


def read(out,name):
    return json.loads((out/name).read_text())


def lines(out,name):
    return [json.loads(l) for l in (out/name).read_text().splitlines()]


def bundle(out):
    results=read(out,'results.json')
    results['matched']=read(out,'balanced.json')
    results['depth']=read(out,'depth.json')
    results['audit']=read(out,'audit.json')
    results['option_check']=read(out,'option-check.json')
    pi_corrected={r['id']:r['text'] for r in lines(out,'pi-controlled.jsonl')}
    option_rows={r['id']:r for suite,batch in read(out,'option-rows.json').items() if suite!='matched' for r in batch}
    if results['depth']['depths']['5']['any_hit']!=results['locomo_retrieval']['by_agent']['shengsheng']['correct']:
        raise ValueError('depth study changed the frozen top five')
    results['lookup']=read(out,'lookup.json')
    raw=lines(out,'decisions.jsonl')+lines(out,'lookup.jsonl')
    answers={(row['id'],row['agent']):row for row in raw}
    cases=lines(out,'graded.jsonl')
    if len(answers)!=len(raw) or len(cases)!=len({r['id'] for r in cases}):
        raise ValueError('duplicate result')
    if sum(results[s]['n'] for s in ('updates','bbh','bfcl_route'))!=len(cases):
        raise ValueError('missing results')
    for case in cases:
        case['pi_corrected']=pi_corrected[case['id']]
        case['diagnostic']=option_rows[case['id']]['agents']
        if case['suite']=='updates':
            control=answers[case['id'],'lookup']
            from .score import letter
            choice=letter(control['text'])
            hit=case['support'] in control['refs']
            case['agents']['lookup']=dict(choice=choice,action=choice==case['target'],hit=hit,
                                          success=hit and choice==case['target'])
        for name,a in case['agents'].items():
            r=answers.pop((case['id'],name))
            for k in ['text','refs','input_tokens','output_tokens']:
                a[k]=r[k]
    if answers: raise ValueError('orphan predictions')
    for suite in ['updates','bbh','bfcl_route']:
        subset=[r for r in cases if r['suite']==suite]
        for name in subset[0]['agents']:
            r=results['lookup' if name=='lookup' else suite]
            if sum(c['agents'][name]['success'] for c in subset)!=r['by_agent'][name]['correct']:
                raise ValueError('aggregate disagrees with cases')
    return dict(results=results,names=NAMES,titles=TITLES,ablation=read(out,'ablation.json'),
                cases=cases,seed=read(out,'lock.json')['seed'])


def export(data,dest):
    from .reader import render
    dest.mkdir(parents=True,exist_ok=True)
    render(dest/"匿名试读.html")
    template=Path(__file__).with_name('report.html').read_text()
    blob=json.dumps(data,ensure_ascii=False,separators=(',',':')).replace('<',r'\u003c')
    (dest/'实验报告.html').write_text(template.replace('__STUDY_JSON__',blob))
    with (dest/'逐题结果.csv').open('w',encoding='utf-8-sig',newline='') as f:
        w=csv.writer(f)
        w.writerow(['任务','分组','题号','配置','目标','判定字母','依据 ID','送入的记录 ID',
                    '动作正确','依据到达','通过','输入 token','输出 token','诊断选项含Pi复跑','诊断通过'])
        for r in data['cases']:
            for s,a in r['agents'].items():
                w.writerow([TITLES[r['suite']],r['group'],r['id'],NAMES[s],r['target'],a['choice'],
                            r['support'],' '.join(a['refs']),int(a['action']),int(a['hit']) if r['support'] else '',
                            int(a['success']),a['input_tokens'],a['output_tokens'],r['diagnostic'][s]['choice'],int(r['diagnostic'][s]['success'])])


if __name__=='__main__':
    p=argparse.ArgumentParser()
    p.add_argument('study',type=Path)
    p.add_argument('dest',type=Path)
    opt=p.parse_args()
    export(bundle(opt.study),opt.dest)
