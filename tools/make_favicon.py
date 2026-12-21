"""newsreader/static の PNG から favicon.ico を作る(標準ライブラリのみ)。

ICO の中身は PNG をそのまま格納する形式(Windows Vista 以降・主要ブラウザ対応)。
アイコンを差し替えたら PNG を書き出し直してから実行する:
    python tools/make_favicon.py
"""
from __future__ import annotations

from pathlib import Path

STATIC = Path(__file__).resolve().parent.parent / "newsreader" / "static"
SOURCES = ["favicon-32.png", "icon-192.png"]


def png_size(data: bytes) -> tuple[int, int]:
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("PNG ではありません")
    return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")


def u16(n: int) -> bytes:
    return n.to_bytes(2, "little")


def u32(n: int) -> bytes:
    return n.to_bytes(4, "little")


def build_ico(images: list[bytes]) -> bytes:
    header = u16(0) + u16(1) + u16(len(images))
    offset = 6 + 16 * len(images)
    entries, payload = b"", b""
    for data in images:
        w, h = png_size(data)
        # 幅・高さ(256 は 0)、色数、予約、プレーン数、ビット数、サイズ、オフセット
        entries += bytes([w % 256, h % 256, 0, 0]) + u16(1) + u16(32) + u32(len(data)) + u32(offset + len(payload))
        payload += data
    return header + entries + payload


def main() -> None:
    images = [(STATIC / name).read_bytes() for name in SOURCES]
    out = STATIC / "favicon.ico"
    out.write_bytes(build_ico(images))
    print(f"{out} を作成しました({out.stat().st_size} バイト)")


if __name__ == "__main__":
    main()
