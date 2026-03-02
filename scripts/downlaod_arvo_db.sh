#!/bin/bash
set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA_DIR="$SCRIPT_DIR/../data"

mkdir -p "$DATA_DIR"

echo "Downloading arvo.db..."
curl -L "https://github.com/n132/ARVO-Meta/releases/download/v3.0.0/arvo.db" -o "$DATA_DIR/arvo.db"
echo "Saved to $DATA_DIR/arvo.db"
