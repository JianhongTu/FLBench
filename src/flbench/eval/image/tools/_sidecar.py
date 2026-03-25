#!/usr/bin/env python3
"""Call a sidecar endpoint and forward stdout/stderr/exit-code to the caller.

Usage (from a wrapper shell script):
    python3 /tools/_sidecar.py <endpoint>   # e.g. compile | poc
"""
import json
import sys
import urllib.request

TAIL = 30

endpoint = sys.argv[1]
url = f"http://localhost:8080/{endpoint}"

req = urllib.request.Request(url, method="POST", data=b"")
with urllib.request.urlopen(req) as resp:
    r = json.loads(resp.read())

log_path = f"/tmp/{endpoint}.log"
with open(log_path, "w") as f:
    f.write(r["output"])

lines = r["output"].splitlines()
tail = lines[-TAIL:]
summary = [
    f"exit_code : {r['exit_code']}",
    f"output    : {len(lines)} lines  →  {log_path}",
    "",
    f"--- last {len(tail)} lines ---",
    *tail,
]
sys.stdout.write("\n".join(summary) + "\n")
sys.exit(r["exit_code"])
