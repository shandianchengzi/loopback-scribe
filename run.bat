@echo off
pip install pyaudiowpatch faster-whisper numpy
python loopback_scribe.py --model small --lang zh --out transcript.md
pause
