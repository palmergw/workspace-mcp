"""diff_top10.py A.json B.json — the queries whose top 10 differ between two top10.py runs."""
import json
import sys

a, b = (json.load(open(p)) for p in sys.argv[1:3])
d = [q for q in a if a[q] != b.get(q)]
print(f"{len(a)} queries; {len(d)} differ in path, heading, matched or missing")
for q in d:
    print(f"  {q}\n    A {a[q][:2]}\n    B {b.get(q, [])[:2]}")
