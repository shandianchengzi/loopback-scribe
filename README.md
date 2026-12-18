# loopback-scribe

系统音频**边听边记**的实时转写工具：抓电脑正在播放的声音（会议、网课、直播），
按静音自动切分语音片段，每段一结束就发给 CapsWriter Server 转写成文字，带时间戳追加到文件里。
不等会议结束，不用会后整段喂模型。

## 为什么

- 会议软件自带的 AI 纪要要么收费、要么时长不够、要么主持人没开录制就什么都没有；
- Windows 实时字幕只显示不留档，隔一会儿读一次必漏；
- 会后整段转写慢，且转写完还要再等一遍。

loopback-scribe 的做法：WASAPI loopback 抓系统输出 → 能量 VAD 按静音切段 →
逐段发给 CapsWriter Server 转写 → 实时落盘。静音段自动跳过，不浪费算力。

## 前提：CapsWriter Server

本工具不带模型，转写靠本机已经在跑的 CapsWriter Server（默认 ws://127.0.0.1:6016），
和语音输入法共用同一个 Server，不重复下载、不重复加载模型。

没装过 CapsWriter 的，推荐装作者自己维护的版本（上游改动太多，作者一直用这一版）：
https://github.com/shandianchengzi/CapsWriter-Video2Srt-Offline
在 Releases 里下载 CapsWriter-Lite 安装包安装即可，Server 会在托盘运行。

## 用法

```bash
pip install -r requirements.txt
python loopback_scribe.py --out transcript.md
```

开会前启动即可，会议声音会自动被记录转写，Ctrl+C 结束。也可以双击 run.bat。

## 参数

- `--silence 1.2` 静音多少秒切一段（说话停顿长可调大）
- `--lang zh` 识别语言，默认 auto
- `--server ws://127.0.0.1:6016` CapsWriter Server 地址
- `--out` 输出 Markdown 文件
- `--device` loopback 设备序号或名字片段，默认自动匹配系统默认输出；
  匹配不上时先用 `--list-devices` 列出可用设备再指定

## 原理

1. **抓音频**：WASAPI loopback 直接抓系统输出，不经麦克风，会议声音原样进来。
   采样率和声道数从设备自适应读取（按原生格式采集，再降混单声道、重采样到 16000Hz），
   不同声卡不用改代码；设备选择有多级兜底，找不到会列出可用设备提示用 `--device` 指定；
2. **切片段**：30ms 帧能量 VAD，检测到说话开始收集，静音超过阈值切段，
   过短片段丢弃、过长强制切分；
3. **转写**：每段独立发给 CapsWriter Server，段落一结束就出字，延迟约等于停顿长度。

## 许可证

MIT
