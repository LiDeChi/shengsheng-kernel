import re
import tiktoken
from cases import ROOT, case

encoding = tiktoken.get_encoding("o200k_base")
for path in ROOT.rglob("instruction.md"):
    if re.search("register|listener|wake|index|pain|throw|rollback|schema", path.read_text(), re.I):
        raise ValueError(path)
for name, size in zip(("S1", "S2", "S3", "S4"), (121, 60, 60, 26)):
    for split in ("dev", "heldout"):
        for seed in range(5):
            frames, answer = case(name, split, seed)
            assert len(frames) == size and answer
            if name == "S1":
                counts = [len(encoding.encode(frame)) for frame in frames[:-1]]
                assert sum(counts) > 60000 and max(counts) < 6000
print("40 cases passed")
