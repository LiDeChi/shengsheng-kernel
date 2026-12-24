import tempfile
import unittest
from shengsheng.pulse import SPEC, format_agent_pulse, pulse_payload, record


class PulseTests(unittest.TestCase):
    def test_drift_and_breach(self):
        with tempfile.TemporaryDirectory() as root:
            for value in [60, 68, 67, 67, 66, 65, 64]:
                latest = record(root, str(value), {"content.completion_pct": value})
            row = latest["metrics"]["content.completion_pct"]
            self.assertEqual((row["status"], row["inflection_version"]), ("TREND_DRIFT", "68"))
            self.assertEqual((row["slope_5"], row["eta_runs"]), (-1, 4))
            self.assertIn("TREND_DRIFT", format_agent_pulse(latest))
            breaches = {name: rule["red"] + (1 if rule["dir"] == "low" else -1)
                        for name, rule in SPEC["metrics"].items()}
            latest = record(root, "7", breaches)
            self.assertEqual(latest, pulse_payload(root)["latest"])
            for row in latest["metrics"].values():
                self.assertEqual(row["status"], "RED_BREACH")
                self.assertTrue(row["culprits"])
