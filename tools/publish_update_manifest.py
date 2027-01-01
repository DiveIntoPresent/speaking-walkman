"""Generate and self-verify a signed public updates.json manifest for GitHub Pages / CDN hosting."""
from __future__ import annotations

import argparse
import base64
import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import uuid

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.licensing import MAJOR, PRODUCT, SCHEMA, b64encode, signature_message
from app.updates import UpdateManager, https_url

# Preserves byte-for-byte compatibility with existing Windows DPAPI update-signing keys.
_DPAPI_ENTROPY = b"speaking-audio-maker:seller-private-key:v1"


class SigningError(ValueError):
    """Safe error that never interpolates private key bytes or passphrases."""


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


def _current_sid() -> str:
    token = wintypes.HANDLE()
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    advapi.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                          wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    advapi.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), 0x8, ctypes.byref(token)):
        raise SigningError("无法读取当前用户权限，未创建私密文件。")
    try:
        needed = wintypes.DWORD()
        advapi.GetTokenInformation(token, 1, None, 0, ctypes.byref(needed))
        buffer = ctypes.create_string_buffer(needed.value)
        if not advapi.GetTokenInformation(token, 1, buffer, needed, ctypes.byref(needed)):
            raise SigningError("无法读取当前用户权限，未创建私密文件。")
        sid = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0]
        value = wintypes.LPWSTR()
        if not advapi.ConvertSidToStringSidW(sid, ctypes.byref(value)):
            raise SigningError("无法读取当前用户权限，未创建私密文件。")
        try:
            return value.value
        finally:
            kernel.LocalFree(value)
    finally:
        kernel.CloseHandle(token)


def _secure_path(path: Path, *, directory: bool = False) -> None:
    if os.name != "nt":
        path.chmod(0o700 if directory else 0o600)
        return
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
    advapi.SetFileSecurityW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p]
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    descriptor = ctypes.c_void_p()
    sddl = f"D:P(A;{'OICI' if directory else ''};FA;;;{_current_sid()})"
    if not advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, 1, ctypes.byref(descriptor), None):
        raise SigningError("无法设置私密文件权限，请检查本地文件夹权限。")
    try:
        if not advapi.SetFileSecurityW(str(path), 0x80000004, descriptor):
            raise SigningError("无法限制私密文件的访问权限，请选择当前用户可管理的本地文件夹。")
    finally:
        kernel.LocalFree(descriptor)


def _atomic_new_bytes(path: Path, data: bytes, *, secure: bool = True) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name("." + path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            if secure:
                _secure_path(temp)
            with os.fdopen(fd, "wb") as stream:
                fd = -1
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        finally:
            if fd != -1:
                os.close(fd)
        if os.name == "nt":
            os.rename(temp, path)
        else:
            os.link(temp, path)
    except FileExistsError:
        raise SigningError("目标文件已存在，请选择新文件名；不会覆盖已有密钥。") from None
    except OSError:
        raise SigningError("文件保存失败，请检查本地磁盘空间与文件夹权限。") from None
    finally:
        temp.unlink(missing_ok=True)


def _dpapi(value: bytes, *, decrypt: bool = False) -> bytes:
    if os.name != "nt":
        raise SigningError("Windows 用户加密仅可在 Windows 使用；其他环境请使用口令加密 PEM。")
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    raw = ctypes.create_string_buffer(value)
    entropy = ctypes.create_string_buffer(_DPAPI_ENTROPY)
    source = _Blob(len(value), ctypes.cast(raw, ctypes.POINTER(ctypes.c_ubyte)))
    extra = _Blob(len(_DPAPI_ENTROPY), ctypes.cast(entropy, ctypes.POINTER(ctypes.c_ubyte)))
    output = _Blob()
    if decrypt:
        fn = crypt.CryptUnprotectData
        fn.argtypes = [ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.POINTER(_Blob),
                       ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob)]
        success = fn(ctypes.byref(source), None, ctypes.byref(extra), None, None, 1, ctypes.byref(output))
    else:
        fn = crypt.CryptProtectData
        fn.argtypes = [ctypes.POINTER(_Blob), wintypes.LPCWSTR, ctypes.POINTER(_Blob),
                       ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob)]
        success = fn(ctypes.byref(source), "SpeakingAudioMaker update signing key", ctypes.byref(extra),
                     None, None, 1, ctypes.byref(output))
    if not success:
        raise SigningError("私钥加密或解密失败。Windows 用户加密文件需要原电脑和原用户；换机请恢复口令备份。")
    try:
        return ctypes.string_at(output.pbData, output.cbData)
    finally:
        kernel.LocalFree(output.pbData)


def public_key_info(private_key: Ed25519PrivateKey) -> dict:
    raw = private_key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return {"key_id": "ed25519-" + hashlib.sha256(raw).hexdigest()[:16],
            "public_key": b64encode(raw)}


def keygen(path: Path, password: str | None = None) -> dict:
    """Create a new update-signing private key (Windows DPAPI by default, or encrypted PEM)."""
    path = Path(path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    _secure_path(path.parent, directory=True)
    if path.exists():
        raise SigningError("私钥文件已存在，不会覆盖；请使用已有私钥或另选新文件名。")
    key = Ed25519PrivateKey.generate()
    info = public_key_info(key)
    if password is None:
        raw = key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                                serialization.NoEncryption())
        data = json.dumps({"format": "sam-dpapi-v1", **info,
                           "encrypted_key": base64.b64encode(_dpapi(raw)).decode("ascii")},
                          ensure_ascii=True).encode("utf-8")
    else:
        if not isinstance(password, str) or len(password) < 12:
            raise SigningError("加密口令至少需要 12 个字符。")
        data = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                 serialization.BestAvailableEncryption(password.encode("utf-8")))
    _atomic_new_bytes(path, data)
    return info


def load_private_key(path: Path, password: str | None = None) -> Ed25519PrivateKey:
    try:
        path = Path(path)
        if path.stat().st_size > 32768:
            raise ValueError
        data = path.read_bytes()
        if data.startswith(b"{"):
            value = json.loads(data)
            if value.get("format") != "sam-dpapi-v1":
                raise ValueError
            raw = _dpapi(base64.b64decode(value["encrypted_key"], validate=True), decrypt=True)
            key = Ed25519PrivateKey.from_private_bytes(raw)
            if public_key_info(key) != {k: value[k] for k in ("key_id", "public_key")}:
                raise ValueError
        else:
            if b"BEGIN ENCRYPTED PRIVATE KEY" not in data or password is None:
                raise SigningError("请选择 Windows 加密私钥，或提供加密 PEM 备份的口令；不接受明文私钥。")
            key = serialization.load_pem_private_key(data, password=password.encode("utf-8"))
            if not isinstance(key, Ed25519PrivateKey):
                raise ValueError
        return key
    except SigningError:
        raise
    except (OSError, ValueError, TypeError, KeyError, UnicodeError):
        raise SigningError("无法解锁私钥，请检查文件、原 Windows 用户或备份口令。") from None


def sign_document(private_key: Ed25519PrivateKey, key_id: str, payload: dict, *, purpose: str = "release") -> dict:
    if purpose != "release" or not isinstance(payload, dict):
        raise SigningError("签名用途或资料格式不正确。")
    if key_id != public_key_info(private_key)["key_id"]:
        raise SigningError("公钥标识与当前私钥不匹配。")
    reserved = {"schema": SCHEMA, "purpose": purpose, "product": PRODUCT, "major": MAJOR}
    if any(k in payload and (type(payload[k]) is not type(v) or payload[k] != v)
           for k, v in reserved.items()):
        raise SigningError("签名资料中的产品、用途或大版本不匹配。")
    body = {**payload, **reserved}
    return {"key_id": key_id, "payload": body,
            "signature": b64encode(private_key.sign(signature_message(body)))}


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1048576), b""):
            h.update(chunk)
    return h.hexdigest()


def build_and_sign_manifest(
    *,
    installer: Path,
    version: str,
    installer_url: str,
    key_path: Path,
    output: Path,
    notes: str = "",
    channel: str = "stable",
    release_config_path: Path | None = None,
    overwrite: bool = False,
) -> dict:
    installer = Path(installer).resolve()
    if not installer.is_file():
        raise ValueError(f"找不到安装包文件：{installer}")
    if not https_url(installer_url):
        raise ValueError(f"安装包下载地址必须为无凭据 HTTPS URL：{installer_url}")
    if channel not in {"stable", "rc"}:
        raise ValueError("更新渠道仅支持 stable 或 rc。")
    output = Path(output).resolve()
    if output.exists() and not overwrite:
        raise ValueError(f"目标文件已存在：{output}（如需覆盖请显式传入 --overwrite）")

    key = load_private_key(Path(key_path))
    pub = public_key_info(key)
    payload = {
        "schema": SCHEMA,
        "purpose": "release",
        "product": PRODUCT,
        "major": MAJOR,
        "version": version.strip(),
        "channel": channel,
        "published_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "notes": notes.strip(),
        "installer": {
            "url": installer_url.strip(),
            "sha256": _sha256(installer),
            "size": installer.stat().st_size,
        },
    }
    signed = sign_document(key, pub["key_id"], payload, purpose="release")

    # Self-verify against the exact UpdateManager validation rules before writing.
    cfg_path = release_config_path or (ROOT / "release-config.json")
    updates_cfg = {}
    if cfg_path.is_file():
        data = json.loads(cfg_path.read_text("utf-8-sig"))
        if isinstance(data, dict) and isinstance(data.get("updates"), dict):
            updates_cfg = dict(data["updates"])
    trusted = dict(updates_cfg.get("trusted_keys") or {})
    if pub["key_id"] not in trusted:
        trusted[pub["key_id"]] = pub["public_key"]
    verify_cfg = {
        "channel": channel,
        "manifest_url": updates_cfg.get("manifest_url") or "https://example.test/updates.json",
        "download_page": updates_cfg.get("download_page") or "https://example.test/download/",
        "trusted_keys": trusted,
    }
    with tempfile.TemporaryDirectory(prefix="sam-verify-update-") as tmp:
        manager = UpdateManager(Path(tmp), verify_cfg, "1.0.0")
        verified = manager.validate(signed)

    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(signed, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {
        "saved": True,
        "path": str(output),
        "version": verified["version"],
        "channel": channel,
        "key_id": pub["key_id"],
        "installer_sha256": verified["installer"]["sha256"],
        "installer_size": verified["installer"]["size"],
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keygen", type=Path, default=None, help="Generate a new Windows DPAPI update-signing key and print its public key info")
    parser.add_argument("--installer", type=Path, help="Final Setup.exe file path")
    parser.add_argument("--version", help="Release version, e.g. 1.0.0")
    parser.add_argument("--url", help="Public HTTPS download URL of Setup.exe")
    parser.add_argument("--key", type=Path, help="Path to update-signing.dpapi private key")
    parser.add_argument("--output", type=Path, help="Output path for signed updates.json")
    parser.add_argument("--channel", choices=("stable", "rc"), default="stable")
    parser.add_argument("--notes", default="", help="Release notes text")
    parser.add_argument("--notes-file", type=Path, default=None, help="UTF-8 file containing release notes")
    parser.add_argument("--overwrite", action="store_true", help="Allow overwriting an existing updates.json")
    args = parser.parse_args(argv)
    if args.keygen is not None:
        print(json.dumps(keygen(args.keygen), ensure_ascii=False, indent=2))
        return 0
    missing = [name for name in ("installer", "version", "url", "key", "output") if not getattr(args, name)]
    if missing:
        parser.error("the following arguments are required: " + ", ".join("--" + m for m in missing))
    notes = args.notes_file.read_text("utf-8-sig") if args.notes_file else args.notes
    result = build_and_sign_manifest(
        installer=args.installer,
        version=args.version,
        installer_url=args.url,
        key_path=args.key,
        output=args.output,
        notes=notes,
        channel=args.channel,
        overwrite=args.overwrite,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
