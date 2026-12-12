"""gen_prose.py DIR — a 16,000-page store of prose with a Zipf vocabulary, and DIR/queries.json: 64 agent-style
queries, each with the page it was drawn from. Needs a word list (/usr/share/dict/words or WORDS=path)."""
import bisect
import itertools
import json
import os
import random
import re
import subprocess
import sys
from pathlib import Path

R = random.Random(11)
out = Path(sys.argv[1])
out.mkdir(parents=True)
src = os.environ.get("WORDS") or next(p for p in ("/usr/share/dict/american-english", "/usr/share/dict/words")
                                      if Path(p).is_file())
words = [w for w in open(src).read().split() if re.fullmatch(r"[a-z]{3,12}", w)]
R.shuffle(words)
vocab = words[:40000]
stop = "the a of to and in is for on with that it as be by this are or from at was have not when how what".split()
cum = list(itertools.accumulate(1 / (i + 1) ** 1.05 for i in range(len(vocab))))


def word():
    return vocab[bisect.bisect(cum, R.random() * cum[-1])]


def para(n):
    return " ".join(R.choice(stop) if R.random() < 0.35 else word() for _ in range(n)).capitalize() + "."


kinds = ["runbooks", "services", "decisions", "incidents"]
pages = []
for i in range(16000):
    k = kinds[i % 4]
    title = " ".join(vocab[R.randrange(200, 20000)] for _ in range(3)).title()
    heads = ["Status", "Summary", "Steps", "Gotchas", "History", "Config", "Notes", "Why", "Owners"]
    secs = [(h, " ".join(para(R.randint(15, 45)) for _ in range(R.randint(1, 4))))
            for h in R.sample(heads, R.randint(3, 7))]
    text = f"---\ntitle: {title}\ntype: {k[:-1]}\n---\n\n# {title}\n\n" + "".join(f"## {h}\n\n{t}\n\n" for h, t in secs)
    p = out / k / f"{k[0].upper()}-{i:05d}.md"
    p.parent.mkdir(exist_ok=True)
    p.write_text(text)
    pages.append((p.relative_to(out).as_posix(), title, text))
(out / "store.yaml").write_text("kind: workspace\npurpose: benchmark\n")
subprocess.run("git init -q -b main && git add -A && git -c user.name=b -c user.email=b@invalid commit -qm gen",
               shell=True, cwd=out, check=True)
qs = []
for _ in range(64):
    rel, title, text = R.choice(pages)
    body = sorted({w for w in re.findall(r"[a-z]+", text.lower()) if w not in stop and len(w) > 2})
    pick = R.sample(body, min(len(body), R.randint(2, 4)))
    common = [vocab[R.randrange(5, 300)] for _ in range(R.randint(1, 3))]
    lead = R.choice(["", "how do I", "what is the", "why does the", ""])
    qs.append([" ".join(x for x in [lead, *R.sample(title.lower().split(), R.randint(1, 2)), *pick, *common] if x), rel])
(out / "queries.json").write_text(json.dumps(qs, indent=0))
print(len(pages), "pages,", len(qs), "queries")
