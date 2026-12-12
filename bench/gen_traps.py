"""gen_traps.py DIR — a 16,000-page support-style store with planted ranking traps; trap_cases.json lists each
trap query and the page that should rank first."""
import random, subprocess, sys
from pathlib import Path
R = random.Random(7)
out = Path(sys.argv[1]); out.mkdir(parents=True)
stop = "the a of to and in is for on with how do it this that when what".split()
filler = ("customer account user team release sprint backlog defect story epic task review deploy service "
          "issue ticket update change request report page module screen workflow config setting data record "
          "message email alert queue job process status error log retry timeout network server client api "
          "version build test field value option profile role access permission group admin tenant region "
          "integration webhook payment invoice order cart search filter export import upload download sync").split()
products = ["billing portal", "notification centre", "mobile app", "partner gateway", "audit console",
            "identity service", "reporting suite", "help desk", "data warehouse", "scheduler"]
kinds = ["Epic", "Defect", "Story", "Task", "Runbook"]
def para(n, extra=()):
    w = [R.choice(filler) for _ in range(n)] + [R.choice(stop) for _ in range(n // 2)] + list(extra)
    R.shuffle(w); return " ".join(w).capitalize() + "."
def page(path, title, secs, fm=None):
    fm = {"title": title, **(fm or {})}
    head = "---\n" + "".join(f"{k}: {v}\n" for k, v in fm.items()) + "---\n\n# " + title + "\n\n"
    body = "".join(f"## {h}\n\n{t}\n\n" for h, t in secs)
    p = out / path; p.parent.mkdir(parents=True, exist_ok=True); p.write_text(head + body)
n = 0
for i in range(15800):
    prod = R.choice(products); kind = R.choice(kinds)
    secs = [("Summary", para(40, prod.split() * R.randint(0, 3))), ("Details", para(80)), ("Notes", para(30))]
    page(f"{kind.lower()}s/{kind[0]}-{i:05}.md", f"{kind} {i}: {prod} {R.choice(filler)} {R.choice(filler)}", secs,
         {"type": kind.lower()})
# Trap 1 (all words, once each, split across sections) vs pages repeating a two-word subset
for i in range(120):
    page(f"epics/billing-{i}.md", f"Billing portal epic {i}: billing portal improvements",
         [("Billing portal scope", para(30, ["billing", "portal"] * 6 + (["failed"] if i % 3 == 0 else []))),
          ("Billing portal plan", para(40, ["billing", "portal"] * 4 + (["remittance"] if i % 3 == 1 else [])))])
page("stories/S-90001.md", "Story 90001: statement download for the billing portal",
     [("Summary", para(40, ["billing", "portal"])), ("Steps", para(60, ["remittance"])), ("Result", para(40, ["failed"]))])
# Trap 2: stem flood (federated / federal / federation -> feder)
for i in range(80):
    page(f"defects/legal-{i}.md", f"Defect {i}: federal compliance contacts",
         [("Summary", para(40, ["federal"] * 5 + ["contacts"] * 2)), ("Detail", para(60, ["federal", "litigation"]))])
page("stories/S-90002.md", "Story 90002: federated contacts sync",
     [("Summary", para(40, ["federated", "contacts", "sync"])), ("Detail", para(60))])
# Trap 3: words only together on one page, across title, frontmatter and body
page("runbooks/R-90003.md", "Runbook 90003: rotate scheduler credentials",
     [("When", para(40)), ("Steps", para(60, ["quarterly"]))], {"aliases": "[keyvault]"})
for i in range(60):
    page(f"tasks/rotate-{i}.md", f"Task {i}: rotate scheduler credentials",
         [("Rotate", para(40, ["rotate", "scheduler", "credentials"] * 4))])
(out / "store.yaml").write_text("kind: workspace\nsearch:\n  meta_fields: [title, aliases, tags]\n")
subprocess.run("git init -q -b main && git add -A && git -c user.name=b -c user.email=b@invalid commit -qm gen", shell=True,
               cwd=out, check=True)
