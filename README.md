# VideoFusion Studio

VideoFusion Studio 是一个桌面 AI 混剪工具，支持飞书多维表格一键同步、本地 Agent（Codex CLI / Antigravity CLI）+ `rea-video` 拆片引擎免云端 API 混剪，以及可选云端视觉/音频/配音 API 模式。

## 核心功能

- **飞书多维表格一键同步**：在设置中配置飞书 `App ID`、`App Secret` 和多维表格链接（支持 Wiki 知识库内嵌多维表格），点击顶部「⟳ 一键同步」自动拉取未剪辑记录、下载参考视频与原始素材（单素材精剪 / 多素材混剪）、调用选定的 Agent 生成剪辑脚本并回写飞书，成片渲染完成后自动勾选「是否已剪辑」。
- **本地 Agent 剪辑模式（免云端 API）**：默认支持在设置中自由切换 **Codex CLI** 或 **Antigravity CLI (`agy`)**，配合免费免 Key 的 **Edge 神经网络配音 (`edge-tts`)** 或「无旁白（保留原声）」模式与本地配乐，无需配置云端 LLM API Key 即可完成批量混剪。
- **`rea-video` 专业拆片引擎集成**：本机安装 `rea-video` 后默认启用，参考视频分析与本地 Agent 剪辑规划自动注入分镜时间线、节奏/BPM、音频与包装拆解结果（按内容哈希缓存复用）。
- **云端 API 模式（完整保留）**：支持随时切换为 OpenAI / 百炼等云端视觉、音频理解与语音合成接口。
- **系统级加密设置存储**：飞书密钥、云端 API Key、自定义参考视频分析提问词模板均通过 Electron `safeStorage` 加密保存。

## 下载并启动

打开 [GitHub Releases](https://github.com/wAillZhAIng/video_studio/releases)，在版本页面的 **Assets** 中下载与你的电脑对应的发布包。文件名里的版本号以该页面为准。

| 电脑 | 发布包 | 启动方法 |
| --- | --- | --- |
| Mac（Apple 芯片，如 M1、M2、M3） | `VideoFusion-Studio-<版本>-mac-arm64.zip` | 解压 ZIP，双击 **VideoFusion Studio.app** |
| Mac（Intel 芯片） | `VideoFusion-Studio-<版本>-mac-x64.zip` | 解压 ZIP，双击 **VideoFusion Studio.app** |
| Windows（64 位 Intel 或 AMD） | `VideoFusion-Studio-<版本>-win-x64.exe` | 双击便携版 EXE，无需安装 |

Mac 不确定芯片时，点苹果菜单 →「关于本机」查看。下载页里的 **Source code (zip)** 是源码，不能代替启动包。如果对应平台的发布包尚未出现在 Assets 中，说明该平台的包还未上传。

发布包包含本地视频处理程序和 FFmpeg，无需额外安装 Node.js 或 Python。AI 混剪仍需联网以及可用的 AI 服务地址和密钥。若系统因开发者未验证而阻止打开，请先确认文件确实来自上述仓库的 Releases；不要关闭系统安全保护。

## 使用教程

完整步骤见 [使用教程](docs/使用教程.md)：包括 AI 接口配置、新建混剪任务、参考视频、批量生成、播放下载、提交修改意见、分页和永久删除。

## 从源码构建

在目标操作系统和处理器架构上安装 Node.js 24 与 Python 3.12，随后在仓库根目录执行：

```bash
python -m pip install -r requirements-build.txt
npm ci
npm test
python -m unittest discover -s tests
```

- Mac：执行 `npm run dist:mac`，产物输出至本地 `release/`。
- Windows：执行 `npm run dist:win`，产物输出至本地 `release/`。
- Mac 开发调试：可运行 `npm start`；开发环境需准备可运行的 Python、FFmpeg 和 FFprobe。

如有多个 Python 环境，可设置 `VIDEOSTUDIO_PYTHON` 指向已经安装构建依赖的解释器。Mac 打包后可运行 `python tests/verify_complete_mix.py --provider aliyun --packaged-app "release/mac-arm64/VideoFusion Studio.app"`。该验收使用本地模拟 AI 接口和真实 FFmpeg，不消费用户 API 额度；应用路径按实际生成的目录调整。
