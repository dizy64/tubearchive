<p align="center">
  <img src="assets/readme/tubearchive-logo.svg" width="480" alt="TubeArchive">
</p>

<p align="center">
  <a href="README.md">한국어</a> · <strong>English</strong>
</p>

# TubeArchive

**Turn footage from different cameras into one 4K MP4 on your Mac.** TubeArchive places portrait clips over a blurred background and joins split GoPro and DJI recordings into continuous shots. The default encoding profile is 10-bit HEVC at 29.97 fps.

Pick files and settings in the terminal dashboard or repeat a job with one command. This example joins three clips from a trip. The dashboard uses Korean labels, shown alongside their English meanings below.

[Install](#install) · [First merge](#first-merge) · [Command line](#command-line) · [Dashboard guide](docs/tui.en.md) · [CI](https://github.com/dizy64/tubearchive/actions/workflows/ci.yml)

![Pipeline with three clips in Trip, the output directory set to ~/Movies and Dry Run enabled.](assets/readme/tui-pipeline.png)

## Install

### Requirements

You need macOS 12 or later, Python 3.14+, uv, FFmpeg 6+ with VideoToolbox support, and ffprobe. These commands assume Homebrew and Git are installed. ExifTool helps identify camera models.

```bash
brew install uv ffmpeg exiftool
uv python install 3.14
git clone https://github.com/dizy64/tubearchive.git
cd tubearchive
uv tool install . --python 3.14
uv tool update-shell
```

Open a new terminal and run `tubearchive --version` to verify the installation. To skip the global install, use `uv run tubearchive` from the repository.

## First merge

Replace `~/Videos/Trip/` with the folder containing your clips. Opening the dashboard leaves the files untouched until you start a job.

```bash
tubearchive tui ~/Videos/Trip/
```

1. **Check the selection.** The folder is already listed under **선택된 파일/폴더** (selected files and folders). **준비됨 (1개)** means one folder is selected. To pick individual files, select each in the tree and click **추가** (Add).
2. **Choose a destination.** Under **General → 출력 디렉토리** (output directory), enter `~/Movies`. The example produces `~/Movies/Trip.mp4`. Choose a different folder if the file already exists.
3. **Preview the order.** Enable **Dry Run** and click **실행** (Run). Check the three clips and the `Output` path in the [execution plan](assets/readme/tui-plan.png). This step creates no MP4.
4. **Start the merge.** Click **다시 실행** (Run again) to return to settings, turn off **Dry Run**, then click **실행**. Once the [transcoding bar](assets/readme/tui-progress.png) reaches 100%, wait for **병합 완료** (merge complete) and the output path.

![Completed merge with the Trip.mp4 path at the top and the three chapter timestamps in the log.](assets/readme/tui-complete.png)

Each clip is six seconds long. The timestamps `0:00`, `0:06` and `0:12` in the log mark where each clip starts in the finished video. By default, TubeArchive keeps the originals. YouTube upload is optional.

## Command line

TubeArchive sorts by **file creation time** on macOS. Copying files between drives can change that order. If you number your clips like `01_ferry.mp4`, use `--sort name` to follow the filenames.

Preview the order and output path first.

```bash
tubearchive --dry-run --sort name -o ~/Movies/Trip-by-name.mp4 ~/Videos/Trip/
```

Then merge with the same sort order. The `--progress rich` display shows encoding speed and estimated time remaining for each file.

```bash
tubearchive --progress rich --sort name -o ~/Movies/Trip-by-name.mp4 ~/Videos/Trip/
```

## Common tasks

| Goal | How to do it |
| --- | --- |
| Find duplicates | Run `tubearchive --check-duplicates ~/Videos/Trip/` to review candidates. |
| Sync a separate recording | Supply the recording with `--external-audio`. Add `--external-audio-scope long` for one recording spanning several clips. |
| Resume a job | Run the same command again. TubeArchive reuses eligible completed clips and restarts an interrupted clip from its first frame. |
| Save settings | Run `tubearchive --init-config` to create `~/.tubearchive/config.toml`. Select a named preset with `--preset NAME`. |
| Upload to YouTube | Run `tubearchive --setup-youtube` for setup instructions. Check visibility before using `--upload-only` with your finished file. |

## Further reading

- [Terminal dashboard](docs/tui.en.md) covers the screens, shortcuts, cancellation and external audio controls.
- Run `tubearchive --help` for the full option list. The [CLI guide](docs/cli.md) covers codecs, color grading, splitting, uploads and troubleshooting in Korean.
- [RecorderSync PCM master](docs/audio-master.md) explains how to attach a finished soundtrack without re-encoding video (Korean).
- [Development and tests](docs/cli.md#개발) · [Architecture](docs/architecture.md) · [Sample configuration](tubearchive/default_config.toml)

## License

MIT
