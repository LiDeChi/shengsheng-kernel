from dataclasses import asdict
import json
from pathlib import Path
import tempfile
import unittest

from examples.layers import Evidence, Record, terms
from shengsheng.kernel import Kernel
from shengsheng.models import EchoModel
from shengsheng.replay import replay_all
from .memory import resolve
from .score import compare, letter
from .agents import SYSTEMS, rankers
from .tasks import own


class SourceTests(unittest.TestCase):
    def test_versions_are_scoped_and_ties_survive(self):
        rows=[Record('a','evidence A1','book',1,'a'),Record('b','evidence B1','book',1,'b'),
              Record('c','evidence A2','book',2,'a'),Record('d','evidence A2 conflict','book',2,'a')]
        e=Evidence(rows[::-1])
        self.assertEqual({r.ref for r in e.select('evidence')},{'b','c','d'})
        self.assertEqual({r.ref for r in e.select('evidence',scope='a')},{'c','d'})
        self.assertEqual(e.select('unrelated'),[])
        self.assertEqual(e.select('evidence',chars=1),[])

    def test_replay_preserves_raw_bytes_while_listener_sees_only_granted_lines(self):
        old=Record('old','never disclose this old record','id',1)
        current=Record('now','陈隅\n引用\u2028换行\r\n\x85 archive','id',2)
        other=Record('other','archive in another workspace',scope='elsewhere')
        e=Evidence([old,current,other])
        with tempfile.TemporaryDirectory() as root:
            m=EchoModel()
            k=Kernel(root,m)
            k.init()
            e.ask(k,'one task','archive',scope='')
            self.assertEqual([x['content'] for x in m.last],['one task',current.line(),'archive'])
            self.assertEqual(e.expand(k,'old'),asdict(old))
            self.assertEqual(e.expand(k,'now'),asdict(current))
            self.assertEqual(len(e.raw.splitlines()),3)
            with self.assertRaises(ValueError): e.attach(k,'new',[])
            self.assertEqual(replay_all(k),dict(calls=1,failed=[],log_chain_ok=True))
            k.body.write(e.path,b'changed','designer')
            with self.assertRaises(ValueError): e.expand(k,'now')
            self.assertFalse(replay_all(k)['failed'])

    def test_invalid_source_ids_and_limits(self):
        for rows in [[Record('a','1'),Record('a','2')],[Record('','x')],[Record('a','v',version=-1)]]:
            with self.assertRaises(ValueError): Evidence(rows)
        with self.assertRaises(ValueError): Evidence([]).select('query',0)
        self.assertIn('陈隅',terms('看陈隅写作'))

    def test_new_seed_preserves_schema_but_changes_episodes(self):
        batch=list(own('check-holdout'))
        self.assertEqual(len(batch),64)
        self.assertEqual(len({c.name for c in batch}),64)
        self.assertNotEqual(batch,list(own()))
        self.assertEqual(batch,list(own('check-holdout')))
        for c in batch:
            self.assertEqual(set(asdict(c.item)),{'query','prompt','records'})
            record,=[r for r in c.item.records if r.ref==c.support]
            same=[r for r in c.item.records if r.key==record.key]
            self.assertEqual(max(r.version for r in same),record.version)
            self.assertIn('('+c.answer+') '+record.text.split(': ')[1],c.item.query)
            if c.group=='late': self.assertNotEqual(same[-1].ref,c.support)

    def test_same_authorized_data_for_every_policy(self):
        case=next(own('sample'))
        idx,rank=rankers(case.item.records)
        for name in SYSTEMS:
            selected=rank(name,case.item.query,3)
            self.assertTrue(0<len(selected)<=3)
            self.assertTrue(set(selected)<=set(idx.rows))


class ScoringTests(unittest.TestCase):
    def test_letter_does_not_accept_multiple_guesses(self):
        for t in ['A', '(A)','A.',' A\n']:
            self.assertEqual(letter(t),'A')
        for t in ['A or B','ABC','(B','B)', 'a', '']:
            self.assertEqual(letter(t),'')
        self.assertEqual(letter('(C) choice',True),'C')

    def test_all_wrong_is_never_counted_as_strict_wins(self):
        rows=[dict(group='one',agents={s:dict(success=False) for s in SYSTEMS})]
        c=compare(rows)
        for pair in c['pairs'].values():
            self.assertEqual(pair['strict'],0)
            self.assertEqual(pair['both_failed'],1)
            self.assertEqual(pair['win_share'],50)
            self.assertIsNone(pair['non_tie'])
        self.assertIsNone(c['relative_pct'])

    def test_paired_resampling_and_best_opponent(self):
        rows=[dict(group=i%2,agents={s:dict(success=x) for s,x in zip(SYSTEMS,v)})
              for i,v in enumerate([[1,1,0,1],[1,0,0,1],[0,1,0,1],[1,0,1,0]])]
        stats=compare(rows)
        self.assertEqual(stats['gap_pp'],0)
        self.assertEqual(stats['best_opponent'],'pi')
        self.assertEqual(stats['pairs']['langchain']['win_share'],62.5)
        self.assertEqual(compare(rows,cluster=True)['pairs']['pi']['ties'],2)
        self.assertEqual(compare(rows),stats)

    def test_malformed_evidence_is_not_a_partial_success(self):
        ids={'D2:1','D2:10'}
        self.assertEqual(resolve(['D2:01; D2:10'],ids),ids)
        for e in [[],['D2:1','D9:99'],['D2:1','D'],['D2:1 garbage']]:
            self.assertIsNone(resolve(e,ids))


class HandoffTests(unittest.TestCase):
    def test_named_lookup_without_keyword_overlap_preserves_disagreement(self):
        from examples.layers.__main__ import project
        records=[Record('1','first','K',2),Record('2','second','K',2),Record('3','late','K',1)]
        index=Evidence(records)
        self.assertEqual(project(index,'unrelated','K',k=2,chars=500),records[:2])
        self.assertEqual(project(index,'first',None,k=2,chars=500),records[:2])
        self.assertEqual(project(index,'first','other',k=2,chars=500),[])
        for k,chars in [(2,10),(1,500)]:
            with self.assertRaises(ValueError):
                project(index,'first','K',k=k,chars=chars)

    def test_external_batch_rejects_guesses_about_missing_ids_and_costs(self):
        from .exchange import read_answers
        case=next(own('handoff'))
        items={'x':(case,{})}
        row=dict(id='x',refs=[case.support],text='B',agent='a',model='m',input_tokens=10,output_tokens=1)
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'replies.jsonl'
            path.write_text(json.dumps(row))
            self.assertEqual(read_answers(path,items)['x'],row)
            for change in (dict(id='unknown'),dict(refs=['wrong']),dict(refs=row['refs']*2),
                           dict(input_tokens=0),dict(output_tokens=6),dict(output_tokens=True)):
                path.write_text(json.dumps({**row,**change}))
                with self.assertRaises(ValueError): read_answers(path,items)
            for batch in ([],[row,row]):
                path.write_text('\n'.join(map(json.dumps,batch)))
                with self.assertRaises(ValueError): read_answers(path,items)

    def test_lookup_has_no_access_to_labels(self):
        from .lookup import select
        batch=list(own('independent'))
        self.assertEqual([select(c.item)[0].ref for c in batch],[c.support for c in batch])


class QualityChecks(unittest.TestCase):
    def test_marker_is_secondary_and_does_not_complete_an_unfinished_token(self):
        from .diagnosis import marked
        for msg in ('**(D) value**','(D) word',' D. word'):
            self.assertEqual(marked(msg),'D')
            self.assertEqual(letter(msg),'')
        for msg in ('**(', '(D','D or C','(D) or (A)', 'Answer = D','?','DC'):
            self.assertEqual(marked(msg),'')

    def test_trial_digest_and_duplicate_rejection(self):
        from .reader import summarize,trial_id,versions
        with tempfile.TemporaryDirectory() as root:
            path=Path(root)/'r.json'
            item=dict(trial='1'*32,version=trial_id(),article=versions()[1],answers=[1,2,0,1,2])
            path.write_text(json.dumps(item))
            values=summarize([path])
            self.assertEqual(values['control']['transfer_both'],1)
            self.assertEqual(values['final']['n'],0)
            with self.assertRaises(ValueError): summarize([path,path])
            path.write_text(json.dumps({**item,'answers':[1]}))
            with self.assertRaises(ValueError): summarize([path])

    def test_exact_key_projection_matches_simple_control(self):
        from examples.layers.__main__ import project
        from .lookup import select
        for c in own('projection'):
            same=select(c.item)
            e=Evidence(c.item.records)
            self.assertEqual(tuple(project(e,c.item.query,same[0].key,k=3,chars=6000)),same)

    def test_missing_paired_observation_blocks_scoring(self):
        from .score import decisions
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as d,patch('research.score.plan',return_value=([None],{})):
            path=Path(d)
            (path/'lock.json').write_text('{}')
            (path/'decisions.jsonl').write_text('')
            with self.assertRaisesRegex(ValueError,'incomplete paired experiment'):
                decisions(None,None,path)
