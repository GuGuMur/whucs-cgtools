"""课程数据包下载与安全解压。"""

from __future__ import annotations

import io
import tarfile
import zipfile
from pathlib import Path

from .errors import PlatformError

MAX_MEMBER_BYTES = 200 * 1024 * 1024


def _check_member(name: str) -> None:
    candidate = Path(name)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise PlatformError(f"压缩包包含不安全路径：{name}")
    if name.startswith(("/", "\\")):
        raise PlatformError(f"压缩包包含绝对路径：{name}")


def safe_extract_tar(data: bytes, dest: Path) -> list[Path]:
    written: list[Path] = []
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as archive:
        for member in archive.getmembers():
            _check_member(member.name)
            if member.issym() or member.islnk() or member.isdev():
                continue
            if member.isdir():
                (dest / member.name).mkdir(parents=True, exist_ok=True)
                continue
            if not member.isfile():
                continue
            if member.size > MAX_MEMBER_BYTES:
                raise PlatformError(f"压缩包成员过大：{member.name}")
            source = archive.extractfile(member)
            if source is None:
                continue
            target = dest / member.name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source.read())
            written.append(target)
    return written


def safe_extract_zip(data: bytes, dest: Path) -> list[Path]:
    written: list[Path] = []
    dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for info in archive.infolist():
            _check_member(info.filename)
            if info.is_dir():
                (dest / info.filename).mkdir(parents=True, exist_ok=True)
                continue
            if info.file_size > MAX_MEMBER_BYTES:
                raise PlatformError(f"压缩包成员过大：{info.filename}")
            target = dest / info.filename
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(archive.read(info))
            written.append(target)
    return written


def extract_auto(data: bytes, dest: Path) -> list[Path]:
    if data[:2] == b"\x1f\x8b" or data[:3] == b"BZh" or data[:6] == b"\xfd7zXZ\x00":
        return safe_extract_tar(data, dest)
    if data[:4] == b"PK\x03\x04":
        return safe_extract_zip(data, dest)
    if len(data) > 265 and data[257:262] == b"ustar":
        return safe_extract_tar(data, dest)
    raise PlatformError("无法识别的压缩包格式（既不是 tar 也不是 zip）")
