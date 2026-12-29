#!/bin/sh
# Launch the sky radar from its own folder (read-only gpsd client).
cd "$(dirname "$0")" && exec python3 ./skyradar.py "$@"
