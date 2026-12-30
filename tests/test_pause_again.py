"""Further human pauses create fresh choices, never a chain of retries."""
from unittest import TestCase
from unittest.mock import patch

from shengsheng.desk import DeskError
from shengsheng.replay import replay_all
from tests import test_resume_choice as first


class PauseAgain(TestCase):
    setUp, start, control = first.Choice.setUp, first.Choice.start, first.Choice.control
    interrupt, reopen = first.Choice.interrupt, first.Choice.reopen

    def twice(self):
        initial, _ = self.interrupt()
        self.reopen(initial)
        self.start()
        replacement, _ = self.interrupt()
        self.start()
        self.assertNotEqual(initial, replacement)
        self.assertEqual(self.control()["interruptedWake"], replacement)
        with self.assertRaises(DeskError):
            self.reopen(initial)
        self.assertFalse(self.k.tick())
        self.assertEqual(self.model.calls, 0)
        self.assertFalse((self.root / "data/old").exists())
        return replacement

    def test_fresh_consent_for_each_human_pause(self):
        key = self.twice()
        self.reopen(key)
        self.start()
        self.assertTrue(self.k.tick())
        self.assertEqual((self.root / "data/fresh").read_text(), "fresh")
        self.assertFalse((self.root / "data/old").exists())
        events = self.k.events.verified("test")
        reasons = [e["data"]["reasons"][0] for e in events if e["type"] == "wake"]
        self.assertEqual([r["kind"] for r in reasons], ["initial", "resumed", "resumed"])
        self.assertEqual(len({r["claim"] for r in reasons}), 3)
        self.assertNotIn(key, str(events))
        self.assertNotIn(key, str(self.model.last))
        self.assertEqual(sum(e["type"] == "action_result" for e in events), 1)
        self.start()
        self.assertFalse(self.k.tick())
        with self.assertRaises(DeskError):
            self.reopen(key)
        self.assertFalse(replay_all(self.k)["failed"])

    def test_resume_without_wake_stays_quiet(self):
        key = self.twice()
        self.control("resume")
        self.start()
        self.assertNotIn("interruptedWake", self.control("pause"))
        with self.assertRaises(DeskError):
            self.reopen(key)
        self.control("resume")
        self.assertFalse(self.k.tick())
        self.assertEqual(self.model.calls, 0)

    def test_power_loss_before_repeat_pause_ack_never_reissues_consent(self):
        self.reopen(self.interrupt()[0])
        self.start()
        self.model.hold = True
        self.addCleanup(self.model.release.set)
        waiting = self.pool.submit(self.k.tick)
        self.assertTrue(self.model.ready.wait(4))
        write = self.k.body.write_json
        def cut(path, *args, **kwargs):
            if path == "desk/state.json":
                raise OSError("simulated lost panel update")
            return write(path, *args, **kwargs)

        with patch.object(self.k.body, "write_json", side_effect=cut):
            with self.assertRaisesRegex(OSError, "lost panel update"):
                self.control("pause")
        self.model.release.set()
        self.assertFalse(waiting.result(5))
        self.start()
        self.assertFalse(self.k.tick())
        self.assertEqual(self.model.calls, 0)
        self.assertFalse((self.root / "data/old").exists())

    def test_legacy_single_approval_is_consumed_only_once(self):
        self.reopen(self.interrupt()[0])
        state = self.k.body.read_json("desk/state.json", "desk")
        state["resumeWake"] = self.k.rules.activation()
        self.k.body.write_json("desk/state.json", state, "desk")
        self.start()
        self.assertTrue(self.k.tick())
        self.start()
        self.assertFalse(self.k.tick())
        self.assertEqual(self.model.calls, 0)

    def test_new_approval_does_not_survive_rule_roundtrip(self):
        key = self.twice()
        self.reopen(key)
        self.control("capture", channel="memory", value="off")
        self.control("undo")
        self.start()
        self.assertFalse(self.k.tick())
        with self.assertRaises(DeskError):
            self.reopen(key)

    def test_model_timeout_after_two_pauses_remains_final(self):
        self.reopen(self.twice())
        self.start()
        with patch.object(self.model, "complete", side_effect=TimeoutError):
            self.assertFalse(self.k.tick())
        self.start()
        self.assertNotIn("deferredWake", self.control(wakeChoices=True))
        self.assertNotIn("interruptedWake", self.control("pause"))
        self.assertFalse(self.k.grant)
