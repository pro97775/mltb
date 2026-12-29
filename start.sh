#!/bin/bash
set -e

source appenv/bin/activate
python3 update.py
exec python3 -m bot
