# 第三方依赖与源码说明

口语随身听制作器的自有代码采用 **GPL-3.0-or-later** 免费开源。你可以按该许可证使用、修改和再分发。本项目不声明拥有语音模型、第三方库或用户导入内容的版权。

## 主要组成与许可

| 组件 | 许可及核对方式 |
|---|---|
| Kokoro-82M 模型、音色资源 | 上游 Apache-2.0；保留随模型取得的许可证（`models/MODEL_LICENSE`）和来源元数据（`models/selected.json`）。 |
| kokoro-onnx | MIT；实际安装版本和许可证由清单收集器保存。 |
| ONNX Runtime CPU 1.24.4、FastAPI、Pydantic、Uvicorn 等 | 各自许可证；以实际分发版本的许可证文件为准。 |
| pywebview、pythonnet、clr-loader、WebView2 SDK | 保留实际轮子和所携带原生组件的许可证；系统 WebView2 运行时由微软官方安装器提供，不打入应用包。 |
| cryptography | Apache-2.0 / BSD 双重许可材料与所携带 OpenSSL 等原生组件通知一并保留。 |
| NSIS 3.12 | 安装器构建工具，通知见 `installer/NSIS-COPYING.txt`；依赖材料中提供同版本上游源码与取得记录。 |
| phonemizer | GPL-3.0-or-later；提供对应源码及许可证。 |
| espeakng-loader | 加载器代码为 MIT；其携带的 eSpeak NG DLL 和数据按 eSpeak NG 独立条款处理。 |
| eSpeak NG | GPL-3.0-or-later（部分源文件含 Apache / BSD / UCD 通知）；保留原始通知及对应源码。 |
| PyAV | Python 绑定为 BSD-3-Clause；其 FFmpeg DLL 和外部编解码库各自许可仍适用。 |
| Mutagen 1.47.0 | GPL-2.0-or-later；纯 Python MP3 标签读写，保留 COPYING、版本元数据及同版本源码材料。 |
| FFmpeg 与附带库 | 记录 DLL 实际构建参数、版本及哈希；不以 PyAV 的 BSD 许可概括全部外部 DLL。 |
| SoundFile / libsndfile | Python 包与原生库条款不同；保留 BSD 与 LGPL 通知，并记录所携带编解码依赖。 |
| pystray | LGPLv3；保留许可证及源码材料。 |
| Python、NumPy、Pillow 及其原生依赖 | 保留各自通知；NumPy 许可证中包含 OpenBLAS 等组件通知。 |
| PyInstaller 启动器 | 保留其 GPL 及打包例外说明；例外不替代应用依赖自身条款。 |

v1.0.0 默认安装包仅携带 `onnxruntime==1.24.4` CPU 运行时，不捆绑 DirectML 或 CUDA。如在独立环境中通过 `--gpu` 构建可选 NVIDIA CUDA 版本，需同步收集 `onnxruntime-gpu` 与对应 CUDA / cuDNN 运行库的许可声明。

## 已收集材料与开源合规边界

运行 `tools/collect_licenses.py` 可生成实际版本清单、已安装轮子中的许可证、原生库哈希和 FFmpeg 配置。添加 `--fetch-notices --fetch-sources` 会获取公开补充通知、eSpeak NG / FFmpeg 上游源码及可取得的 Python 源码发布包。

当前 PyAV 16.0.1 Windows 轮子使用的 FFmpeg 库包含多种外部 DLL，即使未被本工具主动调用，只要随包分发，其对应许可与源码边界均在 `inventory.json` 中如实记录（状态标记为 `inventory_complete_source_verification_pending`）。

每次发布二进制安装包时，同版本应用源码包（`source.zip`）与第三方依赖许可材料（`dependency-materials.zip`）均在同一 GitHub Release 页面公开提供。

## 上游依据

- [Kokoro 模型](https://huggingface.co/hexgrad/Kokoro-82M)
- [kokoro-onnx](https://github.com/thewh1teagle/kokoro-onnx)
- [phonemizer](https://github.com/bootphon/phonemizer)
- [espeakng-loader 与构建脚本](https://github.com/thewh1teagle/espeakng-loader)
- [eSpeak NG 1.52.0](https://github.com/espeak-ng/espeak-ng/tree/1.52.0)
- [PyAV 16.0.1 的 FFmpeg 资源配置](https://github.com/PyAV-Org/PyAV/blob/v16.0.1/scripts/ffmpeg-latest.json)
- [PyAV FFmpeg 构建仓库](https://github.com/PyAV-Org/pyav-ffmpeg)
- [FFmpeg 分发说明](https://ffmpeg.org/legal.html)
- [SoundFile](https://github.com/bastibe/python-soundfile)
- [pystray](https://github.com/moses-palmer/pystray)
- [ONNX Runtime CPU](https://pypi.org/project/onnxruntime/1.24.4/)
- [pywebview](https://github.com/r0x0r/pywebview)
- [cryptography](https://github.com/pyca/cryptography)
- [NSIS 许可](https://nsis.sourceforge.io/License)
