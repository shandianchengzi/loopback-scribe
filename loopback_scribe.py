#!/usr/bin/env python3
"""loopback-scribe: 系统音频实时转写 Client。

架构: Server/Client 分离。模型在 CapsWriter Server 端 (已启动, ws://127.0.0.1:6016),
本脚本只是另一个 Client: WASAPI loopback 抓系统音频 -> 静音切段 ->
每段发给 Server -> 接收文本带时间戳落盘。与语音输入法共用同一 Server。
"""
import argparse, asyncio, base64, json, queue, sys, threading, time, uuid
from datetime import datetime
from pathlib import Path
import numpy as np

SR = 16000
FRAME_MS = 30
FRAME = SR * FRAME_MS // 1000

class Segmenter:
    """能量 VAD: 说话开始收集, 静音超过 silence_s 秒切段。"""
    def __init__(self, silence_s=1.2, min_s=0.8, max_s=50.0, thresh=0.012):
        self.silence_frames = int(silence_s * 1000 / FRAME_MS)
        self.min_frames = int(min_s * 1000 / FRAME_MS)
        self.max_frames = int(max_s * 1000 / FRAME_MS)
        self.thresh = thresh
        self.buf, self.silence, self.speaking = [], 0, False
        self.start_time = None
    def feed(self, frame):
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

def capture_loopback(q):
    import pyaudiowpatch as pyaudio
    pa = pyaudio.PyAudio()
    wasapi = pa.get_host_api_info_by_type(pyaudio.paWASAPI)
    default = pa.get_device_info_by_index(wasapi["defaultOutputDevice"])
    device = next(d for d in (pa.get_device_info_by_index(i) for i in range(pa.get_device_count()))
                  if d.get("isLoopbackDevice") and default["name"] in d["name"])
    stream = pa.open(format=pyaudio.paInt16, channels=1, rate=SR, input=True,
                     input_device_index=device["index"], frames_per_buffer=FRAME)
    print(f"[capture] {device['name']}", file=sys.stderr)
    while True:
        data = stream.read(FRAME, exception_on_overflow=False)
        q.put(np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0)

async def transcribe_segment(ws, audio: np.ndarray, start: float) -> str:
    """按 CapsWriter 协议发一段音频, 等 is_final 结果。"""
    task_id = str(uuid.uuid1())
    msg = {
        "task_id": task_id,
        "seg_duration": max(1, int(len(audio) / SR)),
        "seg_overlap": 2,
        "is_final": True,
        "time_start": start,
        "time_frame": time.time(),
        "source": "file",
        "data": base64.b64encode(audio.astype(np.float32).tobytes()).decode(),
    }
    await ws.send(json.dumps(msg))
    while True:
        resp = json.loads(await ws.recv())
        if resp.get("task_id") == task_id and resp.get("is_final"):
            return (resp.get("text") or "").strip()

async def main_async(args):
    import websockets
    out = Path(args.out)
    out.write_text(f"# 转写记录 {datetime.now():%Y-%m-%d %H:%M}\n\n", encoding="utf-8")
    q = queue.Queue()
    threading.Thread(target=capture_loopback, args=(q,), daemon=True).start()
    seg = Segmenter(silence_s=args.silence)
    async with websockets.connect(args.server, max_size=None) as ws:
        print(f"[scribe] 已连接 {args.server}, 监听系统音频, Ctrl+C 结束", file=sys.stderr)
        loop = asyncio.get_event_loop()
        while True:
            frame = await loop.run_in_executor(None, q.get)
            got = seg.feed(frame)
            if got:
                start, audio = got
                text = await transcribe_segment(ws, audio, start)
                if text:
                    ts = datetime.fromtimestamp(start).strftime("%H:%M:%S")
                    line = f"[{ts}] {text}"
                    print(line, flush=True)
                    with out.open("a", encoding="utf-8") as f:
                        f.write(line + "\n\n")

def main():
    ap = argparse.ArgumentParser(description="系统音频实时转写 (CapsWriter Server Client)")
    ap.add_argument("--server", default="ws://127.0.0.1:6016")
    ap.add_argument("--out", default="transcript.md")
    ap.add_argument("--silence", type=float, default=1.2)
    args = ap.parse_args()
    try:
        asyncio.run(main_async(args))
    except KeyboardInterrupt:
        print("[scribe] 结束", file=sys.stderr)

if __name__ == "__main__":
    main()
