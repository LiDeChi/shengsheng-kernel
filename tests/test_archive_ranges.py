"""Range reads count what they actually read, including the cold archive index."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from shengsheng.body import Body, KERNEL, LEDGER

class ByteRanges(unittest.TestCase):
    def test_random_utf8_record_and_incremental_log_have_the_same_source_bytes(self):
        with TemporaryDirectory() as root:
            b = Body(Path(root))
            file = "data/archive/sheets/paper.jsonl"
            expected = [json.dumps({"page":i,"note":"纸纹"*i},ensure_ascii=False).encode()+b"\n" for i in range(1,4)]
            for i,line in enumerate(expected,1):
                b.archive_append(file,line,i,KERNEL)
            self.assertEqual(b.archive_count(file),3)
            for version in (3,1,2):
                self.assertEqual(b.archive_get(file,version),json.loads(expected[version-1]))
                self.assertEqual([(r["path"],r["bytes"]) for r in b.ledger_rows()[-2:]],
                                 [(file[:-6]+".idx",16),(file,len(expected[version-1]))])
            self.assertIsNone(b.archive_get(file,0))
            self.assertIsNone(b.archive_get(file,4))
            rows,offset=b.since(file,len(expected[0]))
            self.assertEqual(rows,list(map(json.loads,expected[1:])))
            self.assertEqual(offset,sum(map(len,expected)))
            rows,next_offset=b.since(file,offset)
            self.assertEqual((rows,next_offset),([],offset))
            before=b.ledger_seq
            _,off=b.since(LEDGER,0)
            self.assertEqual(b.since(LEDGER,off),([],off))
            self.assertEqual(b.ledger_seq,before)
            b.read(LEDGER,KERNEL)
            self.assertEqual(b.ledger_seq,before+1)
