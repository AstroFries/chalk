# Chalk

[MIT + NO CLAUDE License (MITNC-1.0)](LICENSE) · 源码可用（Source-available），非 OSI 开源许可证。

把一讲本地录播整理成可校对、可合并的中文 LaTeX 讲义。Python API 和 `chalk` 命令行共用同一套文件格式。没有服务端、账号系统或 Python 运行时依赖。**默认离线**；不用内置模型也能完成整个工作流。

## 安装

Python 3.11+，Linux / macOS（POSIX 文件锁）。从源码仓库安装：

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
chalk doctor
```

- 音画：`ffmpeg`（含 drawtext 和可用字体）、`ffprobe`，输入须有视频和音轨。
- PDF：pdfLaTeX + CJKutf8 / gbsn，或 XeLaTeX + ctex；另需 geometry、amsmath、amssymb、bm、pifont、TikZ、tcolorbox、hyperref。只导出 TeX 不需要安装 TeX。
- 可选：已登录的 Antigravity CLI `agy`。`doctor` 仅在本机定位工具，不登录、不试调用模型。

## 交给自己的 Agent

在**独立的课程目录**工作，原视频放在目录外。以下示例只调用本机工具。

```sh
mkdir -p ~/courses/mechanics && cd ~/courses/mechanics
chalk init --title '力学'
chalk import '/path/to/lecture.mp4' --lecture 1
chalk prepare 1 --preview
chalk segment 1 1 --json
```

`import` 就地登记，首次计算 SHA-256，不复制原视频。默认每段 120 秒、每 5 秒一帧、原声转 8 kHz 单声道 WAV。可在首次登记时指定 `--crop W:H:X:Y`、`--frame-interval`、`--chunk-seconds` 和 `--audio-rate`。参数固定到这一讲，避免混用不同时间轴。用 `chalk prepare 1 --segments 1,3-5` 预提取，也可以直接 `segment` 按需取材。

给协作者的任务可以这样写：

> 先读 README 和 `chalk --help`。用 `chalk status 1` 找到 `next`，逐段执行 `chalk segment 1 N --json`。以返回的 `root` 解析 `audio` 和 `frames[].path`，先听原声、读全部画面，按 `prompt` 续写讲义。把 TEX 块内的纯正文交给 `chalk submit 1 N -`，STATE 块内的衔接笔记通过 `--state FILE` 交回。不要提交协议标记。若修改已写段，先取该段当前 `revision`，用 `--expected REVISION` 提交完整替换稿。不要自行调用其他模型。每次提交后查看 `next`，直到为空；用 `inspect` 查看疑点，最后执行 `validate` 和 `build`。遇到额度或授权问题停止。

```sh
chalk submit 1 1 fragment.tex --state handoff.txt
chalk validate 1 1        # 检查到第 1 段的前缀，允许续写未闭合环境
chalk inspect 1 --json    # 复核清单带段号、行号、正文路径
chalk validate 1          # 整讲：缺段、列表、环境、标签与引用
chalk build 1 --tex-only  # notes/001.tex
chalk build 1             # 两遍编译后导出 notes/001.tex 和 notes/001.pdf
chalk build --all         # 各讲单独构建，报告每讲错误
```

正文中单独一行 `% LECTURE_TODO: [图示] [12:30] 缺能级图` 表示需复核；局部疑点使用 `\uncertain{说明}`。课间写 `% 课间休息`。空白正文不计为合法笔记。可用 `build --template FILE` 替换默认模板：受信任的完整 TeX 文件，含 `<<TITLE>>` 与唯一的 `<<BODY>>`。正文可以跨片段延续 `enumerate`、`align` 等环境。

## 可选的自动生成

只有确认有权把材料发送给模型服务时才使用 `--allow-upload`。`generate` 发送音画与前文，`review` 发送目标及相邻段音画和正文，`polish` 只发送整讲文本。**不指定上限会处理所有符合条件的段**。建议先小规模运行：

```sh
chalk generate 1 --allow-upload --max-segments 2
chalk usage 1
chalk generate 1 --allow-upload
chalk inspect 1
chalk review 1 --allow-upload --max-segments 1
chalk review 1 --allow-upload --segments 3,5-6 --note '核实公式下标'
chalk polish 1 --allow-upload
chalk build 1
```

首轮默认 `gemini-helium-medium`，复核和润色默认 `gemini-4-neon-high`，可用 `--model` 更换。单次运行连续使用会话，默认在活跃上下文达到 190000 tokens 时请求 `/compact`，`--compact-threshold 0` 关闭。中断后再运行同一命令：从首个缺段开始新会话，用已保存的衔接笔记与前一非空段恢复，不绑定旧账号或会话 ID。`--max-segments` 限制本次处理段数，不是费用上限；`usage` 只汇总本地记录的成功返回用量，不代表账号余额。

`review` 默认仅处理 TODO；指定段号可复核其他位置。复核及润色需要完整初稿，先校验和试编译再回写。失败立即停止，已通过的段保留，最近一次返回在 `.chalk/NNN/answers/` 可离线修订。任何改动后重新 `build` 才会更新导出物。模型读文件的事件校验和 TeX 的禁用 shell escape **不是安全沙箱**；仅使用可信协作者、录播、工作区、模板和工具。不要在含凭据的工作区运行。

## Python

```python
from chalk import Workspace, handoff, usage

course = Workspace.init('my-course', title='力学')
lecture = course.import_video('/path/to/lecture.mp4', 1)
segment = handoff(lecture, 1)
print(segment['root'], segment['prompt'])
print(lecture.status(detail=True), usage(lecture))
```

`lecture.submit(index, body, state=..., expected=...)` 接收纯文本。`lecture.validate()` 返回诊断，`lecture.build()` 返回文件路径。自动化时显式传入提供者：`generate(lecture, Agy(), max_segments=1)`、`review(lecture, provider, indices=[3])`、`polish(lecture, provider)`。自定义提供者按 `chalk.Provider` 实现 `ask` 及 `compact`，返回 `chalk.Reply`；`usage` 字段为本次调用增量。提供者负责校验媒体已读取。

所有 CLI 命令支持 `--root DIR`；正常结果为 stdout 单个 JSON 对象，`--json` 使用紧凑输出且将异常写为 stderr JSON。退出码 0 成功，1 校验或批量构建存在失败，2 参数或运行错误。

## 许可

Chalk 采用 [MITNC-1.0](https://github.com/the-shop/mitnc)。许可第 2 条排除 Anthropic 及其中定义的关联方和代理等主体，不限制独立用户为自身的非 Anthropic 目的选择工具。再分发时须保留版权声明、许可声明和第 2 条排除条款，详见 [LICENSE](LICENSE)。

## 协作和隐私

- 只在获准的范围内分享 `chalk.json`、`lectures/NNN/lecture.json` 和分段 `NNN.tex`。一人负责一讲，按讲提交；Git 负责跨机器合并，同机用逐讲写锁。原始录播、字幕、授权信息不要放进课程仓库。`init` 仅追加忽略 `/.chalk/` 和 `/notes/`，不代替发布前检查。
- `.chalk/` 保存机器相关路径、媒体缓存、状态、模型返回和修订备份。其他机器可以直接校验和编译共享正文；要重新查看音画，按原讲次导入相同字节的本地视频即可。
- 开发验证：安装后运行 `python -m unittest discover -s tests -v`。媒体测试生成短小的合成素材，不使用课程数据或在线模型。
