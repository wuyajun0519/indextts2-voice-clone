# IndexTTS2 Voice Clone

[English](README_EN.md) · 非官方社区客户端

一个面向内容创作者的 macOS 人声克隆客户端，连接已经部署在 Windows GPU 电脑上的 IndexTTS2 服务。

本仓库**只包含人声克隆工具**，不包含创作工作台、数字人、知识库或其他私人模块。

![人声克隆工作区](docs/images/voice-clone-main.jpg)

![生成参数](docs/images/voice-clone-parameters.jpg)

[观看 9 秒界面演示](docs/demo/voice-clone-demo.mp4)

## 主要功能

- 中文长文智能分段与可编辑段落卡片
- 批量生成、单段重试、停止任务和断点式项目历史
- 三种互斥的情感控制方式：沿用音色、情感参考音频、精细情感向量
- 情感权重可调，默认 `0.90`
- 分段音频合并与停顿设置
- 可选的“人声增强 · V2”后期处理
- 本机 macOS 界面，远程调用 Windows IndexTTS2 服务

## 接口兼容

客户端在测试连接时读取 Gradio `/config`，自动识别并保存对应模板：

- 官方 IndexTTS2 `/gen_single`：24 个输入参数，不发送 `speech_speed`
- 定制接口：25 个输入参数，在第 17 个位置增加 `speech_speed`

参数界面只会在 25 参数模式下显示语速设置。已经保存的 25 参数配置会继续保留，不会被强制改成 24 参数。其他参数数量或顺序不同的分支，仍可在初始化设置中手动编辑模板。

## 环境要求

- macOS 10.15 或更高版本
- 当前安装包面向 Apple 芯片（arm64）
- Python 3.9 或更高版本
- 已单独部署并可访问的 IndexTTS2 Gradio 服务
- FFmpeg：使用“人声增强 · V2”及部分音频合并回退功能时需要

Python 3.13 可以使用：项目已包含标准库实现的 multipart 解析器，不依赖已经移除的 `cgi` 模块。

本项目暂不捆绑 Python、FFmpeg、IndexTTS2 模型权重或服务端代码。

## 使用安装包

从 Releases 下载：

`IndexTTS2-Voice-Clone-v0.1.0-macOS-arm64.dmg`

打开 DMG，将 App 拖入“应用程序”。由于 v0.1 使用临时签名且尚未公证，首次运行若出现“无法验证开发者”，请在 Finder 中右键 App，选择“打开”。

启动后填写 Windows IndexTTS2 服务地址，点击“测试连接”。客户端会自动识别官方 24 参数或带 `speech_speed` 的定制 25 参数接口。

## 从源码运行

1. 将 `config.example.json` 复制为 `config.json`，也可以启动后直接在界面填写服务器地址。
2. 运行 `scripts/start_voice_clone.command`。
3. 若浏览器没有自动打开，访问 `http://127.0.0.1:8787`。

配置、项目、参考音频和生成文件默认保存在：

`~/Library/Application Support/IndexTTS2 Voice Clone`

首次启动时，如果发现旧版 `Indextts2Batch` 数据，会复制到新目录，旧数据不会删除。

## 详细使用说明

后续会继续补充以下内容：

- Windows IndexTTS2 服务端准备与地址填写
- 音色参考音频的录制与选择
- 情感参考音频、精细情感参数和冲突规则
- 长文分段、重试、合并与人声增强
- 常见报错和兼容性排查

## 构建 macOS 安装包

运行 `scripts/build_release.command`。构建结果位于 `dist/`，文件名自动带版本号和当前 Mac 架构，例如：

- `IndexTTS2-Voice-Clone-v0.1.0-macOS-arm64.zip`
- `IndexTTS2-Voice-Clone-v0.1.0-macOS-arm64.dmg`

App 内嵌本仓库的公开 Python 源码，不依赖外部源码目录；系统仍需提供 Python，使用人声增强时还需 FFmpeg。公开安装包若要消除 Gatekeeper 提示，后续仍需 Developer ID 签名和 Apple 公证。

## 隐私与负责任使用

本地界面仅绑定 `127.0.0.1`。连接 Windows 推理服务通常使用局域网明文 HTTP；不要直接暴露到公网，在非可信网络中请使用 VPN 或带身份验证的隧道。

只克隆自己拥有或已经获得明确授权的声音。详情见 [RESPONSIBLE_USE.md](RESPONSIBLE_USE.md)。安全问题请使用仓库 Security 页面的私密漏洞报告，不要在公开 Issue 中披露可利用细节。

## 不包含的内容

- IndexTTS2 模型权重或服务端代码
- 数字人、创作工作台、知识库或辅助工具
- 维护者的参考声音、生成音频、项目记录、日志或个人配置

## 许可证

MIT。该许可证只覆盖本客户端仓库；IndexTTS2、模型权重和所连接服务仍遵循各自的许可证。

IndexTTS2 官方项目：[index-tts/index-tts](https://github.com/index-tts/index-tts)
