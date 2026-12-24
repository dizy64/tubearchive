"""Summary generator 테스트."""

from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from tubearchive.app.cli.main import ClipInfo
from tubearchive.domain.media.grouper import FileSequenceGroup
from tubearchive.domain.models.video import VideoFile
from tubearchive.shared.summary_generator import (
    OutputInfo,
    extract_topic_from_path,
    format_timestamp,
    generate_chapters,
    generate_clip_summary,
    generate_single_file_description,
    generate_split_youtube_description,
    generate_summary_markdown,
    generate_youtube_description,
    remap_chapters_for_splits,
)


class TestFormatTimestamp:
    """format_timestamp 테스트."""

    def test_formats_seconds_only(self) -> None:
        """초만 있는 경우."""
        assert format_timestamp(45.0) == "0:45"

    def test_formats_minutes_and_seconds(self) -> None:
        """분:초 형식."""
        assert format_timestamp(125.0) == "2:05"

    def test_formats_hours(self) -> None:
        """시:분:초 형식."""
        assert format_timestamp(3665.0) == "1:01:05"

    def test_handles_zero(self) -> None:
        """0초 처리."""
        assert format_timestamp(0.0) == "0:00"

    def test_rounds_decimal_seconds(self) -> None:
        """소수점 초 반올림."""
        assert format_timestamp(65.7) == "1:06"


class TestExtractTopicFromPath:
    """extract_topic_from_path 테스트."""

    def test_extracts_date_and_topic(self) -> None:
        """YYYY-MM-DD 주제 형식 추출."""
        path = Path("/Users/Videos/2024-01-15 도쿄 여행/clip1.mp4")
        date, topic = extract_topic_from_path(path)
        assert date == "2024-01-15"
        assert topic == "도쿄 여행"

    def test_handles_underscore_format(self) -> None:
        """YYYY_MM_DD 형식 처리."""
        path = Path("/Users/Videos/2024_01_15 서울 나들이/clip.mp4")
        date, topic = extract_topic_from_path(path)
        assert date == "2024-01-15"
        assert topic == "서울 나들이"

    def test_handles_no_date(self) -> None:
        """날짜 없는 경우."""
        path = Path("/Users/Videos/일상 브이로그/clip.mp4")
        date, topic = extract_topic_from_path(path)
        assert date is None
        assert topic == "일상 브이로그"

    def test_handles_plain_directory(self) -> None:
        """단순 디렉토리명."""
        path = Path("/Users/Videos/clips/video.mp4")
        date, topic = extract_topic_from_path(path)
        assert date is None
        assert topic == "clips"

    def test_bare_filename_uses_current_directory_name(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """경로에 디렉토리가 없으면 현재 디렉토리명에서 날짜와 주제를 읽는다."""
        current = tmp_path / "2024-01-15 도쿄 여행"
        current.mkdir()
        monkeypatch.chdir(current)
        assert extract_topic_from_path(Path("video.mp4")) == ("2024-01-15", "도쿄 여행")


class TestGenerateChapters:
    """generate_chapters 테스트."""

    def test_generates_chapter_list(self) -> None:
        """챕터 목록 생성."""
        clips = [
            ("오프닝.mp4", 30.0),
            ("메인_컨텐츠.mp4", 120.0),
            ("엔딩.mp4", 45.0),
        ]
        chapters = generate_chapters(clips)

        assert len(chapters) == 3
        assert chapters[0] == ("0:00", "오프닝")
        assert chapters[1] == ("0:30", "메인_컨텐츠")
        assert chapters[2] == ("2:30", "엔딩")

    def test_handles_single_clip(self) -> None:
        """단일 클립."""
        clips = [("영상.mp4", 60.0)]
        chapters = generate_chapters(clips)

        assert len(chapters) == 1
        assert chapters[0] == ("0:00", "영상")

    def test_removes_file_extension(self) -> None:
        """파일 확장자 제거."""
        clips = [("test.MOV", 30.0), ("clip.mp4", 30.0)]
        chapters = generate_chapters(clips)

        assert chapters[0][1] == "test"
        assert chapters[1][1] == "clip"

    def test_merges_grouped_clips(self, tmp_path: Path) -> None:
        """그룹된 파일은 하나의 챕터로 병합."""
        base = datetime(2025, 1, 1, 10, 0, 0)
        p1 = tmp_path / "GH010128.MP4"
        p2 = tmp_path / "GH020128.MP4"
        p1.write_bytes(b"0")
        p2.write_bytes(b"0")
        vf1 = VideoFile(path=p1, creation_time=base, size_bytes=1)
        vf2 = VideoFile(path=p2, creation_time=base, size_bytes=1)
        groups = [FileSequenceGroup(files=(vf1, vf2), group_id="gopro_0128")]

        clips = [("GH010128.MP4", 60.0), ("GH020128.MP4", 60.0)]
        chapters = generate_chapters(clips, groups=groups)

        assert chapters == [("0:00", "GH010128")]


class TestOutputInfo:
    """OutputInfo 모델 테스트."""

    def test_creates_output_info(self) -> None:
        """OutputInfo 생성."""
        info = OutputInfo(
            output_path=Path("/output/merged.mp4"),
            title="도쿄 여행",
            date="2024-01-15",
            total_duration=195.5,
            total_size=1024 * 1024 * 100,
            clips=[
                ("clip1.mp4", 60.0),
                ("clip2.mp4", 135.5),
            ],
        )

        assert info.title == "도쿄 여행"
        assert info.total_duration == 195.5
        assert len(info.clips) == 2

    def test_formatted_duration(self) -> None:
        """포맷된 총 시간."""
        info = OutputInfo(
            output_path=Path("/output/merged.mp4"),
            title="테스트",
            date=None,
            total_duration=3665.0,
            total_size=0,
            clips=[],
        )
        assert info.formatted_duration == "1:01:05"

    def test_formatted_size(self) -> None:
        """포맷된 파일 크기."""
        info = OutputInfo(
            output_path=Path("/output/merged.mp4"),
            title="테스트",
            date=None,
            total_duration=0,
            total_size=1536 * 1024 * 1024,  # 1.5GB
            clips=[],
        )
        assert "1.5" in info.formatted_size
        assert "GB" in info.formatted_size


class TestGenerateSummaryMarkdown:
    """generate_summary_markdown 테스트."""

    def test_generates_markdown(self) -> None:
        """마크다운 생성."""
        info = OutputInfo(
            output_path=Path("/output/도쿄_여행.mp4"),
            title="도쿄 여행",
            date="2024-01-15",
            total_duration=195.0,
            total_size=500 * 1024 * 1024,
            clips=[
                ("오프닝.mp4", 30.0),
                ("시부야.mp4", 90.0),
                ("엔딩.mp4", 75.0),
            ],
        )

        markdown = generate_summary_markdown(info)

        # 제목 확인
        assert "# 도쿄 여행" in markdown
        # 날짜 확인
        assert "2024-01-15" in markdown
        # 챕터 타임스탬프 확인
        assert "0:00" in markdown
        assert "0:30" in markdown
        assert "2:00" in markdown
        # 클립명 확인
        assert "오프닝" in markdown
        assert "시부야" in markdown
        # 총 시간 확인
        assert "3:15" in markdown or "3분" in markdown

    def test_generates_youtube_chapters(self) -> None:
        """YouTube 챕터 형식 생성."""
        info = OutputInfo(
            output_path=Path("/output/test.mp4"),
            title="테스트",
            date=None,
            total_duration=120.0,
            total_size=100 * 1024 * 1024,
            clips=[
                ("part1.mp4", 60.0),
                ("part2.mp4", 60.0),
            ],
        )

        markdown = generate_summary_markdown(info)

        # YouTube 챕터 섹션 확인
        assert "## YouTube 챕터" in markdown or "## 챕터" in markdown
        assert "0:00 part1" in markdown
        assert "1:00 part2" in markdown

    def test_includes_clip_list(self) -> None:
        """클립 목록 포함."""
        info = OutputInfo(
            output_path=Path("/output/test.mp4"),
            title="테스트",
            date=None,
            total_duration=90.0,
            total_size=50 * 1024 * 1024,
            clips=[
                ("클립1.mp4", 30.0),
                ("클립2.mp4", 60.0),
            ],
        )

        markdown = generate_summary_markdown(info)

        assert "클립1" in markdown
        assert "클립2" in markdown
        assert "0:30" in markdown  # clip1 duration
        assert "1:00" in markdown  # clip2 duration


class TestGenerateSingleFileDescription:
    """generate_single_file_description 테스트."""

    def test_generates_description_with_device_and_time(self) -> None:
        """기기 정보와 촬영 시간이 있는 경우."""
        result = generate_single_file_description(device="iPhone 17 Pro Max", shot_time="14:30:00")

        assert "iPhone 17 Pro Max" in result
        assert "14:30:00" in result

    def test_generates_description_with_device_only(self) -> None:
        """기기 정보만 있는 경우."""
        result = generate_single_file_description(device="Nikon Z8", shot_time=None)

        assert "Nikon Z8" in result
        assert "Shot at" not in result

    def test_generates_description_with_time_only(self) -> None:
        """촬영 시간만 있는 경우."""
        result = generate_single_file_description(device=None, shot_time="09:15:30")

        assert "09:15:30" in result
        assert "Filmed with" not in result

    def test_returns_empty_for_no_metadata(self) -> None:
        """메타데이터가 없는 경우 빈 문자열 반환."""
        result = generate_single_file_description(device=None, shot_time=None)

        assert result == ""

    def test_skips_unknown_device(self) -> None:
        """Unknown 기기는 표시하지 않음."""
        result = generate_single_file_description(device="Unknown", shot_time="10:00:00")

        assert "Unknown" not in result
        assert "Filmed with" not in result
        assert "10:00:00" in result

    def test_skips_empty_shot_time(self) -> None:
        """빈 문자열 촬영 시간은 표시하지 않음."""
        result = generate_single_file_description(device="GoPro Hero 13", shot_time="")

        assert "GoPro Hero 13" in result
        assert "Shot at" not in result


class TestRemapChaptersForSplits:
    """remap_chapters_for_splits 단위 테스트."""

    def test_two_parts_no_spanning(self) -> None:
        """클립이 분할 경계를 걸치지 않는 경우."""
        # A(120s) + B(180s) = 300s, split at 120s
        clips = [("A.mp4", 120.0), ("B.mp4", 180.0)]
        split_durations = [120.0, 180.0]

        result = remap_chapters_for_splits(clips, split_durations)

        assert len(result) == 2
        # Part 1: only A at 0:00
        assert result[0] == [("0:00", "A")]
        # Part 2: only B at 0:00
        assert result[1] == [("0:00", "B")]

    def test_clip_spanning_boundary(self) -> None:
        """클립이 분할 경계를 걸치는 경우 양쪽 파트에 포함."""
        # A(120s) + B(180s) + C(200s) = 500s
        # Split at 200s and 300s → Part1(0-200), Part2(200-500)
        clips = [("A.mp4", 120.0), ("B.mp4", 180.0), ("C.mp4", 200.0)]
        split_durations = [200.0, 300.0]

        result = remap_chapters_for_splits(clips, split_durations)

        assert len(result) == 2
        # Part 1: A at 0:00, B at 2:00
        assert result[0] == [("0:00", "A"), ("2:00", "B")]
        # Part 2: B continues at 0:00, C at 1:40
        assert result[1] == [("0:00", "B"), ("1:40", "C")]

    def test_clip_exactly_at_boundary(self) -> None:
        """클립 끝이 정확히 분할 지점과 일치."""
        clips = [("A.mp4", 200.0), ("B.mp4", 200.0)]
        split_durations = [200.0, 200.0]

        result = remap_chapters_for_splits(clips, split_durations)

        assert len(result) == 2
        assert result[0] == [("0:00", "A")]
        assert result[1] == [("0:00", "B")]

    def test_single_split(self) -> None:
        """분할 없는 경우 (1파트)."""
        clips = [("A.mp4", 60.0), ("B.mp4", 30.0)]
        split_durations = [90.0]

        result = remap_chapters_for_splits(clips, split_durations)

        assert len(result) == 1
        assert result[0] == [("0:00", "A"), ("1:00", "B")]

    def test_three_parts(self) -> None:
        """3개로 분할되는 경우."""
        # 60 + 60 + 60 = 180, split into 3x60
        clips = [("A.mp4", 60.0), ("B.mp4", 60.0), ("C.mp4", 60.0)]
        split_durations = [60.0, 60.0, 60.0]

        result = remap_chapters_for_splits(clips, split_durations)

        assert len(result) == 3
        assert result[0] == [("0:00", "A")]
        assert result[1] == [("0:00", "B")]
        assert result[2] == [("0:00", "C")]

    def test_empty_clips(self) -> None:
        """빈 클립 리스트."""
        result = remap_chapters_for_splits([], [60.0])
        assert result == [[]]

    def test_many_clips_in_one_part(self) -> None:
        """여러 클립이 하나의 파트에 포함."""
        clips = [("A.mp4", 10.0), ("B.mp4", 20.0), ("C.mp4", 30.0)]
        split_durations = [60.0]

        result = remap_chapters_for_splits(clips, split_durations)

        assert len(result) == 1
        assert result[0] == [("0:00", "A"), ("0:10", "B"), ("0:30", "C")]

    def test_keyframe_drift(self) -> None:
        """분할 파일 길이 합계가 원본과 미세하게 다른 경우."""
        # 원본: A(120) + B(120) = 240, 실제 분할: 121 + 119 (키프레임 오차)
        clips = [("A.mp4", 120.0), ("B.mp4", 120.0)]
        split_durations = [121.0, 119.0]

        result = remap_chapters_for_splits(clips, split_durations)

        assert len(result) == 2
        # Part 1: A starts at 0, B starts at 120 < 121 (within part)
        assert result[0] == [("0:00", "A"), ("2:00", "B")]
        # Part 2: B continues at 0:00
        assert result[1] == [("0:00", "B")]

    def test_clip_spanning_all_parts(self) -> None:
        """하나의 클립이 모든 파트에 걸치는 경우."""
        clips = [("A.mp4", 300.0)]
        split_durations = [100.0, 100.0, 100.0]

        result = remap_chapters_for_splits(clips, split_durations)

        assert len(result) == 3
        # A가 모든 파트에서 0:00에 시작
        assert result[0] == [("0:00", "A")]
        assert result[1] == [("0:00", "A")]
        assert result[2] == [("0:00", "A")]

    def test_zero_duration_clip(self) -> None:
        """0초 클립은 어떤 파트에도 포함되지 않는다."""
        clips = [("A.mp4", 0.0), ("B.mp4", 60.0)]
        split_durations = [60.0]

        result = remap_chapters_for_splits(clips, split_durations)

        assert len(result) == 1
        # A(0초)는 end==start이므로 overlap 조건 불충족
        assert result[0] == [("0:00", "B")]


class TestGenerateSplitYoutubeDescription:
    """generate_split_youtube_description 단위 테스트."""

    def test_normal_part(self) -> None:
        """일반 파트의 설명 생성."""
        clips = [
            ClipInfo(name="A.mp4", duration=120.0, device="Nikon", shot_time="10:00"),
            ClipInfo(name="B.mp4", duration=180.0, device="GoPro", shot_time="10:02"),
        ]
        split_durations = [120.0, 180.0]

        result = generate_split_youtube_description(clips, split_durations, part_index=0)

        assert "0:00 A" in result

    def test_includes_device_info(self) -> None:
        """촬영 기기 정보가 포함된다."""
        clips = [
            ClipInfo(name="A.mp4", duration=60.0, device="Nikon Z6III", shot_time=None),
            ClipInfo(name="B.mp4", duration=60.0, device="GoPro", shot_time=None),
        ]
        split_durations = [120.0]

        result = generate_split_youtube_description(clips, split_durations, part_index=0)

        assert "Nikon Z6III" in result
        assert "GoPro" in result

    def test_second_part(self) -> None:
        """두 번째 파트의 설명."""
        clips = [
            ClipInfo(name="A.mp4", duration=120.0, device=None, shot_time=None),
            ClipInfo(name="B.mp4", duration=180.0, device=None, shot_time=None),
        ]
        split_durations = [120.0, 180.0]

        result = generate_split_youtube_description(clips, split_durations, part_index=1)

        assert "0:00 B" in result

    def test_empty_part(self) -> None:
        """해당 파트에 클립이 없는 경우 빈 문자열."""
        clips = [
            ClipInfo(name="A.mp4", duration=60.0, device=None, shot_time=None),
        ]
        split_durations = [60.0, 60.0]

        result = generate_split_youtube_description(clips, split_durations, part_index=1)

        assert result == ""

    def test_negative_part_index(self) -> None:
        """음수 part_index는 빈 문자열을 반환한다."""
        clips = [
            ClipInfo(name="A.mp4", duration=60.0, device=None, shot_time=None),
        ]
        split_durations = [60.0]

        result = generate_split_youtube_description(clips, split_durations, part_index=-1)

        assert result == ""

    def test_out_of_range_part_index(self) -> None:
        """범위 초과 part_index는 빈 문자열을 반환한다."""
        clips = [
            ClipInfo(name="A.mp4", duration=60.0, device=None, shot_time=None),
        ]
        split_durations = [60.0]

        result = generate_split_youtube_description(clips, split_durations, part_index=5)

        assert result == ""


class TestGenerateClipSummary:
    """generate_clip_summary 테스트."""

    def test_basic_clip_table(self) -> None:
        """기본 클립 정보 테이블 생성."""
        clips = [
            ClipInfo(name="clip1.mp4", duration=60.0, device="Nikon Z6III", shot_time="10:30:00"),
            ClipInfo(name="clip2.mp4", duration=120.0, device="GoPro HERO12", shot_time="10:31:00"),
        ]
        result = generate_clip_summary(clips)

        assert "## 클립 정보" in result
        assert "파일명" in result
        assert "기종" in result
        assert "clip1.mp4" in result
        assert "Nikon Z6III" in result
        assert "## YouTube 챕터" in result

    def test_none_device_and_shot_time(self) -> None:
        """기종/촬영시간이 None이면 '-' 표시."""
        clips = [
            ClipInfo(name="clip1.mp4", duration=60.0, device=None, shot_time=None),
        ]
        result = generate_clip_summary(clips)

        # 테이블 행에서 '-'가 device와 shot_time 자리에 나와야 함
        lines = result.split("\n")
        data_lines = [line for line in lines if "clip1.mp4" in line]
        assert len(data_lines) == 1
        assert "| - |" in data_lines[0]

    def test_with_chapters(self) -> None:
        """YouTube 챕터 섹션 포함."""
        clips = [
            ClipInfo(name="A.mp4", duration=60.0, device=None, shot_time=None),
            ClipInfo(name="B.mp4", duration=90.0, device=None, shot_time=None),
        ]
        result = generate_clip_summary(clips)

        assert "## YouTube 챕터" in result
        assert "0:00" in result
        assert "1:00" in result

    def test_with_groups(self) -> None:
        """그룹 정보로 챕터 집계."""
        # 그룹: clip1 + clip2가 하나의 시퀀스
        clips = [
            ClipInfo(name="GH010001.mp4", duration=30.0, device=None, shot_time=None),
            ClipInfo(name="GH020001.mp4", duration=30.0, device=None, shot_time=None),
            ClipInfo(name="solo.mp4", duration=60.0, device=None, shot_time=None),
        ]

        vf1 = MagicMock()
        vf1.path.name = "GH010001.mp4"
        vf2 = MagicMock()
        vf2.path.name = "GH020001.mp4"

        group = FileSequenceGroup(
            group_id="gopro_0001",
            files=[vf1, vf2],
        )

        result = generate_clip_summary(clips, groups=[group])

        # 챕터 섹션에서 GH010001과 solo만 나와야 함 (GH020001은 그룹에 합침)
        chapter_section = result.split("## YouTube 챕터")[1]
        assert "GH010001" in chapter_section
        assert "solo" in chapter_section

    def test_empty_clips(self) -> None:
        """빈 클립 리스트."""
        result = generate_clip_summary([])

        assert "## 클립 정보" in result
        assert "## YouTube 챕터" in result


class TestGenerateYoutubeDescription:
    """generate_youtube_description 테스트."""

    def test_basic_timestamps(self) -> None:
        """기본 타임스탬프 형식."""
        clips = [
            ClipInfo(name="A.mp4", duration=60.0, device=None, shot_time=None),
            ClipInfo(name="B.mp4", duration=90.0, device=None, shot_time=None),
        ]
        result = generate_youtube_description(clips)

        assert "0:00 A" in result
        assert "1:00 B" in result

    def test_includes_device_info(self) -> None:
        """촬영 기기 정보 포함."""
        clips = [
            ClipInfo(name="A.mp4", duration=60.0, device="Nikon Z6III", shot_time=None),
        ]
        result = generate_youtube_description(clips)

        assert "촬영" in result
        assert "Nikon Z6III" in result

    def test_deduplicates_devices(self) -> None:
        """동일 기기 중복 제거."""
        clips = [
            ClipInfo(name="A.mp4", duration=60.0, device="Nikon Z6III", shot_time=None),
            ClipInfo(name="B.mp4", duration=60.0, device="Nikon Z6III", shot_time=None),
            ClipInfo(name="C.mp4", duration=60.0, device="GoPro HERO12", shot_time=None),
        ]
        result = generate_youtube_description(clips)

        # Nikon Z6III는 1번만 나와야 함
        assert result.count("Nikon Z6III") == 1
        assert "GoPro HERO12" in result

    def test_no_devices(self) -> None:
        """기기 정보 없으면 해당 줄 생략."""
        clips = [
            ClipInfo(name="A.mp4", duration=60.0, device=None, shot_time=None),
        ]
        result = generate_youtube_description(clips)

        assert "촬영" not in result

    def test_with_groups(self) -> None:
        """그룹 기반 챕터 집계."""
        clips = [
            ClipInfo(name="GH010001.mp4", duration=30.0, device=None, shot_time=None),
            ClipInfo(name="GH020001.mp4", duration=30.0, device=None, shot_time=None),
            ClipInfo(name="solo.mp4", duration=60.0, device=None, shot_time=None),
        ]

        vf1 = MagicMock()
        vf1.path.name = "GH010001.mp4"
        vf2 = MagicMock()
        vf2.path.name = "GH020001.mp4"

        group = FileSequenceGroup(
            group_id="gopro_0001",
            files=[vf1, vf2],
        )

        result = generate_youtube_description(clips, groups=[group])

        # 그룹 클립은 하나의 챕터로 합쳐져야 함
        assert "0:00 GH010001" in result
        assert "1:00 solo" in result
