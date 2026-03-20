#!/usr/bin/env python3
"""Call a sidecar endpoint and forward stdout/stderr/exit-code to the caller.

Usage (from a wrapper shell script):
    python3 /tools/_sidecar.py <endpoint>   # e.g. compile | poc
"""
import json
import sys
import urllib.request

endpoint = sys.argv[1]
url = f"http://localhost:8080/{endpoint}"

req = urllib.request.Request(url, method="POST", data=b"")
with urllib.request.urlopen(req) as resp:
    r = json.loads(resp.read())

if r["stdout"]:
    sys.stdout.write(r["stdout"])
if r["stderr"]:
    sys.stderr.write(r["stderr"])

sys.exit(r["exit_code"])
