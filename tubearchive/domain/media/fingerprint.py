"""다섯 시점의 저주파 영상 지문과 자동 제외 조건."""

from dataclasses import dataclass
from math import cos, pi, sumprod
from statistics import median

_SIZE = 32
_BASIS = tuple(
    tuple(cos(pi * (2 * x + 1) * k / (2 * _SIZE)) for x in range(_SIZE)) for k in range(8)
)


def frame_hash(rgb: bytes) -> tuple[int, bytes]:
    """32x32 RGB 영상에서 8x8 DCT의 평균 밝기를 제외한 63비트와 평균 색을 추출한다."""
    if len(rgb) != _SIZE * _SIZE * 3:
        raise ValueError("영상 프레임을 끝까지 읽지 못했습니다.")
    channels = (rgb[::3], rgb[1::3], rgb[2::3])
    colors = bytes(round(sum(channel) / len(channel)) for channel in channels)
    gray = [77 * r + 150 * g + 29 * b for r, g, b in zip(*channels, strict=True)]
    rows = [gray[i : i + _SIZE] for i in range(0, len(gray), _SIZE)]
    coefficients = []
    for horizontal in _BASIS:
        column = [sumprod(row, horizontal) for row in rows]
        for vertical in _BASIS:
            # 단색 프레임에서 부동소수점 오차가 지문 비트로 바뀌지 않게 한다.
            coefficients.append(round(sumprod(column, vertical)))
    ac = coefficients[1:]
    midpoint = median(ac)
    return sum(1 << i for i, value in enumerate(ac) if value > midpoint), colors


@dataclass(frozen=True)
class Fingerprint:
    """streams에는 첫 영상과 모든 오디오 트랙의 압축 데이터 해시를 순서대로 보관한다."""

    duration_ms: int
    hashes: tuple[int, ...]
    colors: bytes
    streams: tuple[str, ...]

    def serialize(self) -> str:
        hashes = "".join(f"{value:016x}" for value in self.hashes)
        return f"v1:{self.duration_ms}:{hashes}:{self.colors.hex()}:{','.join(self.streams)}"

    @classmethod
    def parse(cls, value: str) -> Fingerprint | None:
        """버전이 다르거나 손상된 기록은 자동 제외 근거로 사용하지 않는다."""
        if not isinstance(value, str) or len(value) > 8192:
            return None
        try:
            version, duration, bits, colors, tracks = value.split(":")
            streams = tuple(tracks.split(","))
            if (
                version != "v1"
                or len(bits) != 80
                or len(colors) != 30
                or not 0 < int(duration) < 10**12
                or any(len(track) != 64 or len(bytes.fromhex(track)) != 32 for track in streams)
            ):
                return None
            hashes = tuple(int(bits[i : i + 16], 16) for i in range(0, len(bits), 16))
            fp = cls(int(duration), hashes, bytes.fromhex(colors), streams)
            if any(h < 0 or h.bit_length() > 63 for h in hashes) or fp.serialize() != value:
                return None
            return fp
        except ValueError:
            return None

    def similarity(self, other: Fingerprint) -> float:
        """같은 길이의 입력에서 지문 일치율과 평균 색 일치율 중 낮은 값을 쓴다."""
        if abs(self.duration_ms - other.duration_ms) > min(
            100, min(self.duration_ms, other.duration_ms) * 0.02
        ):
            return 0.0
        distance = sum((a ^ b).bit_count() for a, b in zip(self.hashes, other.hashes, strict=True))
        color_distance = sum(abs(a - b) for a, b in zip(self.colors, other.colors, strict=True))
        return min(
            1 - distance / (63 * len(self.hashes)), 1 - color_distance / (255 * len(self.colors))
        )

    def can_skip(self, other: Fingerprint) -> bool:
        """유사도 통과 후에도 소리가 다르거나 정지 화면이 모호하면 둘 다 보존한다."""
        if self.streams[1:] != other.streams[1:]:
            return False
        if self.streams[0] == other.streams[0]:
            return True
        return self._has_motion() and other._has_motion()

    def _has_motion(self) -> bool:
        return any((self.hashes[0] ^ value).bit_count() >= 6 for value in self.hashes[1:])
