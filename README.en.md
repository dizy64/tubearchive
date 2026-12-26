<p align="center">
  <img src="assets/readme/tubearchive-logo.svg" width="480" alt="TubeArchive">
</p>

<p align="center">
  <a href="README.md">한국어</a> · <strong>English</strong>
</p>

# TubeArchive

**Turn footage from different cameras into one 4K MP4 on your Mac.** TubeArchive places portrait clips over a blurred background and joins split GoPro and DJI recordings into continuous shots. The default encoding profile is 10-bit HEVC at 29.97 fps.

Choose files and options in the terminal dashboard, or repeat the same workflow with a single command. The walkthrough below merges three clips from a trip. English translations appear in parentheses next to the Korean controls.

[Install](#install) · [First merge](#first-merge) · [Command line](#command-line) · [RecorderSync](#using-recordersync) · [Dashboard guide](docs/tui.en.md) · [CI](https://github.com/dizy64/tubearchive/actions/workflows/ci.yml)

![Pipeline tab with three clips in Trip, the output directory set to ~/Movies, and Dry Run enabled.](assets/readme/tui-pipeline.png)

## Install

### Requirements

You need macOS 12 or later, Python 3.14+, uv, FFmpeg 6+ with VideoToolbox support, and ffprobe. ExifTool is used to identify camera models. The commands below assume Homebrew and Git are already installed.

```bash
brew install uv ffmpeg exiftool
uv python install 3.14
git clone https://github.com/dizy64/tubearchive.git
cd tubearchive
uv tool install . --python 3.14
uv tool update-shell
```

Open a new terminal and run `tubearchive --version` to verify the installation. If you prefer not to install it globally, run `uv run tubearchive` from the repository directory.

## First merge

Replace `~/Videos/Trip/` with the folder containing your clips. Opening the folder in the dashboard leaves your clips untouched.

```bash
tubearchive tui ~/Videos/Trip/
```

1. **Check your selection.** The `Trip` folder is already listed under **선택된 파일/폴더** (selected files and folders), and **준비됨 (1개)** at the bottom confirms that one folder is ready. To merge only some clips, click **전체 삭제** (Clear all) to clear the selection. Then select each file in the tree and click **추가** (Add).
2. **Choose an output folder.** Under **General → 출력 디렉토리** (output directory), enter `~/Movies`. This example writes `~/Movies/Trip.mp4`, so pick another folder if a file with that name already exists.
3. **Preview the order.** Turn on **Dry Run** and click **실행** (Run). Review the three clips and the `Output` path in the [execution plan](assets/readme/tui-plan.png). No MP4 file is written during a dry run.
4. **Run the merge.** Click **다시 실행** (Run again) to return to the options panel, turn off **Dry Run**, and click **실행**. Once the [transcoding bar](assets/readme/tui-progress.png) reaches 100%, wait for **병합 완료** (merge complete) and the final output path.

![Completed merge with the Trip.mp4 path at the top and the three chapter timestamps in the log.](assets/readme/tui-complete.png)

Each clip in this example is six seconds long, so `0:00`, `0:06`, and `0:12` in the log show where each clip begins in the merged video. By default, TubeArchive leaves your original files untouched, and YouTube upload is optional.

## Command line

By default, TubeArchive sorts clips by **file creation time** on macOS. Copying files across drives can alter those timestamps, so if your clips are numbered like `01_ferry.mp4`, pass `--sort name` to follow the filenames instead.

Preview the clip order and output path first.

```bash
tubearchive --dry-run --sort name -o ~/Movies/Trip-by-name.mp4 ~/Videos/Trip/
```

Once everything looks right, run the merge with the same sort order. Adding `--progress rich` displays per-file encoding speed and estimated time remaining.

```bash
tubearchive --progress rich --sort name -o ~/Movies/Trip-by-name.mp4 ~/Videos/Trip/
```

## Using RecorderSync

If you left a recorder running between takes, [RecorderSync](https://github.com/dizy64/recordersync) uses the camera audio to find the matching section of the recording for each clip. TubeArchive then joins the clips with their new soundtracks.

**1. Find the matching audio.** With both tools installed, put the original clips in `videos/` and the recordings in `recordings/`. Run this command from their parent directory.

```bash
recordersync analyze ./videos --audio-dir ./recordings --report analysis.json
```

**2. Replace the camera audio and preview the order.** If RecorderSync found a match for every clip you need and recommends `replace`, run the commands below. RecorderSync reads `analysis.json` and writes one MP4 per matched clip to a new `synced/` folder.

```bash
recordersync process ./videos --analysis-report analysis.json \
  --mode replace --output-dir ./synced
tubearchive --dry-run --sort name -o Trip.mp4 ./synced
```

**3. Merge the clips.** Check that the plan includes every clip and that sorting by filename puts them in the right order. Use only `synced/` as input to create `Trip.mp4`.

```bash
tubearchive --sort name -o Trip.mp4 ./synced
```

For partial matches or a blend of camera and recorder audio, see [RecorderSync modes](docs/cli.md#recordersync-처리-방식-선택) (Korean). If you already have `master.wav` and `master.recordersync.json`, [pair them with the original clips](docs/audio-master.md) (Korean).

## Common tasks

| Goal | How to do it |
| --- | --- |
| Find duplicates | Run `tubearchive --check-duplicates ~/Videos/Trip/` to review duplicate candidates. |
| Sync a separate recording | Pass the audio file with `--external-audio`. Add `--external-audio-scope long` to align one recording across multiple clips by capture time. |
| Resume a job | Run the same command again. TubeArchive reuses eligible completed clips and restarts any interrupted clip from its first frame. |
| Save settings | Run `tubearchive --init-config` to generate `~/.tubearchive/config.toml`, define a preset in that file, then select it with `--preset NAME`. |
| Upload to YouTube | Run `tubearchive --setup-youtube` for setup instructions, then check the visibility setting before uploading your finished file with `--upload-only`. |

## Further reading

- [Terminal dashboard](docs/tui.en.md) walks through the screens, keyboard shortcuts, cancellation, and external audio controls.
- Run `tubearchive --help` for the full option list. The [CLI guide](docs/cli.md) covers codecs, color grading, splitting, uploads, and troubleshooting (Korean).
- [Development and tests](docs/cli.md#개발) · [Architecture](docs/architecture.md) · [Sample configuration](tubearchive/default_config.toml)

## License

MIT
