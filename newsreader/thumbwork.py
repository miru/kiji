"""サムネイルの縮小を行う子プロセスの本体(thumbs.shrink が 1 枚ごとに起動する)。

外部のサイトから取ってきた画像を Pillow で解析するので、アプリ本体とは別のプロセスで動かす。
- 解析の前に、使えるメモリ(RLIMIT_AS)・CPU 時間(RLIMIT_CPU)・書き出せるファイルの大きさ(RLIMIT_FSIZE)を絞る。
  画像の解析器に不具合(メモリの破壊・無限ループ・大量の確保)があっても、この子プロセスが止まるだけで済む。
- 受け付ける形式は JPEG・PNG・GIF・WebP だけ(Image.open の formats で、それ以外の解析器は使わない)。
- 画素数・幅と高さ・縦横比を先に確かめ、展開(load)の前に断る。
- 縮小には thumbnail(reducing_gap=None)を使う(JPEG の draft による縮小読み込みは使わない)。
- 書き出す WebP には EXIF・ICC などの付加情報を入れない(位置情報などを残さない)。

入力: 標準入力に画像のバイト列。出力: 成功なら標準出力に WebP のバイト列を書いて終了コード 0。
断ったときは終了コード 2(理由は標準エラーに短く)。
"""
from __future__ import annotations

import io
import sys

MAX_INPUT = 8 * 1024 * 1024        # 受け取る画像の大きさの上限(バイト)。thumbs.MAX_IMAGE_BYTES 以上にする
MAX_PIXELS = 24_000_000            # 画素数の上限(これより大きい画像は展開しない)
MIN_SIDE = 50                      # 幅・高さの下限(1px のトラッキング画像や小さなアイコンを除く)
MAX_ASPECT = 4.0                   # 縦横比の上限(細長いバナーを除く)
MAX_SIDE = 480                     # 縮小後の長い辺の上限(一覧の 120×80 と、おすすめのカードの 2 倍の密度に足りる大きさ)
QUALITY = 78
FORMATS = ("JPEG", "PNG", "GIF", "WEBP")

MEMORY_LIMIT = 768 * 1024 * 1024   # 子プロセスが使えるアドレス空間
CPU_SECONDS = 8


def _limit() -> None:
    try:
        import resource
    except ImportError:  # pragma: no cover - Linux 以外
        return
    for name, value in (("RLIMIT_AS", MEMORY_LIMIT), ("RLIMIT_CPU", CPU_SECONDS), ("RLIMIT_FSIZE", 0),
                        ("RLIMIT_CORE", 0)):
        kind = getattr(resource, name, None)
        if kind is None:
            continue
        try:
            resource.setrlimit(kind, (value, value))
        except (ValueError, OSError):
            pass


class Rejected(Exception):
    pass


def convert(data: bytes) -> bytes:
    """画像を確かめて縮小し、WebP にする。使えない画像なら Rejected。"""
    from PIL import Image, ImageOps

    if not data or len(data) > MAX_INPUT:
        raise Rejected("size")
    Image.MAX_IMAGE_PIXELS = MAX_PIXELS
    try:
        im = Image.open(io.BytesIO(data), formats=FORMATS)
    except Exception as e:  # 形式が違う・壊れている・画素数が多すぎる(DecompressionBombError など)
        raise Rejected(type(e).__name__) from None
    with im:
        w, h = im.size
        if w < MIN_SIDE or h < MIN_SIDE:
            raise Rejected("small")
        if w * h > MAX_PIXELS:
            raise Rejected("pixels")
        if max(w, h) / min(w, h) > MAX_ASPECT:
            raise Rejected("aspect")
        try:
            im.load()  # 動く画像(GIF・WebP)は最初の 1 枚だけを使う
            if im.format == "JPEG":
                im = ImageOps.exif_transpose(im)  # 写真の向き(EXIF の Orientation)を反映する
            if im.mode in ("RGBA", "LA", "PA") or (im.mode == "P" and "transparency" in im.info):
                im = im.convert("RGBA")
            else:
                im = im.convert("RGB")
            im.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS, reducing_gap=None)
            out = io.BytesIO()
            im.save(out, "WEBP", quality=QUALITY, method=4)
        except Rejected:
            raise
        except Exception as e:
            raise Rejected(type(e).__name__) from None
    return out.getvalue()


def main() -> int:  # pragma: no cover - 子プロセスで動く(試験は thumbs.shrink 経由)
    _limit()
    data = sys.stdin.buffer.read(MAX_INPUT + 1)
    try:
        out = convert(data)
    except Rejected as e:
        sys.stderr.write(f"rejected: {e}\n"[:200])
        return 2
    except MemoryError:
        sys.stderr.write("rejected: memory\n")
        return 2
    sys.stdout.buffer.write(out)
    sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
