from __future__ import annotations

from tubearchive.app.cli.context import (
    FileStartEvent,
    PipelineContext,
    ProgressEvent,
)


def test_pipeline_context_accepts_callback() -> None:
    events: list[ProgressEvent] = []
    ctx = PipelineContext(on_progress=events.append)
    e = FileStartEvent(filename="a.mov", file_index=0, total_files=1)
    assert ctx.on_progress is not None
    ctx.on_progress(e)
    assert events == [e]
