# 口语随身听制作器（Speaking Walkman）

Windows 本机离线英语口语随身听制作工具（**GPL-3.0 免费开源**）：**载入 TXT → 筛选修改与试听 → 设置声音和练习预设 → 生成带同步字幕的 MP3 随身听与离线播放器**。

- **官方下载页（含免费雅思参考题库）**：<https://diveintopresent.github.io/speaking-walkman/tools/speaking-audio-maker/>
- **GitHub Releases（安装包 / 源码包 / 依赖许可包）**：<https://github.com/DiveIntoPresent/speaking-walkman/releases/latest>
- **开源仓库**：<https://github.com/DiveIntoPresent/speaking-walkman>

## 核心特点

- **完全免费开源**：遵循 GPL-3.0 协议完全免费开源，完整功能全部开放（每项目最多 1000 题），无需注册、无需账号、不上传任何题库与录音；软件左侧「免费开源 · 支持作者」提供微信/支付宝随缘赞赏码。
- **本机离线合成与 GPU 自动加速回退**：内置 Kokoro FP32 完整精度语音模型与 Heart（美式女声）/ Michael（美式男声），默认轻量安装包（约 350 MB）纯本机 CPU 离线运行（4 核以上自动预留核心余量并关闭忙等自旋，5 分钟空闲自动卸载模型释放内存）；在安装 `onnxruntime-gpu` 的 NVIDIA CUDA 环境或独立 `--gpu` 加速包下，自动检测可用 N 卡并通过真实推理自检后加速，无显卡或异常时自动无缝回退 CPU 并保留进度。
- **低门槛 TXT 导入与整理**：
  - 自动兼容 **UTF-8（含 BOM）、GBK / GB18030、UTF-16LE / UTF-16BE** 编码，自动剔除零宽不可见字符。
  - 内置两份免费雅思参考题库（**当前为上一季 2026 年 9–12 月参考题库**，版本 `2026.10.23`，各 588 题、88 话题、225 提示点：问答版 & 纯问题版；**后续新题季稳定后会陆续随版本更新**，也随时可导入你自己的最新 TXT）。
  - 内置带完整多场景范例与反例的「**格式整理提示词**」，可将最新题库 / PDF / Word / 笔记交给任意大语言模型（DeepSeek / ChatGPT / 豆包等）一次整理为标准 TXT；格式出错可打开修错弹窗定位修改，且关闭/切换未保存修改前有防误丢确认。
  - 保存后自动折叠原文编辑区，让题目列表成为视觉主舞台。
- **高效筛选、试听与批量读音同步**：
  - 题目列表支持 **Part 快捷胶囊筛选**（全部 / Part 1 / Part 2 / Part 3 / 未分类）、**话题下拉筛选**、问答/纯问题/已选过滤及多关键词 / `#18` 原编号搜索。
  - 选声线旁提供 **3 秒本地样本试听**（零等待、不触发模型加载），并提供 **通勤磨耳朵 / 考场自测（15-120-30s）/ 慢速精听** 三个快捷练习预设。
  - 常见英文斜杠选项（如 `him/her`、`shop/store/company`、`himself/herself`、`movies/films`、`work/study`）以及英文时间与缩写（如 `8:00`、`9:30`、`Mr.`、`Dr.`、`a.m.`、`U.S.`、`e.g.`）自动自然朗读，字幕保留原文；单题「读音调整」支持**一键同步到本项目全题**。
  - 插入、删除或调整 TXT 题目顺序时，未改动的题目按内容签名自动保留读音规则并复用已有语音缓存。
- **即拿即用的成品与增强离线播放器**：
  - 桌面端支持**一键保存到电脑文件夹（免解压）**，也支持下载成品 ZIP。
  - 可分别或同时勾选「完整录音」与「分段录音」（新项目默认分段；普通分段完整内嵌字幕 ≤ 9,500 字符，兼顾 iPhone 网易云云盘等播放器歌词显示），所有 MP3 内嵌 ID3v2.3 USLT/SYLT 同步字幕与绿色封面，并消除同段句间 160ms 歌词闪烁。
  - 随成品附带的离线 `index.html` 播放器与主界面视觉统一，支持 **0.75× / 1.0× / 1.25× / 1.5× 倍速**、**后退 5 秒**、**单题循环**、**盲听模式（遮罩字幕）**、当前题高亮及实时搜索。

## 系统要求与数据

- **运行环境**：64 位 Windows 10 / 11，建议四核 CPU、16 GB 内存，无需独立显卡。缺少 WebView2 时安装程序会联网补齐；安装完成后全程可断网使用。
- **SmartScreen 提示**：个人开源软件未购买商业代码签名证书，首次安装若弹出 Windows「已保护你的电脑」，核对下载页 SHA-256 后点击「更多信息 → 仍要运行」即可。
- **程序与数据分离**：用户数据保存在 `%LOCALAPPDATA%\SpeakingAudioMaker`，覆盖更新保留项目、音频和缓存；卸载默认保留用户数据（即便主程序被安全软件误隔离也能安全完成卸载），已导出的外部成品永远不受影响。
- **旧版数据导入**：在「版本与更新」弹窗底部提供「导入旧版数据」入口，可安全复制并迁移旧便携目录中的 `data` 数据。

## 开发与测试

- Python 3.12（独立虚拟环境安装 `requirements-dev.txt`，精确锁定版本见 `requirements-lock.txt`，默认仅使用 CPU `onnxruntime`）。
- 准备独立虚拟环境：`python tools/prepare_environment.py --venv .venv-cpu`
- 下载语音模型：`python tools/download_models.py --only fp32 voices license`
- 启动应用：`python launcher.py`
- 后端测试：`python -m pytest`
- 前端测试：`node --test tests/*.cjs`
- 静态下载页构建：`python tools/build_site.py --output <dir> --installer <exe> --source <src.zip> --materials <lic.zip> [--production --base-url https://...]`
- 签名更新清单生成：`python tools/publish_update_manifest.py --installer <exe> --version 1.0.0 --url https://... --key <update-signing.dpapi> --output <site>/updates.json`
- 可选 NVIDIA GPU 加速包构建（需在独立 `onnxruntime-gpu` 环境中）：`python tools/build_release.py --gpu ...`

## 许可与文档

源码采用 **GPL-3.0-or-later** 开源，模型与第三方依赖各自保留其许可证。

- [使用说明](docs/user-guide.md)
- [构建与复现](docs/build.md)
- [发布与更新流程](docs/release-operations.md)
- [版本更新说明](docs/release-notes.md)
- [第三方依赖与许可](docs/third-party-licenses.md)
