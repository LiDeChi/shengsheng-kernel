"""A capability is issued to a new local body, never inferred from conversation."""
import json
from pathlib import Path
import unittest
from tempfile import TemporaryDirectory

from shengsheng.body import BodyError, DEFAULT_PROJECT
from shengsheng.desk import Desk
from shengsheng.kernel import BODY, Kernel
from shengsheng.models import EchoModel
from shengsheng.replay import replay_all


class Capture(EchoModel):
    supports_continuity = True
    proposal = None
    edits = ()

    async def run(self, messages, tools, *, read, **options):
        result = self.complete(messages, tools)
        self.input, self.tools = str(messages), tools
        assert bool(read) == any(t["function"]["name"] == BODY for t in tools or [])
        return dict(result, continuity=self.proposal,
                    tool_calls=[dict(name=BODY, id=str(i), args=a) for i, a in enumerate(self.edits)])


class Handoff(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.clock = 1800000000.
        self.n = 0
        self.reset("programs")

    def reset(self, scope=None):
        self.model = Capture()
        self.k = Kernel(self.root, self.model, evolve=True, clock=lambda: self.clock)
        if scope: self.k.init(workspace=scope)
        self.d = Desk(self.k)

    def stamp(self, project=DEFAULT_PROJECT):
        return dict(mindId=self.d.mind_id, projectId=project, version=self.d.state(project)["version"])

    def say(self, word, change=None, project=DEFAULT_PROJECT, session="studio", **attrs):
        self.n += 1
        self.model.proposal = change and dict(change=change, quote=word, interpretation="a", reason="b", next="c")
        data = dict(self.stamp(project), sessionId=session, requestId=str(self.n), sources={}, user=word,
                    surfaceTools=[dict(function=dict(name="pangye_layout_desk"))])
        self.d.turn(data | attrs)
        self.assertFalse(self.model.tools)
        self.model.proposal = None
        return self.receipt()

    def receipt(self):
        return next(e["data"]["receipt"] for e in reversed(self.k.events.read("test")) if e["type"]=="model_response")

    def first(self):
        a = self.say("ashwood-021")
        self.say("wormwood-117","start")
        b = self.say("nacre-443","correct")
        return [a,b]

    def test_explicit_single_owner_reopens_and_gets_exact_approved_sources(self):
        self.model.edits=[dict(writes={"index/n":"spurious"})]
        a,b=self.first()
        self.assertFalse(self.k.tick())
        self.assertFalse(self.k.body.exists("index/n"))
        self.reset()
        self.k.authorize([b,a])
        self.assertTrue(self.k.tick())
        self.assertIn("ashwood-021",self.model.input)
        self.assertIn("nacre-443",self.model.input)
        self.assertNotIn("wormwood-117",self.model.input)
        self.assertFalse(self.k.tick())
        with self.assertRaises(BodyError): self.k.authorize([b,a])
        self.assertEqual(len(list(self.k.events.responses("test"))),4)
        self.assertFalse(replay_all(self.k)["failed"])

    def test_other_scope_one_use_withdrawal_and_altered_receipt_not_authority(self):
        a = self.say("one-shot",anchored=True)
        f = self.say("elsewhere",project="neighbor")
        self.d.control(dict(self.stamp(), action="relationship",baseRevision=0,requestId="save1",
                            change=dict(kind="save",material="private",edits="",correction="",quietUntil=0)))
        p = self.say("secret",session="relationship",relationshipRevision=1,surfaceTools=[],desk=[],free=False,anchored=False)
        b = self.say("old","start")
        self.say("removed","forget")
        for item in (a,b,p,f,"f"*64,"../../data"):
            with self.subTest(source=item),self.assertRaises(BodyError):
                self.k.authorize([item])
            self.assertIsNone(self.k.grant)

    def test_the_initial_opportunity_is_independent_of_observing_a_desk(self):
        self.say("ordinary-531")
        self.k.authorize([])
        self.assertTrue(self.k.tick())
        self.assertNotIn("ordinary-531",self.model.input)
        self.k.disable_autonomous()
        self.reset()
        with self.assertRaises(BodyError): self.k.authorize([])
        self.assertFalse(self.k.tick())

    def test_file_change_and_next_timer_revoke_together_on_correction(self):
        self.k.authorize(self.first())
        edit='return [{role:"user",content:"ink-987"}]'
        self.model.edits=[dict(writes={"data/assembly/notes.js":edit,"index/n":"ink-987"},next_timer_s=3)]
        self.assertTrue(self.k.tick())
        self.reset()
        self.say("once more")
        self.assertIn("ink-987",self.model.input)
        self.say("remove","forget")
        self.clock+=4
        self.reset()
        self.assertFalse(self.k.tick())
        self.say("again")
        self.assertNotIn("ink-987",self.model.input)
        self.assertNotIn("nacre-443",self.model.input)
        self.assertFalse(replay_all(self.k)["failed"])

    def test_operator_envelopes_are_disjoint(self):
        for name in ("fixed","notes","programs"):
            self.root=Path(self.enterContext(TemporaryDirectory()))
            self.reset(name)
            self.k.authorize([])
            self.model.edits=[dict(writes={"index/t":"1"}),dict(writes={"data/assembly/c.js":"return []"}),dict(next_timer_s=4)]
            self.assertTrue(self.k.tick())
            results=[e["data"] for e in self.k.events.read("test") if e["type"]=="action_result"]
            self.assertEqual(["error" not in x for x in results],[name!="fixed",name=="programs",True])
            self.clock+=4
            self.reset()
            self.assertTrue(self.k.tick())
            self.assertIn("action",self.model.input)

    def test_private_turn_cannot_load_a_public_assembly(self):
        self.k.authorize(self.first())
        marker = "public-redwood-123"
        self.model.edits = [dict(writes={"data/assembly/identity.js":
                                         'return [{role:"user",content:"' + marker + '"}]'})]
        self.assertTrue(self.k.tick())
        self.reset()
        self.say("ordinary")
        self.assertIn(marker, self.model.input)
        self.d.control(dict(self.stamp(), action="relationship",baseRevision=0,requestId="save1",
                            change=dict(kind="save",material="private",edits="",correction="",quietUntil=0)))
        self.say("mist-925",session="relationship",relationshipRevision=1,surfaceTools=[],desk=[],free=False,anchored=False)
        self.assertNotIn(marker, self.model.input)
        self.assertIn("mist-925", self.model.input)
        self.assertFalse(replay_all(self.k)["failed"])

    def test_fault_cannot_act_as_a_note_after_revocation(self):
        self.k.authorize(self.first())
        self.model.edits=[dict(writes={"data/assemble.js":'throw new Error("whisper-781");'})]
        self.assertTrue(self.k.tick())
        self.reset()
        self.say("dismiss","forget")
        self.assertIn("whisper-781", self.model.input)
        self.reset()
        self.say("now")
        self.assertNotIn("whisper-781", self.model.input)
        self.assertFalse(replay_all(self.k)["failed"])

    def test_unselected_direct_inputs_stay_on_paper_across_reopen(self):
        self.assertEqual(self.d.state(DEFAULT_PROJECT).get("paperAccess"), {"readOnly":True})
        first = self.say("clay-006")
        self.say("plaster-119")
        last = self.say("cedar-701")
        self.k.authorize([last,first])
        self.assertTrue(self.k.tick())
        self.k.disable_autonomous()
        self.reset()
        state = self.d.state(DEFAULT_PROJECT)
        self.assertEqual(state["paperAccess"], dict(readOnly=True, originals=["1","3"]))
        self.assertNotIn("originals",self.d.state("neighbor")["paperAccess"])
        history = [dict(role="user",content=content,sourceCall=f"{i:06d}",sourceRequest=str(i))
                   for i,content in enumerate(["clay-006","plaster-119","cedar-701"],1)]
        self.say("now",sources=dict(history=history))
        self.assertIn("clay-006",self.model.input)
        self.assertIn("cedar-701",self.model.input)
        self.assertNotIn("plaster-119",self.model.input)
        self.assertFalse(replay_all(self.k)["failed"])

    def test_retired_decision_cannot_restore_other_excluded_history(self):
        self.k.authorize(self.first())
        self.assertTrue(self.k.tick())
        self.reset()
        self.say("forget","forget")
        self.reset()
        self.assertEqual(self.d.state(DEFAULT_PROJECT)["paperAccess"]["originals"], ["1"])
        self.assertFalse(self.k.tick())

    def test_pre_consent_unselected_decision_is_not_a_foreground_instruction(self):
        self.first()
        self.k.authorize([])
        self.assertTrue(self.k.tick())
        self.reset()
        self.say("unrelated")
        self.assertNotIn("nacre-443",self.model.input)
        self.assertFalse(replay_all(self.k)["failed"])

    def test_rule_rollback_does_not_reauthorize_old_selection(self):
        token = self.say("lamp-511")
        head = self.k.rules.head("desk")
        self.k.rules.set_param("recent_events_n", 5, "user")
        self.k.rules.checkout(head, "user", "undo")
        self.reset()
        with self.assertRaises(BodyError):
            self.k.authorize([token])
        self.assertIsNone(self.k.grant)
        current = self.say("tree-558")
        self.k.authorize([current])
        self.assertTrue(self.k.tick())
        self.assertNotIn("lamp-511", self.model.input)
        self.assertIn("tree-558", self.model.input)
        self.k.rules.set_param("recent_events_n", 5, "user")
        self.k.rules.checkout(head, "user", "undo")
        self.reset()
        self.assertEqual(self.d.state(DEFAULT_PROJECT)["paperAccess"]["originals"], [])
        self.assertFalse(self.k.tick())
        self.say("now",sources={"history":[dict(role="user",content="tree-558",sourceCall="000002",sourceRequest="2")]})
        self.assertNotIn("tree-558", self.model.input)

    def test_partial_correction_cannot_be_selected_as_a_whole_original(self):
        self.say("paper-213", "start")
        self.model.proposal = dict(change="correct",quote="green",interpretation="a",reason="b",next="c")
        self.d.turn(dict(self.stamp(), sessionId="studio", requestId="partial", sources={}, user="not green"))
        update = next(self.k.events.responses("test", newest=True))["continuity"]
        self.assertEqual(update["decision"]["change"], "hypothesis")
        with self.assertRaises(BodyError):
            self.k.authorize([self.receipt()])
        self.assertIsNone(self.k.grant)

    def test_approval_of_corrected_words_does_not_approve_prior_interpretation(self):
        self.say("mist-339","start")
        self.model.proposal = dict(change="correct",quote="cloud-282",interpretation="was mist-339",reason="b",next="c")
        self.d.turn(dict(self.stamp(),sessionId="studio",requestId="fresh",sources={},user="cloud-282"))
        self.model.proposal = None
        self.k.authorize([self.receipt()])
        self.assertTrue(self.k.tick())
        self.assertIn("cloud-282",self.model.input)
        self.assertNotIn("mist-339",self.model.input)
        self.reset()
        self.say("now")
        self.assertIn("cloud-282",self.model.input)
        self.assertNotIn("mist-339",self.model.input)
        self.assertFalse(replay_all(self.k)["failed"])

    def test_capture_and_undo_on_live_paper_do_not_restore_withdrawn_grant(self):
        self.k.authorize(self.first())
        self.assertTrue(self.k.tick())
        self.reset()
        self.d.control(dict(self.stamp(),action="capture",channel="memory",value="off"))
        self.d.control(dict(self.stamp(),action="undo"))
        self.assertEqual(self.d.state(DEFAULT_PROJECT)["paperAccess"]["originals"], [])
        original = dict(role="user",content="ashwood-021",sourceCall="000001",sourceRequest="1")
        self.say("now",sources={"history":[original]},format="former-049")
        self.assertNotIn("ashwood-021",self.model.input)
        self.assertNotIn("nacre-443",self.model.input)
        self.assertNotIn("former-049",self.model.input)
        self.assertFalse(self.k.tick())
        self.assertFalse(replay_all(self.k)["failed"])

    def test_an_empty_workspace_must_not_import_unselected_desk_fixtures(self):
        extra = {name:["stage-917"] for name in ("memory","environment","interactions","component","workspace","tools")}
        self.say("raw-690",sources=extra,format="stage-917",desk=[{"id":"stage-917"}])
        self.assertIn("raw-690",self.model.input)
        self.assertNotIn("stage-917",self.model.input)
        latest = next(self.k.events.responses("test",newest=True))
        normalized = json.loads(self.k.body.blob_get(latest["files"]["desk/current.json"],"test"))
        self.assertFalse(any(normalized["sources"].values()))
        self.assertFalse(replay_all(self.k)["failed"])

    def test_the_new_workspace_bootstrap_only_declares_interfaces(self):
        first = self.say("paper-553")
        self.assertNotIn("自行选择要核对的问题", self.model.input)
        self.assertNotIn("退出不等于", self.model.input)
        self.assertNotIn("data/on_signal.js", self.model.input)
        self.assertIn("quietQuote", self.model.input)
        self.assertIn("forget", self.model.input)
        self.k.authorize([first])
        self.model.edits=[dict(writes={"data/dialogue.md":"clay-334"})]
        self.assertTrue(self.k.tick())
        self.assertIn("paper-553", self.model.input)
        self.assertNotIn("自行选择要核对的问题", self.model.input)
        self.assertNotIn("data/on_signal.js", self.model.input)
        self.reset()
        self.say("again")
        self.assertIn("clay-334", self.model.input)
        self.say("retire","forget")
        self.reset()
        self.say("after")
        self.assertNotIn("clay-334", self.model.input)
        self.assertNotIn("自行选择要核对的问题", self.model.input)
        self.assertFalse(replay_all(self.k)["failed"])

    def test_a_complete_correction_does_not_require_a_proposed_next_action(self):
        self.say("old-714","start")
        self.model.proposal = dict(change="correct", quote="new-218", interpretation="", reason="", next="")
        self.d.turn(dict(self.stamp(),sessionId="studio", requestId="new", sources={},user="new-218"))
        self.model.proposal = None
        corrected=self.receipt()
        self.reset()
        self.say("again")
        self.assertNotIn("old-714",self.model.input)
        self.assertIn("new-218",self.model.input)
        self.k.authorize([corrected])
        self.assertTrue(self.k.tick())
        self.assertNotIn("old-714",self.model.input)
        self.assertIn("new-218",self.model.input)
        self.assertFalse(replay_all(self.k)["failed"])
