"""캡처 프레임(BGR/BGRX 픽셀 버퍼 뷰)과 픽셀 값 변환.

실행 엔진(processor), 화면 백엔드, 점 위치 확인이 함께 쓴다.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol, cast

from PIL import Image

Pixel = tuple[int, int, int]
ImageBytes = bytes | bytearray | memoryview


class ScreenShotLike(Protocol):
    """mss.screenshot.ScreenShot 중 실제로 쓰는 부분.

    mss 는 Windows 전용 의존성이라 macOS 에는 설치되지 않는다. 타입 검사가
    그 패키지를 필요로 하지 않도록 구조만 적어 둔다.
    """

    width: int
    height: int
    raw: bytearray


@dataclass(frozen=True)
class ImageFrame:
    width: int
    height: int
    data: ImageBytes
    row_stride: int
    pixel_stride: int
    offset: int = 0

    @classmethod
    def from_screenshot(cls, screenshot: ScreenShotLike) -> "ImageFrame":
        return cls(
            width=screenshot.width,
            height=screenshot.height,
            data=memoryview(screenshot.raw),
            row_stride=screenshot.width * 4,
            pixel_stride=4,
        )

    @classmethod
    def from_rgb_image(cls, img: Image.Image) -> "ImageFrame":
        rgb_img = img.convert("RGB")
        return cls(
            width=rgb_img.width,
            height=rgb_img.height,
            data=rgb_img.tobytes("raw", "BGR"),
            row_stride=rgb_img.width * 3,
            pixel_stride=3,
        )

    def crop(self, x: int, y: int, width: int, height: int) -> "ImageFrame":
        return ImageFrame(
            width=width,
            height=height,
            data=self.data,
            row_stride=self.row_stride,
            pixel_stride=self.pixel_stride,
            offset=self.offset + y * self.row_stride + x * self.pixel_stride,
        )

    def to_rgb_image(self) -> Image.Image:
        """편집기 미리보기용 RGB 이미지. crop된 프레임의 패딩을 걷어낸다."""
        packed = self.width * self.pixel_stride
        raw_mode = "BGRX" if self.pixel_stride == 4 else "BGR"
        if self.offset == 0 and self.row_stride == packed:
            total = self.height * packed
            raw = (
                self.data[:total]
                if isinstance(self.data, bytes)
                else bytes(self.data[:total])
            )
            return Image.frombytes(
                "RGB", (self.width, self.height), raw, "raw", raw_mode
            )
        rows = bytearray(self.height * packed)
        for y in range(self.height):
            start = self.offset + y * self.row_stride
            rows[y * packed : (y + 1) * packed] = self.data[start : start + packed]
        return Image.frombytes(
            "RGB", (self.width, self.height), bytes(rows), "raw", raw_mode
        )

    def pixel_bgr(self, x: int, y: int) -> Pixel:
        idx = self.offset + y * self.row_stride + x * self.pixel_stride
        return (
            int(self.data[idx]),
            int(self.data[idx + 1]),
            int(self.data[idx + 2]),
        )


def pixel_from_object(value: object) -> Pixel | None:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        return None
    sequence = cast(Sequence[object], value)
    if len(sequence) < 3:
        return None

    channels: list[int] = []
    for channel in sequence[:3]:
        if not isinstance(channel, (int, float, str)):
            return None
        try:
            channels.append(int(channel))
        except (TypeError, ValueError, OverflowError):
            return None
    return (channels[0], channels[1], channels[2])
