# TubeArchive TUI Guide

[Back to README](../README.en.md) | [한국어](tui.md) | [日本語](tui.ja.md)

The TubeArchive TUI is a terminal dashboard for selecting footage, tuning options, tracking progress, and reviewing projects, stats, history, and YouTube settings.

## Launch

```bash
# Start from the current directory
tubearchive tui

# Open a specific shoot folder
tubearchive tui ~/Videos/Trip/

# Run from the development environment
uv run tubearchive tui ~/Videos/Trip/
```

## Your first merge in pictures

### 1. Choose the source and destination

Run `tubearchive tui ~/Videos/Trip/`. The folder is already selected. To use only some clips, click **전체 삭제** (Clear all) to clear the selection, then choose each file and click **추가** (Add). Clearing the list leaves the originals on disk.

Under **General**, enter `~/Movies` in **출력 디렉토리** (output directory) and enable **Dry Run**. In these screenshots, `/tmp/TubeDemo` is the demo home directory.

![One input folder selected, with a separate output directory and Dry Run enabled](../assets/readme/tui-pipeline.png)

### 2. Check the order and output path

Click **실행** (Run). When **실행 계획 또는 분석** appears, check that the log lists all three clips in the expected order and shows the right `Output` path. Use `--sort name` or `--reorder` in the CLI to change the order. The folder is scanned again on the next run, so preview it again if the files change.

![Dry run listing the three clips in order and the path to Trip.mp4](../assets/readme/tui-plan.png)

### 3. Read the progress display

Click **다시 실행** (Run again) to return to settings. Turn off **Dry Run** and click **실행**. Here, `54%` refers to the second clip. The bar below shows `33%` because only one of the three clips has finished transcoding.

![The first file is complete, the second is encoding and the merge is waiting](../assets/readme/tui-progress.png)

### 4. Locate the finished video

Wait for **병합 완료** (merge complete) and the path to `~/Movies/Trip.mp4`. **업로드 생략** (upload skipped) is expected for a local merge. Click **다시 실행** to return to settings.

![Completed merge with the output path and chapter timestamps](../assets/readme/tui-complete.png)

## Progress and cancellation

- `--progress simple` prints plain text. `--progress rich` shows per-file progress in the terminal. `--tui` opens the dashboard and waits for you to click **실행**.
- **작업 취소** (Cancel) or `q` requests a stop after the current operation. Files already processed and videos already uploaded stay in place.
- If YouTube upload is enabled, check the file and visibility before confirming with `y`. Press Esc at the prompt to cancel.

## Tabs

| Tab | Purpose |
|-----|---------|
| Pipeline | Select files/folders, tune encoding options, and run the pipeline |
| Projects | Review project lists and date-based job status |
| Stats | Inspect processing totals, device distribution, and archive stats |
| History | Filter the video catalog by device and status |
| YouTube | Check authentication, playlists, and upload options |

## Shortcuts

| Key | Action |
|-----|--------|
| `1` | Pipeline tab |
| `2` | Projects tab |
| `3` | Stats tab |
| `4` | History tab |
| `5` | YouTube tab |
| `r` | Refresh Projects, Stats, History or YouTube |
| `t` | Toggle theme |
| `q` | Request cancellation during a job, otherwise quit |

## External Audio Picker

In the Pipeline tab, the external audio panel can apply an audio file or candidate folder directly to the current option state.

| Button | Applied option | Use case |
|--------|----------------|----------|
| 단일 파일 (Single file) | `--external-audio ... --external-audio-scope single` | Apply one external audio file to one video |
| 긴 녹음 (Long recording) | `--external-audio ... --external-audio-scope long` | Match segments from one long recording to multiple clips |
| 후보 폴더 (Candidate folder) | `--external-audio-dir ...` | Auto-select the best candidate by duration and file time |
| 긴 녹음 폴더 (Long recordings) | `--external-audio-dir ... --external-audio-scope long` | Match segments across WAV files and enable **사전 분석** (Pre-analysis) |
