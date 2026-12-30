# Anime A/V Sync Tool（本地动画音画同步检查与修复工具）

基于 `FFmpeg` / `FFprobe` 的零第三方依赖 Python 工具，专门用于批量检查与无损修复本地动画视频（MP4 / MKV / MOV 等）的音画不同步问题，尤其针对 **Video2X 超分/插帧后的渐进式音画漂移（23.976 fps ↔ 24.000 fps）** 与 **起始时间偏移**。

## 核心特性

### 1. 全面诊断（`--check`）
- **起始偏移检测**：同时读取流头 `start_time` 与实测首包 `PTS`，准确发现 B 帧重排/Edit List/封装导致的音频超前或滞后。
- **渐进漂移与帧率错配识别**：对比音频与视频真实时长及比例，自动识别常见的 NTSC/PAL 帧率漂移（如 `1001/1000`、`24.000 → 23.976 fps`）。
- **MKV 兼容与截断文件检测**：兼容 MKV 的 `DURATION` 标签；缺失流时长标签时自动抽样片尾数据包，能识别渲染中断导致的截断/损坏文件。
- **深度数据包检测（`--deep`）**：片头/片中/片尾抽样检测非单调 DTS、时间戳断层与 VFR（可变帧率）帧间隔抖动。

### 2. 无损优先修复（`--fix`）
默认**绝不覆盖原文件**，自动输出 `*_fixed.<ext>`，并在修复完成后自动复检对比前后同步指标。完整保留全部音轨、字幕、章节与（MKV）字体附件。

| 模式 (`--mode`) | 是否重编码 | 适用场景 |
| --- | --- | --- |
| `auto`（默认） | 无损优先 | 根据诊断结果自动选择最合适的无损修复方案 |
| `offset` | 无损 | 固定起始偏移（支持自动计算，或 `--offset +0.3` 延后声音 / `-0.3` 提前声音） |
| `scale-video` | 无损 | 使用 `-bsf:v setts` 无损缩放视频 PTS/DTS，专治 Video2X 渐进式不同步 |
| `stretch-audio` | 仅重编码音频 | 保持视频流不动，通过 `atempo` 拉伸/压缩音频匹配视频时长 |
| `remux` | 无损 | 规范时间戳并重新封装（MP4 自动添加 `+faststart`） |
| `ref` | 无损 | 以原始未超分视频为参考，校准超分视频时长并无损复用原片全部音轨、字幕与章节 |

---

## 环境要求

- **Python 3.8+**（仅使用标准库，无需 `pip install`）
- **FFmpeg & FFprobe**（需已加入系统环境变量 `PATH`）
  - Windows 可用 WinGet 一键安装：`winget install Gyan.FFmpeg`

---

## 使用方式

### 方式一：Windows 双击 / 拖放（推荐）
将 `av_sync_tool.py` 和 `检查并修复音画同步.bat` 放在同一目录：
1. **直接双击** `检查并修复音画同步.bat`：回车即可递归扫描当前目录所有视频，或输入/拖入任意文件或文件夹路径，按中文菜单操作。
2. **拖放文件/文件夹**：把一个或多个视频文件或整个番剧文件夹直接拖到 `检查并修复音画同步.bat` 图标上，自动检查并提示修复。

### 方式二：命令行（CLI）

```bash
# 1. 递归扫描目录内所有视频
python av_sync_tool.py --check -r .

# 2. 对单个视频执行深度数据包检测（检测 VFR / 时间戳断层）
python av_sync_tool.py --check --deep "video.mkv"

# 3. 按诊断结果自动无损修复（输出 video_fixed.mkv）
python av_sync_tool.py --fix "video.mkv"

# 4. 手动固定偏移修复（正数=声音延后，负数=声音提前）
python av_sync_tool.py --fix --mode offset --offset -0.25 "video.mp4"

# 5. 无损修正 Video2X 24.000fps → 23.976fps 渐进漂移
python av_sync_tool.py --fix --mode scale-video --target-fps 24000/1001 "upscaled.mp4"

# 6. 以原片为参考，校准超分视频时长并无损搬运原片音轨/字幕/字体
python av_sync_tool.py --fix --mode ref --ref "original.mkv" "upscaled.mkv"

# 7. 以 JSON 格式输出检查报告（便于脚本集成）
python av_sync_tool.py --check --json -r .
```

查看全部参数：
```bash
python av_sync_tool.py --help
```

---

## 注意事项

- 常见压制视频结尾存在 `0.04s ~ 0.20s` 的音频/视频尾差或约 1 帧（`~42ms`）的 B 帧起始偏移属于正常现象，脚本会标记为 `[正常]` 或 `[留意]`，不会盲目报警。
- 默认保留原文件；若确需原地覆盖，可附加 `--overwrite`（工具会自动生成 `.bak` 备份后再替换）。
