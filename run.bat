@echo off
pip install pyaudiowpatch websockets numpy
python loopback_scribe.py --out transcript.md
pause
