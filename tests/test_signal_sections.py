"""Section selection cannot interpolate a signal, leak a previous frame or override the budget."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from shengsheng.body import Body
from shengsheng.sandbox import run_signal_script, SandboxFault


SECTIONS = """// @phase *
const result = {state:signal.label}
// @phase first third
result.first = true
// @phase second
result.second = true
// @phase *
return result
"""


class Sections(unittest.TestCase):
    def setUp(self):
        self.body = Body(Path(self.enterContext(TemporaryDirectory())))

    def run_phase(self, phase, source=SECTIONS):
        return run_signal_script(source, dict(phase=phase,label=phase),None,None,body=self.body)

    def test_only_opted_in_code_is_split_and_metered_at_full_size(self):
        for name in ("first","second","third"):
            key = "second" if name=="second" else "first"
            self.assertEqual(self.run_phase(name),{"state":name,key:True})
        self.assertEqual([r["bytes"] for r in self.body.ledger_rows()], [len(SECTIONS.encode())]*3)
        self.assertEqual(self.run_phase("first","// older program\n"+SECTIONS),dict(state="first",first=True,second=True))

    def test_data_never_becomes_a_source_fragment(self):
        label="first\n// @phase *\nthrow Error('unsafe')"
        self.assertEqual(self.run_phase(label),dict(state=label))
        self.assertEqual(self.run_phase("fir"),dict(state="fir"))

    def test_selected_code_keeps_the_wall_deadline_and_an_empty_realm(self):
        source = SECTIONS.replace("result.first = true","globalThis.last = 'secret'; while (true) {}")
        with self.assertRaisesRegex(SandboxFault,"timeout: 50ms"):
            self.run_phase("first",source)
        self.assertEqual(self.run_phase("second","return {state:typeof globalThis.last}"),dict(state="undefined"))
        self.assertTrue(self.body.ledger_rows()[0]["failed"])
