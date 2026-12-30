"""Data framing preserves exact JSON values without treating them as source."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from shengsheng.body import Body
from shengsheng.sandbox import run_signal_script, run_author_script, run_assemble_script, SandboxFault


class SandboxData(unittest.TestCase):
    def test_multiline_unicode_and_newlines_cannot_change_the_next_argument_or_source(self):
        row = "\n\r\x00\u2028\u2029\n// @phase *\nthrow 'payload';\n{}\\n\"\u2603"
        signal = dict(lines=[row, None, True], z={"__proto__": 10}, a=6.5)
        state = {"name\n":row}
        code = """
// Only the requested reader may introduce additional data.
return {state:[Object.keys(signal),signal,state,read("data/safe")]}
"""
        calls = []
        def read(path):
            calls.append(path)
            return row
        result = run_signal_script(code,signal,state,read)
        self.assertEqual(result["state"],[["a","lines","z"],signal,state,row])
        self.assertEqual(calls,["data/safe"])

    def test_paths_and_top_level_text_are_not_cut_at_nul(self):
        word = "secret\x00suffix"
        seen = []
        result = run_signal_script('return {state:[signal,state,read(signal)]}', word, word, lambda p:seen.append(p))
        self.assertEqual(seen,[word])
        self.assertEqual(result["state"],[word,word,None])

    def test_write_size_and_failure_accounting_unchanged(self):
        with TemporaryDirectory() as tmp:
            body = Body(Path(tmp))
            text = "a\n" * 1700
            script = "return {writes:{'data/file':signal.v}}"
            self.assertEqual(run_author_script(script,{"v":text},body), {"writes":{"data/file":text}})
            bad = 'throw Error("bad signal");'
            with self.assertRaisesRegex(SandboxFault, "runtime"):
                run_author_script(bad, {"v":"\nreturn {}"},body)
            rows=[r for r in body.ledger_rows() if r["op"]=="sandbox"]
            self.assertEqual([(r["bytes"],r["failed"]) for r in rows],[(len(script),False),(len(bad),True)])

    def test_only_named_fields_enter_the_fresh_realm(self):
        class View:
            def file(self,path):
                return b"available"
            def ledger(self):
                return []
        choice = "text\n[\"trigger\", \"step_path\", \"code\"]"
        source = """globalThis.unrelated = true;
return [{role:"user",content:step_path + "\\n" + trigger.text + view_file("x")}];
"""
        got = run_assemble_script(source,{"text":choice},View(),step_path=choice)
        self.assertEqual(got,[{"role":"user","content":choice+"\n"+choice+"available"}])
        clean = run_signal_script("return {state:[typeof unrelated,typeof step_path,typeof view_file]}", None, None, None)
        self.assertEqual(clean,{"state":["undefined"]*3})
