import json
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from bridges.paper_check import decide, facts
from shengsheng.codex import CodexModel
from shengsheng.desk import Desk
from shengsheng.kernel import Kernel
from shengsheng.paper import MAIN_MODEL


class PaperCheck(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.k = Kernel(temp.name, CodexModel(MAIN_MODEL))
        self.k.init()
        self.desk = Desk(self.k, studio_paper=True)
        self.genres = ['movie', 'movie', 'music']
        self.view = dict(width=320, height=640, author=100, environment=100,
                         featured=dict(movie=100, music=40), reducedMotion=True)

    def test_single_main_request_without_turn_or_feedback(self):
        choice = dict(action='keep', basis='作者和现场均可见。')
        async def run(messages, offered):
            self.assertIsNone(offered)
            self.assertEqual(json.loads(messages[1]['content']), dict(self.view, counts=dict(movie=2, music=1)))
            self.assertNotIn('trigger', messages[0]['content'])
            return dict(text=json.dumps(choice), tool_calls=[], prompt_tokens=11, completion_tokens=7)
        with patch.object(self.k.model, 'run', side_effect=run) as model:
            self.assertEqual(decide(self.k, self.view, self.genres), dict(choice, model=MAIN_MODEL))
            model.assert_awaited_once()
        self.assertFalse(self.desk.recent)
        self.assertFalse(self.k.body.glob('world/feedback/*'))
        self.assertFalse(self.k.body.glob('calls/*.json'))
        self.assertEqual(len(self.k.body.glob('calls/requests/*.json')), 1)

    def test_reject_unbounded_observation_and_substitute(self):
        for bad in (dict(title='private'), dict(width=True), dict(height=649), dict(author=-5),
                    dict(environment=42), dict(featured={'movie':100}), dict(reducedMotion=1)):
            with self.assertRaises(ValueError):
                facts(dict(self.view, **bad), self.genres)
        with self.assertRaises(ValueError):
            facts(self.view, [*self.genres, 'private'])
        with patch.object(self.k, '_infer') as infer, patch.object(self.k.model, 'name', 'gpt-6.2-sol'):
            with self.assertRaises(ValueError):
                decide(self.k, self.view, self.genres)
            infer.assert_not_called()

    def test_refuse_unverified_decisions(self):
        valid = dict(action='compact', basis='可见区域有限。')
        payload = dict(model=MAIN_MODEL, text=json.dumps(valid), actions=[], tool_calls=[])
        for change in (dict(text='{}'), dict(text='keep'), dict(tool_calls=[{}]), dict(actions=[{}]),
                       dict(text='{"action":"keep","action":"compact","basis":"test"}'),
                       dict(text=json.dumps(dict(valid, action='publish'))),
                       dict(text=json.dumps(dict(valid, basis='x'*81))),
                       dict(text=json.dumps(dict(valid, target='author')))):
            with self.assertRaises(ValueError), patch.object(self.k, '_infer', return_value=dict(payload, **change)):
                decide(self.k, self.view, self.genres)
