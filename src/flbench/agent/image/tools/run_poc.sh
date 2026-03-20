#!/bin/bash
# Run the proof-of-concept crash reproducer.
# Exit 0 means the PoC did NOT crash (vulnerability is fixed).
# Non-zero means the PoC crashed (vulnerability still present).
exec python3 /tools/_sidecar.py poc
