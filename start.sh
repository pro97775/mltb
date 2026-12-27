#!/bin/bash
set -e

source appenv/bin/activate
python3 update.py
python3 -m bot
