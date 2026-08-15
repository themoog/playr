# playr

A Docker container that loops every video in an external folder and publishes
them as a single continuous **SRT listener** stream, re-encoded to settings you
define in a YAML config file that also lives in the external folder.

```
[ media folder ]                 [ container ]
  config.yaml      --mount-->      /media
  video1.mp4                        |
  video2.mkv                        v
  ...                             playr.py
                                    |  (engine: tsduck, default)
                                    v
                          ffmpeg --mpegts--> tsp --SRT-->  SRT listener :8888
                          (re-encodes per config)        (TSDuck relay)
                                                                ^
                                                                |  public internet
                                                                v
                                                          ffplay / vlc / OBS / ...
```

## How it works

1. You point the container at a folder (mounted as a volume).
2. That folder contains a `config.yaml` (encoding + SRT settings) and your
   video files.
3. `playr.py` scans the folder for videos, builds an ffmpeg concat playlist,
   and runs **one long-lived ffmpeg** that:
   - loops the playlist forever (`-stream_loop -1`),
   - re-encodes video/audio according to `config.yaml`,
   - publishes an **SRT listener** on the configured port.
4. SRT clients connect to that port and receive the continuous stream.

Because a single ffmpeg process runs continuously, clients stay connected
across video boundaries — there are no gaps between clips.

### Output engines

The "connection part" is handled by **TSDuck** by default (`output.engine: tsduck`):
ffmpeg re-encodes to MPEG-TS and pushes (as an SRT caller) into `tsp`'s internal
SRT listener on localhost; `tsp` then re-publishes the public SRT listener.
Routing through SRT (rather than a UDP `ip` input) preserves the MPEG-TS / ADTS
audio intact. Set `output.engine: ffmpeg` to use ffmpeg's built-in SRT output
directly instead.

With the tsduck engine, when a client disconnects, `tsp` exits and the
container restarts the pipeline so the next client gets a fresh,
keyframe-aligned stream (SRT clients retry automatically during the brief
~2–3s restart window).

### Mixed input formats

The ffmpeg concat demuxer needs all inputs to share the same codec/params.
If your folder mixes formats (mp4 + mkv + avi…), set `normalize: true` in the
config. playr will transcode each clip once into a cache (`.playr-cache/`)
using a common intermediate format, then loop those. Cached files are reused
and stale ones are pruned automatically.

## Quick start

1. Create a media folder:

   ```bash
   mkdir -p ~/playr-media
   cp config.example.yaml ~/playr-media/config.yaml
   # drop some videos into ~/playr-media
   ```

2. Edit `docker-compose.yml` and set the volume path, e.g.
   `- /home/you/playr-media:/media`.

3. Build and run:

   ```bash
   docker compose up -d --build
   docker compose logs -f
   ```

4. Watch the stream:

   ```bash
   ffplay "srt://127.0.0.1:8888"
   # or with a passphrase (if you set one in config.yaml):
   ffplay "srt://127.0.0.1:8888?passphrase=YOURPASS"
   ```

## Making it public on the internet

SRT runs over **UDP**. To make the listener reachable from the internet:

- The container publishes the port: `ports: ["8888:8888/udp"]` (already set).
- Open UDP port `8888` on your host firewall.
- If you're behind NAT, port-forward UDP `8888` to your host.
- Clients then connect to `srt://YOUR.PUBLIC.IP:8888`.

> The tsduck engine serves one client at a time; when that client disconnects the
> pipeline restarts for the next one. The ffmpeg engine accepts multiple
> concurrent readers on the same listener.

## Configuration (`config.yaml`)

See `config.example.yaml` for the full schema with comments. Key fields:

| Field | Description |
|-------|-------------|
| `scan_path` | Subfolder of the media dir to scan (default `.` = everything) |
| `extensions` | Which file extensions count as videos |
| `normalize` | Pre-transcode mixed formats into a cache (default `true`) |
| `encoding_preset` | Named encode profile: `360p` / `480p` / `720p` / `1080p` (optional) |
| `encoding_presets` | Optional custom named profiles (override/extend built-ins) |
| `video.*` | Encode overrides; `video.preset` is x264 speed, not `encoding_preset` |
| `audio.*` | Codec, bitrate, channels, sample_rate |
| `output.engine` | `tsduck` (default) or `ffmpeg` for the SRT connection |
| `output.muxrate` | Constant MPEG-TS muxrate (enables null-packet CBR + tsp regulate) |
| `output.regulate` | tsp packet pacing at muxrate (default on when muxrate set) |
| `listen.port` | UDP port for the SRT listener (default `8888`) |
| `listen.passphrase` | Optional SRT passphrase (empty = none) |
| `listen.latency_ms` | SRT latency in ms (default `120`) |
| `listen.internal_port` | tsduck-only: localhost SRT port ffmpeg pushes into |
| `log_level` | ffmpeg log verbosity |

## Files

| File | Purpose |
|------|---------|
| `playr.py` | Orchestrator: scan → playlist → ffmpeg → tsp → SRT |
| `entrypoint.sh` | Restarts the orchestrator (handles client reconnects) |
| `Dockerfile` | Image with ffmpeg (libsrt) + TSDuck + python + pyyaml |
| `docker-compose.yml` | Volume + port wiring |
| `config.example.yaml` | Copy to your media folder as `config.yaml` |

## Notes

- Adding/removing videos: restart the container to pick up changes
  (`docker compose restart`). With `normalize: true` only new/changed files
  get transcoded; the rest come from cache.
- The `.playr-cache/` folder is created inside the media folder so it
  survives container restarts.
- `-re` is used so ffmpeg paces output in real time (live stream, not burst).
