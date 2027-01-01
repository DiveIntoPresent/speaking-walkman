"""Build the static download site (local preview or production) from an explicit public-file allowlist."""
from __future__ import annotations

import argparse
from datetime import date
import hashlib
import json
from pathlib import Path
import shutil
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for data in iter(lambda: f.read(1048576), b""):
            h.update(data)
    return h.hexdigest()


def _valid_https(url: str) -> str:
    value = str(url or "").strip()
    if not value:
        return ""
    parsed = urlparse(value)
    if parsed.scheme != "https" or not parsed.netloc or "@" in parsed.netloc:
        raise ValueError(f"外链必须为无凭据的 HTTPS 地址：{value}")
    return value


def _default_distribution() -> dict:
    cfg_path = ROOT / "release-config.json"
    if cfg_path.is_file():
        try:
            data = json.loads(cfg_path.read_text("utf-8-sig"))
            if isinstance(data, dict) and isinstance(data.get("distribution"), dict):
                return data["distribution"]
        except (OSError, ValueError):
            pass
    return {}


def build(output: Path, installer: Path, source: Path, materials: Path, *,
          production: bool = False, base_url: str = "", mirror_url: str = "",
          support_url: str = "", bundles_url: str = "", author_url: str = "",
          repository_url: str = "", notes_file: Path | None = None):
    output = output.resolve()
    if output.exists():
        raise ValueError("选择不存在的新预览目录，不覆盖旧版本。")
    for path in (installer, source, materials):
        if not path.is_file():
            raise ValueError("公开下载材料不完整。")
    if installer.suffix.lower() != ".exe" or source.suffix.lower() != ".zip" or materials.suffix.lower() != ".zip":
        raise ValueError("安装包及源码材料类型无效。")
    base_url = _valid_https(base_url).rstrip("/") + "/" if base_url else ""
    dist = _default_distribution()
    mirror_url = _valid_https(mirror_url)
    support_url = _valid_https(support_url or dist.get("support_url", ""))
    bundles_url = _valid_https(bundles_url or dist.get("bundles_url", ""))
    author_url = _valid_https(author_url or dist.get("author_url", ""))
    repository_url = _valid_https(repository_url or dist.get("repository_url", ""))

    shutil.copytree(ROOT / "website", output, ignore=shutil.ignore_patterns("dist", "__pycache__"))
    downloads = output / "downloads"
    if not base_url:
        downloads.mkdir()
    info = {}
    exec((ROOT / "app/build_info.py").read_text("utf-8-sig"), info)
    version = info["VERSION"]
    if notes_file is not None:
        notes = notes_file.read_text("utf-8-sig").strip()
    else:
        notes = (
            f"{version}：完全免费开源（GPL-3.0）发布。支持 UTF-8 / GBK / UTF-16 自动识别、"
            "AI 格式整理提示词、Part/话题筛选、3 秒声线试听、通勤/考场/慢速练习预设、"
            "读音规则全题同步、桌面端免解压保存到文件夹，以及支持倍速/后退 5 秒/单题循环/盲听的离线播放器。"
        )
    manifest = {
        "schema": 1,
        "version": version,
        "date": date.today().isoformat(),
        "preview_only": not production,
        "distribution_mode": dist.get("mode", "free_open_source"),
        "files": {},
        "installer_size_mib": round(installer.stat().st_size / 1048576, 1),
        "notes": notes,
    }
    for key, val in (("mirror_url", mirror_url), ("support_url", support_url),
                     ("bundles_url", bundles_url), ("author_url", author_url),
                     ("repository_url", repository_url)):
        if val:
            manifest[key] = val

    # Bundle optional WeChat/Alipay tip QR code images when present in assets/support/.
    tip_qr_codes = []
    support_src = ROOT / "assets" / "support"
    if support_src.is_dir():
        support_dst = output / "assets" / "support"
        for channel, label in (("wechat", "微信赞赏"), ("alipay", "支付宝支持")):
            for ext in (".jpg", ".jpeg", ".png", ".webp"):
                candidate = support_src / f"{channel}-tip{ext}"
                if candidate.is_file():
                    support_dst.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(candidate, support_dst / candidate.name)
                    tip_qr_codes.append({
                        "id": channel,
                        "label": label,
                        "url": f"assets/support/{candidate.name}",
                    })
                    break
    if tip_qr_codes:
        manifest["tip_qr_codes"] = tip_qr_codes

    def add(name: str, path: Path, *, force_local: bool = False, local_filename: str | None = None):
        if base_url and not force_local:
            url = base_url + path.name
        else:
            downloads.mkdir(exist_ok=True)
            out_name = local_filename or path.name
            target = downloads / out_name
            shutil.copy2(path, target)
            url = "downloads/" + out_name
        manifest["files"][name] = {
            "name": path.name,
            "url": url,
            "size": path.stat().st_size,
            "sha256": digest(path),
        }

    add("installer", installer)
    add("source", source)
    add("licenses", materials)
    banks = json.loads((ROOT / "assets/banks/manifest.json").read_text("utf-8-sig"))
    for identifier, bank in zip(("bankQa", "bankQuestions"), banks["banks"]):
        path = ROOT / "assets/banks" / bank["filename"]
        if digest(path) != bank["sha256"]:
            raise ValueError("参考题库校验失败。")
        # Host small bank TXT files directly under site downloads/ with ASCII paths so
        # GitHub Releases filename sanitization never breaks Chinese TXT downloads.
        add(identifier, path, force_local=bool(base_url),
            local_filename=(bank["id"] + ".txt") if base_url else None)

    text = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    (output / "release.json").write_text(text, "utf-8")
    # A JS metadata copy also permits a double-click local preview without fetch/file restrictions.
    (output / "release-data.js").write_text("window.SAM_RELEASE = " + text.rstrip() + ";\n", "utf-8")
    page = output / "tools/speaking-audio-maker/index.html"
    page.write_text(
        page.read_text("utf-8").replace(
            '<script src="../../assets/site.js"',
            '<script src="../../release-data.js"></script><script src="../../assets/site.js"',
        ),
        "utf-8",
    )
    return manifest


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("output", "installer", "source", "materials"):
        p.add_argument("--" + name, type=Path, required=True)
    p.add_argument("--production", action="store_true", help="Mark output as a production site instead of local preview")
    p.add_argument("--base-url", default="", help="HTTPS base URL (e.g. R2/GitHub Releases) for download files")
    p.add_argument("--mirror-url", default="", help="Optional domestic HTTPS mirror link")
    p.add_argument("--support-url", default="", help="Optional HTTPS tip/support page")
    p.add_argument("--bundles-url", default="", help="Optional HTTPS audio-bundles page")
    p.add_argument("--author-url", default="", help="Optional HTTPS author homepage")
    p.add_argument("--repository-url", default="", help="Optional HTTPS source repository URL")
    p.add_argument("--notes-file", type=Path, default=None, help="Optional UTF-8 file containing release notes")
    args = p.parse_args()
    result = build(
        args.output, args.installer, args.source, args.materials,
        production=args.production, base_url=args.base_url, mirror_url=args.mirror_url,
        support_url=args.support_url, bundles_url=args.bundles_url, author_url=args.author_url,
        repository_url=args.repository_url, notes_file=args.notes_file,
    )
    print(json.dumps({"version": result["version"], "public_files": len(result["files"]),
                      "preview_only": result["preview_only"]}))
