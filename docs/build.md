# 构建与复现指南

自有代码采用 **GPL-3.0-or-later** 开源；模型及第三方依赖按各自许可证分发。以下说明对应 **v1.0.0、Windows 10 / 11 x64、Python 3.12、Kokoro FP32**。

## 1. 创建独立开发环境

在项目根目录执行（目标虚拟环境目录必须尚不存在）：

```powershell
python tools/prepare_environment.py --venv .venv-cpu
.\.venv-cpu\Scripts\python.exe -m pytest
node --test tests/*.cjs
```

`tools/prepare_environment.py` 按 `requirements-lock.txt` 使用 `--no-deps` 安装锁定版本的运行与构建依赖，再安装 `requirements-dev.txt` 测试工具，并执行运行库唯一性检查、关键模块导入与 `pip check`。

> 注意：不要在同一个虚拟环境中混装 `onnxruntime`、`onnxruntime-gpu` 或 `onnxruntime-directml`，它们共享 Python 模块目录。如需测试或打包可选的 NVIDIA CUDA GPU 加速版，请另建独立虚拟环境并只安装 `onnxruntime-gpu` 及对应 CUDA 12 / cuDNN 9 运行库。

若受限测试环境无法写入系统默认 `%TEMP%`，可通过 pytest 参数 `--basetemp` 与 `-o cache_dir=...` 指定项目外的临时目录。

## 2. 下载公开模型与声线资源

```powershell
.\.venv-cpu\Scripts\python.exe tools/download_models.py --only fp32 voices license
```

下载脚本仅获取公开上游模型与许可文件，不上传任何本地数据。当前发行选定的资源记录在 `models/selected.json` 中，构建前会自动核对 SHA-256：

- **FP32 模型**（`models/kokoro-fp32.onnx`，约 325.5 MB），使用模型默认词表。
- **双声线裁剪包**（`models/voices-american.bin`），仅保留 `af_heart` 与 `am_michael` 两条声线数组（由 `tools/select_model.py fp32 --confirmed` 生成）。
- **模型许可**（`models/MODEL_LICENSE`，Apache-2.0），必须随包分发。

## 3. 收集第三方许可与来源材料

```powershell
.\.venv-cpu\Scripts\python.exe tools/collect_licenses.py --output artifacts/licenses --fetch-notices --fetch-sources
```

生成目录包含实际已安装依赖的版本清单（`inventory.json`）、许可证文本、Python 运行时许可、原生 DLL 哈希及 FFmpeg 构建配置。`upstream-sources/` 单独打包为 `dependency-materials.zip` 随发布提供，不塞入应用运行目录。

## 4. 构建桌面应用与 Windows 安装程序

版本号从 `app/build_info.py` 读取。

### 重新生成图标资产（可选）

`assets/icons/` 中已提交确定性生成的 SVG / PNG / ICO 图标与 MP3 封面。如需按脚本重绘，执行：

```powershell
.\.venv-cpu\Scripts\python.exe tools/build_icons.py
```

### 构建默认轻量 CPU 安装包

先准备已核验校验值的便携版 NSIS 3.12（`makensis.exe`），再运行：

```powershell
.\.venv-cpu\Scripts\python.exe tools/build_release.py `
  --licenses artifacts/licenses `
  --nsis "<path-to-portable-nsis>\makensis.exe"
```

- 仅准备源码包与资源校验而不冻结构建：附加 `--prepare-only`。
- 构建可选 NVIDIA CUDA GPU 加速版（需在独立 `onnxruntime-gpu` 环境中执行）：附加 `--gpu`。

每次构建输出到独立的 `artifacts/build-staging/<build-id>/release/` 目录，包含：

- `SpeakingAudioMaker-<version>/` 便携运行目录及同名 `.zip`
- `SpeakingAudioMaker-<version>-Setup.exe`（传入 `--nsis` 时生成，GPU 版为 `-GPU-Setup.exe`）
- `SpeakingAudioMaker-<version>-source.zip` 同版本源码包
- `SpeakingAudioMaker-<version>-dependency-materials.zip` 第三方依赖许可与上游来源材料
- `build-report.json` 构建与 SHA-256 校验报告

NSIS 3.12 便携编译器校验参考：Windows ZIP SHA-256 为 `56581f90db321581c5381193d796fffcf2d24b2f8fed2160a6c6a3baa67f2c4f`，同版本源码归档 SHA-256 为 `f3ed7a8e4aa2cf4e8cf47d3b563a02559e0cb4934db2662b2f9661b824e2b186`。

## 5. 冻结程序自检与安装验证

```powershell
.\SpeakingAudioMakerApp.exe --self-test
.\SpeakingAudioMakerApp.exe --no-browser --no-tray --data-dir "C:\Temp\sam-smoke-data" --port 0
```

也可在独立输出目录运行端到端冒烟脚本（不接触正常用户数据目录）：

```powershell
.\.venv-cpu\Scripts\python.exe tools/smoke_release.py `
  --exe "<release-dir>\SpeakingAudioMakerApp.exe" `
  --output "C:\Temp\sam-smoke-out" `
  --expected-version 1.0.0
```

安装程序默认安装到 `%LOCALAPPDATA%\Programs\SpeakingAudioMaker`，支持首次安装自选空文件夹，覆盖更新沿用已注册的 `InstallLocation`，卸载默认保留 `%LOCALAPPDATA%\SpeakingAudioMaker` 中的全部用户项目与录音缓存。
