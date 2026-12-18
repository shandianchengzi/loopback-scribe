#!/usr/bin/env python3
"""loopback-scribe: 系统音频实时分段转写。

原理:
  WASAPI loopback 抓系统输出音频 -> 能量 VAD 按静音切分语音片段
  -> 每段结束立即送 Whisper 转写 -> 带时间戳追加写入 transcript.md

边听边记, 不等会议结束; 静音段自动跳过, 不浪费算力。
"""
import argparse, queue, sys, threading, time
from datetime import datetime
from pathlib import Path

import numpy as np

SR = 16000            # Whisper 输入采样率
FRAME_MS = 30         # VAD 帧长
FRAME = SR * FRAME_MS // 1000

class Segmenter:
    """能量 VAD: 说话开始收集, 静音超过 silence_s 秒切段。"""
    def __init__(self, silence_s=1.2, min_s=0.8, max_s=60.0, thresh=0.012):
        self.silence_frames = int(silence_s * 1000 / FRAME_MS)
        self.min_frames = int(min_s * 1000 / FRAME_MS)
        self.max_frames = int(max_s * 1000 / FRAME_MS)
        self.thresh = thresh
        self.buf, self.silence, self.speaking = [], 0, False
        self.start_time = None

    def feed(self, frame: np.ndarray):
        """返回 (start_offset_s, audio) 或 None。"""
        rms = float(np.sqrt(np.mean(frame.astype(np.float64) ** 2))) if len(frame) else 0.0
        voiced = rms > self.thresh
        if voiced and not self.speaking:
            self.speaking, self.silence = True, 0
            self.start_time = time.time()
            self.buf = [frame]
        elif self.speaking:
            self.buf.append(frame)
            self.silence = 0 if voiced else self.silence + 1
            if self.silence >= self.silence_frames or len(self.buf) >= self.max_frames:
                audio = np.concatenate(self.buf)
                start, self.buf, self.speaking = self.start_time, [], False
                if len(audio) >= self.min_frames * FRAME:
                    return start, audio
        return None

def capture_loopback(q: queue.Queue, device=None):
    """WASAPI loopback 抓系统音频 (Windows)。需 pyaudiowpatch。"""
    import pyaudiowpatch as pyaudio
    pa = pyaudio.PyAudio()
    if device is None:
        wasapi = pa.get_host_api_info_by_type(pyaudio.paWASAPI)
        default = pa.get_device_info_by_index(wasapi["defaultOutputDevice"])
        device = next(d for d in (pa.get_device_info_by_index(i)
                      for i in range(pa.get_device_count()))
                      if d.get("isLoopbackDevice") and default["name"] in d["name"])
    stream = pa.open(format=pyaudio.paInt16, channels=1, rate=SR, input=True,
                     input_device_index=device["index"], frames_per_buffer=FRAME)
    print(f"[capture] {device['name']} @ {SR}Hz", file=sys.stderr)
    while True:
        data = stream.read(FRAME, exception_on_overflow=False)
        q.put(np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0)

def main():
    ap = argparse.ArgumentParser(description="系统音频实时分段转写")
    ap.add_argument("--model", default="small", help="faster-whisper 模型名或本地路径")
    ap.add_argument("--lang", default="zh")
    ap.add_argument("--out", default="transcript.md")
    ap.add_argument("--silence", type=float, default=1.2, help="静音切分阈值(秒)")
    ap.add_argument("--device", default="cpu", choices=["cpu", "cuda"])
    args = ap.parse_args()

    from faster_whisper import WhisperModel
    model = WhisperModel(args.model, device=args.device,
                         compute_type="int8" if args.device == "cpu" else "float16")
    out = Path(args.out)
    out.write_text(f"# 转写记录 {datetime.now():%Y-%m-%d %H:%M}\n\n", encoding="utf-8")

    q: queue.Queue = queue.Queue()
    threading.Thread(target=capture_loopback, args=(q,), daemon=True).start()
    seg = Segmenter(silence_s=args.silence)
    print("[scribe] 开始监听系统音频, Ctrl+C 结束", file=sys.stderr)
    try:
        while True:
            got = seg.feed(q.get())
            if got:
                start, audio = got
                segments, _ = model.transcribe(audio, language=args.lang, vad_filter=False)
                text = "".join(s.text for s in segments).strip()
                if text:
                    ts = datetime.fromtimestamp(start).strftime("%H:%M:%S")
                    line = f"[{ts}] {text}"
                    print(line)
                    with out.open("a", encoding="utf-8") as f:
                        f.write(line + "\n\n")
    except KeyboardInterrupt:
        print(f"\n[scribe] 已保存到 {out}", file=sys.stderr)

if __name__ == "__main__":
    main()
