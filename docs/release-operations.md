# 发布、官网与签名更新操作说明

本文说明 **口语随身听制作器（GPL-3.0 免费开源版）** 的公开文件边界、静态官网部署与 Ed25519 签名自动更新流程。

- 官方仓库：<https://github.com/DiveIntoPresent/speaking-walkman>
- 官方下载页：<https://diveintopresent.github.io/speaking-walkman/tools/speaking-audio-maker/>
- 公开更新清单：<https://diveintopresent.github.io/speaking-walkman/updates.json>

## 公开材料与私有边界

每次发布使用独立版本号与独立 Git 标签（如 `v1.0.0`），不原地覆盖已公开版本的同名二进制文件。公开材料包含：

- **Windows 轻量 CPU 安装包**（`SpeakingAudioMaker-<version>-Setup.exe`，适合所有 64 位 Windows 10 / 11 用户，无需独立显卡）。
- （可选）**NVIDIA GPU 加速版**（通过 `tools/build_release.py --gpu` 在独立 CUDA 环境中构建，无 N 卡或遇异常自动回退 CPU）。
- 同版本源码压缩包（`SpeakingAudioMaker-<version>-source.zip`）与第三方依赖许可材料（`SpeakingAudioMaker-<version>-dependency-materials.zip`）。
- 官网静态页（含自动复制到官网 `downloads/` ASCII 路径的两份免费雅思参考题库 TXT、`release.json` / `release-data.js` 与可选微信/支付宝赞赏码）以及签名更新清单（`updates.json`）。

更新签名私钥（`update-signing.dpapi`）、加密备份 PEM、个人测试题库、私人项目与临时构建目录绝不进入公开仓库、安装包或网站目录。

## 两种清单的分工

1. **官网展示清单（`release.json` / `release-data.js`）**：由 `tools/build_site.py` 生成，供网页展示安装包下载链接、国内网盘分流、可选赞赏码、版本说明与 SHA-256。
2. **软件更新签名清单（`updates.json`）**：由 `tools/publish_update_manifest.py` 调用本机受 Windows DPAPI 保护的更新签名私钥（`update-signing.dpapi`）签发，包含 `key_id`、`payload`、`signature` 三个公开字段。客户端内置对应公钥，仅在验签通过且版本号高于当前版本时才提示更新。

> 签名私钥只保存在维护者本机，永远不上传 GitHub；公开托管在 GitHub Pages 的只是签好名的 `updates.json`。所有安装软件的客户端均直接读取该公开地址，无需用户登录 GitHub，也不会受 `api.github.com` 匿名限流影响。

## 首次配置更新签名密钥与 GitHub Pages

1. 若首次维护自己分支的签名更新，可在仓库外私密目录生成一把 Windows DPAPI 更新私钥：
   ```powershell
   python tools/publish_update_manifest.py --keygen "<private-dir>\update-signing.dpapi"
   ```
   将输出的 `key_id` 与 `public_key` 填入 `release-config.json` 的 `updates.trusted_keys`。
2. 在仓库 **Settings → Pages** 中启用 Pages（部署源选择 `gh-pages` 分支的 `/ (root)`）。
3. 核对 `release-config.json` 中的地址：
   - `distribution.repository_url`: `https://github.com/DiveIntoPresent/speaking-walkman`
   - `updates.manifest_url`: `https://diveintopresent.github.io/speaking-walkman/updates.json`
   - `updates.download_page`: `https://diveintopresent.github.io/speaking-walkman/tools/speaking-audio-maker/`

## 每次版本发布的标准步骤

1. **运行全量测试**：
   ```powershell
   python -m pytest -q
   node --test tests/*.cjs
   ```
2. **构建安装包与开源材料**：
   ```powershell
   python tools/build_release.py --nsis "<path-to-makensis.exe>" --licenses artifacts/licenses
   ```
3. **发布 GitHub Release（及可选国内网盘分流）**：
   - 推送版本标签（如 `v1.0.0`），在 GitHub Releases 页面上传 `SpeakingAudioMaker-<version>-Setup.exe`、`SpeakingAudioMaker-<version>-source.zip` 与 `SpeakingAudioMaker-<version>-dependency-materials.zip` 三个文件；
   - 可选：将安装包同步上传国内网盘，获取公开分享链接作为 `--mirror-url`。
4. **构建正式静态网站**：
   ```powershell
   python tools/build_site.py --production --output <site-dir> `
     --installer <Setup.exe> --source <source.zip> --materials <dependency-materials.zip> `
     --base-url https://github.com/DiveIntoPresent/speaking-walkman/releases/download/v1.0.0 `
     --mirror-url <可选国内网盘HTTPS链接>
   ```
   `build_site.py` 会自动把两份免费参考题库 TXT 复制到 `<site-dir>/downloads/ielts-2026-09-12-*.txt`（纯 ASCII 路径），避免 GitHub Releases 对中文文件名转义导致 404。
5. **生成并本地验签 `updates.json`**：
   ```powershell
   python tools/publish_update_manifest.py `
     --installer <Setup.exe> `
     --version 1.0.0 `
     --url https://github.com/DiveIntoPresent/speaking-walkman/releases/download/v1.0.0/SpeakingAudioMaker-1.0.0-Setup.exe `
     --key "<private-dir>\update-signing.dpapi" `
     --output <site-dir>\updates.json `
     --notes "版本更新说明"
   ```
   脚本会自动用 `app.updates.UpdateManager.validate()` 完成本地验签自检，确认通过后将 `<site-dir>` 推送到 `gh-pages` 分支即可生效。
6. **上线核验**：
   - 匿名浏览器打开官网下载页，核对安装包链接、两份免费题库 TXT、赞赏码及 SHA-256；
   - 在软件中点击「版本与更新 → 检查更新」，确认签名校验与下载页跳转正常。

## 软件检查与覆盖更新说明

- 软件默认启动后后台检查更新（最多每 24 小时一次），也可随时手动点击「检查更新」或取消勾选关闭自动检查；
- 请求仅读取公开 `updates.json`，不发送任何用户题库、录音或设备信息；
- 更新由用户自行下载并覆盖安装，不会自动下载或中断当前生成任务；项目数据、录音缓存保存在 `%LOCALAPPDATA%\SpeakingAudioMaker`，覆盖更新与默认卸载均完整保留。
