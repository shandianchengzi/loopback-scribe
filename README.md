# loopback-scribe

系统音频**边听边记**的实时转写工具：抓电脑正在播放的声音（会议、网课、直播），
按静音自动切分语音片段，每段一结束就发给 CapsWriter Server 转写成文字，带时间戳追加到文件里。
不等会议结束，不用会后整段喂模型。

## 为什么

- 会议软件自带的 AI 纪要要么收费、要么时长不够、要么主持人没开录制就什么都没有；
- Windows 实时字幕只显示不留档，隔一会儿读一次必漏；
- 会后整段转写慢，且转写完还要再等一遍。

loopback-scribe 的做法：WASAPI loopback 抓系统输出 → 能量 VAD 按静音切段 →
Whisper 逐段转写 → 实时落盘。静音段自动跳过，不浪费算力。

## 用法

```bash
pip install -r requirements.txt
python loopback_scribe.py --model small --lang zh --out transcript.md
```

开会前启动即可，会议声音会自动被记录转写，Ctrl+C 结束。
有 NVIDIA 显卡可加 `--device cuda --model medium` 提速提准；
模型可用本地路径（复用已有 Whisper/CapsWriter 的模型文件）。

## 参数

- `--silence 1.2` 静音多少秒切一段（说话停顿长可调大）
- `--model` faster-whisper 模型名或本地模型目录
- `--out` 输出 Markdown 文件

## 原理

1. **抓音频**：WASAPI loopback 直接抓系统输出，不经麦克风，会议声音原样进来；
2. **切片段**：30ms 帧能量 VAD，检测到说话开始收集，静音超过阈值切段，
   过短片段丢弃、过长强制切分；
3. **转写**：每段独立送 Whisper，段落一结束就出字，延迟约等于停顿长度。

## 许可证

MIT
