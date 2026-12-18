#!/usr/bin/env python3
"""loopback-scribe: 系统音频实时分段转写 (CapsWriter Server/Client 架构)。

架构:
  WASAPI loopback 抓系统输出音频 -> 能量 VAD 按静音切分语音片段
  -> 每段作为 CapsWriter AudioMessage 发给 Server (WebSocket ws://127.0.0.1:6016)
  -> 接收 RecognitionMessage (is_final) 的 text, 带时间戳追加写入 transcript.md

本脚本不含/不加载任何模型; 模型由 CapsWriter Server 端加载, 与语音输入法共用同一 Server。

CapsWriter WebSocket 协议 (参考官方 util/server_ws_recv.py / core/protocol.py):
  Client -> Server (JSON):
    task_id       str   唯一任务 ID
    source        str   "mic" 或 "file"
    data          str   base64(float32 单声道 16000Hz PCM bytes)
    is_final      bool  是否最后一包
    time_start    float 录音开始时间戳
    seg_duration  float 期望分段时长(秒)
    seg_overlap   float 重叠时长(秒)
    context       str   ASR 提示词(可空)
    language      str   识别语言(默认 auto)
  Server -> Client (JSON):
    task_id, is_final, duration, time_start, time_submit, time_complete,
    text, text_accu, tokens, timestamps
"""
import argparse, asyncio, base64, json, queue, sys, threading, time, uuid
from datetime import datetime
from pathlib import Path

import numpy as np

SR = 16000            # CapsWriter Server 要求的采样率 (float32 单声道)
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
        """返回 (start_time, audio) 或 None。"""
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


def _resample_mono(arr, src_rate, dst_rate):
    """线性插值重采样 (src_rate -> dst_rate), 输入/输出均为 1D float32。"""
    if src_rate == dst_rate:
        return arr.astype(np.float32)
    n_out = int(round(len(arr) * dst_rate / src_rate))
    if n_out == len(arr) or len(arr) < 2:
        return arr.astype(np.float32)
    x_src = np.arange(len(arr), dtype=np.float64)
    x_dst = np.linspace(0, len(arr) - 1, n_out)
    return np.interp(x_dst, x_src, arr).astype(np.float32)


def list_loopback_devices(pa):
    """列出所有 WASAPI loopback 设备。"""
    return [d for d in (pa.get_device_info_by_index(i)
            for i in range(pa.get_device_count()))
            if d.get("isLoopbackDevice")]


def pick_loopback_device(pa, pyaudio, wanted=None):
    """选 loopback 设备, 多级兜底, 找不到时报错并列出可用设备。

    顺序: --device 指定(序号或名字片段) -> 默认输出设备同名 loopback
    -> 名字互相包含 -> 只有一个 loopback 时直接用它 -> 报错列清单。
    """
    loops = list_loopback_devices(pa)
    if not loops:
        raise RuntimeError("没有找到 WASAPI loopback 设备, 请确认声卡驱动正常")
    if wanted:
        for d in loops:
            if str(d["index"]) == str(wanted) or wanted.lower() in d["name"].lower():
                return d
        raise RuntimeError(
            f"--device {wanted!r} 没匹配到 loopback 设备, 可用设备:\n" +
            "\n".join(f"  {d['index']}: {d['name']}" for d in loops))
    wasapi = pa.get_host_api_info_by_type(pyaudio.paWASAPI)
    default = pa.get_device_info_by_index(wasapi["defaultOutputDevice"])
    for d in loops:
        if default["name"] in d["name"] or d["name"] in default["name"]:
            return d
    # 名字对不上时按共同前缀找最像的
    def common(a, b):
        n = 0
        for x, y in zip(a, b):
            if x != y:
                break
            n += 1
        return n
    best = max(loops, key=lambda d: common(d["name"], default["name"]))
    if common(best["name"], default["name"]) >= 4:
        print(f"[capture] 默认输出 {default['name']!r} 无同名 loopback, "
              f"改用最接近的 {best['name']!r}", file=sys.stderr)
        return best
    if len(loops) == 1:
        return loops[0]
    raise RuntimeError(
        f"默认输出设备 {default['name']!r} 找不到对应的 loopback 设备, "
        f"请用 --device 指定序号, 可用设备:\n" +
        "\n".join(f"  {d['index']}: {d['name']}" for d in loops))


def capture_loopback(q: queue.Queue, device=None):
    """WASAPI loopback 抓系统音频 (Windows)。需 pyaudiowpatch。

    WASAPI loopback 必须按设备原生采样率/声道数打开, 否则报
    [Errno -9997] Invalid sample rate。先按原生格式采集, 再降混单声道
    并重采样到 SR(16000Hz) 后送入 VAD。采样率/声道数从设备自适应读取,
    不同声卡不用改代码。
    """
    import pyaudiowpatch as pyaudio
    pa = pyaudio.PyAudio()
    if device is None or isinstance(device, str):
        device = pick_loopback_device(pa, pyaudio, device)
    native_rate = int(device["defaultSampleRate"])
    channels = int(device["maxInputChannels"]) or 1
    native_frame = max(1, native_rate * FRAME_MS // 1000)
    stream = pa.open(format=pyaudio.paInt16, channels=channels, rate=native_rate,
                     input=True, input_device_index=device["index"],
                     frames_per_buffer=native_frame)
    print(f"[capture] {device['name']} @ {native_rate}Hz x{channels}ch -> {SR}Hz mono",
          file=sys.stderr)
    try:
        while True:
            data = stream.read(native_frame, exception_on_overflow=False)
            arr = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0
            if channels > 1:
                arr = arr.reshape(-1, channels).mean(axis=1)
            q.put(_resample_mono(arr, native_rate, SR))
    finally:
        stream.close()
        pa.terminate()


async def transcribe_segment(ws, audio: np.ndarray, start: float, args) -> str:
    """按 CapsWriter 协议发一段音频, 等 is_final 结果。"""
    task_id = str(uuid.uuid1())
    msg = {
        "task_id": task_id,
        "source": "file",
        "seg_duration": max(1, int(len(audio) / SR)),
        "seg_overlap": args.overlap,
        "is_final": True,
        "time_start": start,
        "time_frame": time.time(),
        "context": "",
        "language": args.lang,
        "data": base64.b64encode(audio.astype(np.float32).tobytes()).decode("ascii"),
    }
    await ws.send(json.dumps(msg))
    while True:
        resp = json.loads(await ws.recv())
        if resp.get("task_id") == task_id and resp.get("is_final"):
            # 优先用 text_accu (精确合并), 回退到 text
            return (resp.get("text_accu") or resp.get("text") or "").strip()


async def main_async(args):
    import websockets
    out = Path(args.out)
    out.write_text(f"# 转写记录 {datetime.now():%Y-%m-%d %H:%M}\n\n", encoding="utf-8")

    q: queue.Queue = queue.Queue()
    threading.Thread(target=capture_loopback, args=(q, args.device), daemon=True).start()
    seg = Segmenter(silence_s=args.silence)

    try:
        async with websockets.connect(args.server, subprotocols=["binary"], max_size=None) as ws:
            print(f"[scribe] 已连接 {args.server}, 监听系统音频, Ctrl+C 结束", file=sys.stderr)
            loop = asyncio.get_event_loop()
            while True:
                frame = await loop.run_in_executor(None, q.get)
                got = seg.feed(frame)
                if not got:
                    continue
                start, audio = got
                try:
                    text = await transcribe_segment(ws, audio, start, args)
                except Exception as e:
                    print(f"[scribe] 转写请求失败: {type(e).__name__}: {e}", file=sys.stderr)
                    continue
                if text:
                    ts = datetime.fromtimestamp(start).strftime("%H:%M:%S")
                    line = f"[{ts}] {text}"
                    print(line, flush=True)
                    with out.open("a", encoding="utf-8") as f:
                        f.write(line + "\n\n")
    except (OSError, Exception) as e:
        print(f"[scribe] 连接/运行错误: {type(e).__name__}: {e}", file=sys.stderr)
        raise


def main():
    ap = argparse.ArgumentParser(description="系统音频实时分段转写 (CapsWriter Client)")
    ap.add_argument("--server", default="ws://127.0.0.1:6016", help="CapsWriter Server WebSocket 地址")
    ap.add_argument("--out", default="transcript.md")
    ap.add_argument("--lang", default="auto", help="识别语言 (auto/zh/en)")
    ap.add_argument("--silence", type=float, default=1.2, help="静音切分阈值(秒)")
    ap.add_argument("--overlap", type=float, default=2.0, help="CapsWriter 分段重叠(秒)")
    ap.add_argument("--device", default=None,
                    help="loopback 设备序号或名字片段, 默认自动匹配系统默认输出")
    ap.add_argument("--list-devices", action="store_true", help="列出可用 loopback 设备后退出")
    args = ap.parse_args()
    if args.list_devices:
        import pyaudiowpatch as pyaudio
        pa = pyaudio.PyAudio()
        for d in list_loopback_devices(pa):
            print(f"{d['index']}: {d['name']} "
                  f"@ {int(d['defaultSampleRate'])}Hz x{int(d['maxInputChannels'])}ch")
        pa.terminate()
        return
    try:
        asyncio.run(main_async(args))
    except KeyboardInterrupt:
        print(f"\n[scribe] 已保存到 {args.out}", file=sys.stderr)


if __name__ == "__main__":
    main()
