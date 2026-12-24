# MusicDL-Portable

[![Release](https://img.shields.io/github/v/release/NFJ1337/MusicDL-Portable?display_name=tag)](https://github.com/NFJ1337/MusicDL-Portable/releases/latest)
[![Platform](https://img.shields.io/badge/platform-Windows%20x64-0078D4)](https://github.com/NFJ1337/MusicDL-Portable/releases/latest)
[![License](https://img.shields.io/badge/license-PolyForm--Noncommercial--1.0.0-orange)](LICENSE)

基于 [musicdl](https://github.com/CharlesPikachu/musicdl) 的 Windows 音乐搜索、在线播放与下载工具。界面以 [musicsquare](https://github.com/CharlesPikachu/musicsquare) 为底稿重新适配为桌面端，提供单文件免安装的 `MusicDL-Portable.exe`。

![MusicDL-Portable 界面预览](docs/screenshot.png)

## 下载

前往 [Releases](https://github.com/NFJ1337/MusicDL-Portable/releases/latest) 下载最新版：

- `MusicDL-Portable-<版本>-win-x64.exe`：单文件免安装便携版
- `MusicDL-Portable-<版本>-source.zip`：对应版本的完整源码
- `latest.json`：版本、安装包校验值与更新日志

系统要求：Windows 10/11 x64，并已安装 Microsoft Edge WebView2 Runtime（Windows 11 默认自带）。程序无需安装；首次运行时系统会按需创建配置与下载目录。

## 功能

- **多源搜索**：支持网易云、QQ、酷狗、酷我、JOOX、咪咕和千千 7 个音乐源，可自由勾选并记住选择；默认启用网易云、QQ 和酷狗。
- **流式结果**：各音乐源并发检索，结果逐条返回；支持按结果数量加载更多，并显示来源、封面、音质和用时。
- **完整播放器**：支持播放/暂停、上一首/下一首、进度拖动、音量与静音、列表/单曲/随机模式、倍速播放和实时频谱。
- **同步歌词**：自动获取并滚动高亮歌词，可点击歌词行跳转播放位置。
- **收藏与歌单**：支持收藏、自建多个歌单、添加/移除歌曲、拖拽排序、播放全部，以及歌单 JSON 导入导出。
- **下载与本地曲库**：实时显示下载进度、速度和大小；自动保存歌词、封面与歌曲标识；下载文件可按本地曲库方式播放、打开或删除。
- **原生桌面集成**：无边框 WebView2 窗口、单实例唤醒、系统托盘、关闭行为选择、窗口位置记忆和任务栏媒体信息。
- **个性化设置**：支持中英文、自定义头像、音乐源选择、播放模式、倍速、音量静音、下载目录和关闭行为记忆。

## 使用

1. 在 Releases 下载最新版 `MusicDL-Portable-<版本>-win-x64.exe`。
2. 将可执行文件放到任意可写目录后双击运行，无需安装。
3. 在左上角输入歌名或歌手，选择音乐源后开始搜索。
4. 点击歌曲旁的播放或下载按钮；右上角可切换“搜索结果 / 我的收藏 / 自建歌单 / 下载音乐”。

常用快捷键：

| 快捷键 | 操作 |
| --- | --- |
| `Space` | 播放 / 暂停 |
| `←` / `→` | 后退 / 前进 5 秒 |
| `↑` / `↓` | 增大 / 减小音量 |
| `N` / `P` | 下一首 / 上一首 |
| `F` | 收藏当前歌曲 |
| `M` | 静音 / 取消静音 |

## 数据位置

- 设置与日志：`%LOCALAPPDATA%\MusicDL\Soundtrack`
- 默认下载目录：系统“音乐”文件夹下的 `Musicdl`
- 可在设置中切换下载目录；升级后会自动迁移旧版“下载音乐”目录中的文件。

便携版不写入系统 `PATH`，也不会向注册表写入安装信息。卸载时删除可执行文件；如需清除设置，可一并删除 `%LOCALAPPDATA%\MusicDL\Soundtrack`。

## 本地运行

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r .\requirements.txt
.\.venv\Scripts\python.exe .\examples\claudeai-modern-web-music-player\desktop.py
```

仅启动 Web 后端时：

```powershell
.\.venv\Scripts\python.exe .\examples\claudeai-modern-web-music-player\app.py
# 浏览器打开 http://127.0.0.1:5000
```

## 构建便携版

```powershell
.\.venv\Scripts\python.exe -m pip install -r .\requirements-build.txt
.\scripts\build-portable.ps1
```

产物输出到 `artifacts\MusicDL-Portable-0.0.1-win-x64.exe`。构建脚本会：

- 读取根目录 `VERSION`
- 生成 Windows 文件版本信息
- 使用 PyInstaller 构建单文件 Windows x64 程序
- 输出当前文件大小与 SHA-256

`VERSION` 表示 MusicDL-Portable 的产品发布版本；底层 `musicdl` 依赖版本由 `requirements.txt` 单独约束。

如保留安装包构建流程，可运行：

```powershell
.\examples\claudeai-modern-web-music-player\build_windows.ps1
```

安装包使用 Inno Setup 6 编译，脚本位于 `installer\MusicDL.iss`。

## 发布新版本

项目沿用独立版本标签与独立 Release 的发布规则：

1. 在 `VERSION` 与 `installer\MusicDL.iss` 更新版本号。
2. 在 `release-notes-<版本>.txt` 中写入 3～6 条用户视角中文说明。
3. 执行 `scripts\build-portable.ps1 -Version <版本>`。
4. 执行 `scripts\publish-release.ps1 -Version <版本> -Commit -NotesFile .\release-notes-<版本>.txt`。

发布脚本会提交源码、创建 `v<版本>` 标签、推送 `main`，并创建包含便携版、`latest.json`、源码包和界面图的 GitHub Release。

## 项目结构

```text
examples/claudeai-modern-web-music-player/
  app.py                     Flask 后端：搜索、播放代理、歌词与下载
  desktop.py                 Windows 桌面窗口与托盘生命周期
  desktop_lifecycle.py       单实例与托盘辅助
  audio_session.py           系统媒体会话信息
  static/                    HTML / CSS / JS 界面
installer/                   Inno Setup 安装包脚本
scripts/                     构建、认证与发布脚本
docs/screenshot.png          界面截图
```

## 许可证与免责声明

本项目仅用于学习、研究与个人非商业用途，基于 PolyForm Noncommercial 1.0.0 发布。第三方组件与界面来源见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

软件不托管、不附带任何音乐文件，也不会绕过付费、订阅或 DRM 等访问控制。请遵守所在地区法律及各音乐平台的服务条款，支持正版内容。
