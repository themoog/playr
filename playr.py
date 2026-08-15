#!/usr/bin/env python3
"""playr — loop all videos in a folder and stream them to an SRT listener.

Reads config.yaml from the media folder, scans for video files, builds an
ffmpeg concat playlist, and runs a single long-lived ffmpeg process that
re-encodes according to the config and publishes an SRT listener endpoint.
Optionally normalizes mixed input formats into a cache first.
"""
import hashlib
import logging
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import yaml

MEDIA = Path(os.environ.get("PLAYR_MEDIA", "/media"))
CONFIG_NAME = os.environ.get("PLAYR_CONFIG", "config.yaml")
CACHE_DIR = MEDIA / ".playr-cache"
LOG = logging.getLogger("playr")

# Named encoding presets for the live pipeline. Pick one with
# `encoding_preset:` in config.yaml; any explicit video:/audio: keys
# override the preset. `video.preset` remains the x264/x265 speed preset.
ENCODING_PRESETS: dict[str, dict] = {
    "360p": {
        "video": {
            "codec": "libx264",
            "preset": "veryfast",
            "crf": 23,
            "bitrate": None,
            "maxrate": "1000k",
            "bufsize": "2000k",
            "resolution": "640x360",
            "fps": 30,
            "gop": 60,
            "pix_fmt": "yuv420p",
        },
        "audio": {
            "codec": "aac",
            "bitrate": "96k",
            "channels": 2,
            "sample_rate": 48000,
        },
    },
    "480p": {
        "video": {
            "codec": "libx264",
            "preset": "veryfast",
            "crf": 23,
            "bitrate": None,
            "maxrate": "2000k",
            "bufsize": "4000k",
            "resolution": "854x480",
            "fps": 30,
            "gop": 60,
            "pix_fmt": "yuv420p",
        },
        "audio": {
            "codec": "aac",
            "bitrate": "128k",
            "channels": 2,
            "sample_rate": 48000,
        },
    },
    "720p": {
        "video": {
            "codec": "libx264",
            "preset": "veryfast",
            "crf": 23,
            "bitrate": None,
            "maxrate": "3000k",
            "bufsize": "6000k",
            "resolution": "1280x720",
            "fps": 30,
            "gop": 60,
            "pix_fmt": "yuv420p",
        },
        "audio": {
            "codec": "aac",
            "bitrate": "160k",
            "channels": 2,
            "sample_rate": 48000,
        },
    },
    "1080p": {
        "video": {
            "codec": "libx264",
            "preset": "veryfast",
            "crf": 23,
            "bitrate": None,
            "maxrate": "6000k",
            "bufsize": "12000k",
            "resolution": "1920x1080",
            "fps": 30,
            "gop": 60,
            "pix_fmt": "yuv420p",
        },
        "audio": {
            "codec": "aac",
            "bitrate": "192k",
            "channels": 2,
            "sample_rate": 48000,
        },
    },
}


def setup_logging(level: str):
    level = (level or "info").lower()
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
    )


def _deep_merge(base: dict, override: dict) -> dict:
    """Merge override onto base; nested dicts merge, other values replace.

    Keys present in override with value None still replace (so you can
    clear a preset field, e.g. bitrate: null).
    """
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def apply_encoding_preset(cfg: dict) -> dict:
    """Resolve encoding_preset into video/audio, then apply explicit overrides."""
    name = cfg.get("encoding_preset")
    custom = cfg.get("encoding_presets") or {}
    if not name:
        return cfg

    name = str(name).strip()
    builtin = ENCODING_PRESETS.get(name)
    user = custom.get(name) if isinstance(custom, dict) else None
    if builtin is None and user is None:
        known = sorted(set(ENCODING_PRESETS) | set(custom))
        LOG.error(
            "unknown encoding_preset %r (known: %s)",
            name,
            ", ".join(known) or "(none)",
        )
        sys.exit(2)

    preset = _deep_merge(builtin or {}, user or {})
    merged = dict(cfg)
    merged["video"] = _deep_merge(preset.get("video") or {}, cfg.get("video") or {})
    merged["audio"] = _deep_merge(preset.get("audio") or {}, cfg.get("audio") or {})
    LOG.info(
        "encoding_preset=%s -> %s @ %s (x264 preset=%s)",
        name,
        merged["video"].get("resolution"),
        merged["video"].get("maxrate") or merged["video"].get("bitrate") or f"crf={merged['video'].get('crf')}",
        merged["video"].get("preset"),
    )
    return merged


def load_config() -> dict:
    cfg_path = MEDIA / CONFIG_NAME
    if not cfg_path.is_file():
        LOG.error("config file not found at %s", cfg_path)
        sys.exit(2)
    with cfg_path.open() as f:
        return yaml.safe_load(f) or {}


def scan_videos(cfg: dict) -> list[Path]:
    scan_root = (MEDIA / cfg.get("scan_path", ".")).resolve()
    exts = {f".{e.lower().lstrip('.')}" for e in cfg.get("extensions", [])}
    videos = []
    for p in sorted(scan_root.rglob("*")):
        if not p.is_file():
            continue
        if CACHE_DIR in p.parents:
            continue
        if p.name == CONFIG_NAME:
            continue
        if p.suffix.lower() in exts:
            videos.append(p)
    return videos


def write_playlist(paths: list[Path], out: Path):
    lines = ["ffconcat version 1.0"]
    for p in paths:
        # escape single quotes in path
        safe = str(p).replace("'", r"'\''")
        lines.append(f"file '{safe}'")
    out.write_text("\n".join(lines) + "\n")
    LOG.info("wrote playlist with %d entries -> %s", len(paths), out)


def build_video_filters(cfg: dict) -> list[str]:
    vf = []
    v = cfg.get("video") or {}
    res = v.get("resolution")
    if res:
        w, h = (res.lower().split("x") + [None])[:2]
        # scale preserving aspect ratio, then pad to exact size
        vf.append(
            f"scale={w}:{h}:force_original_aspect_ratio=decrease"
            f",pad={w}:{h}:(ow-iw)/2:(oh-ih)/2"
        )
    fps = v.get("fps")
    if fps:
        vf.append(f"fps={fps}")
    return vf


def encode_args(cfg: dict) -> list[str]:
    v = cfg.get("video") or {}
    a = cfg.get("audio") or {}
    args = []
    # video
    args += ["-c:v", str(v.get("codec", "libx264"))]
    preset = v.get("preset")
    if preset:
        args += ["-preset", str(preset)]
    if v.get("tune"):
        args += ["-tune", str(v["tune"])]
    if v.get("profile"):
        args += ["-profile:v", str(v["profile"])]
    if v.get("level"):
        args += ["-level:v", str(v["level"])]
    if v.get("crf") is not None:
        args += ["-crf", str(v["crf"])]
    if v.get("bitrate"):
        args += ["-b:v", str(v["bitrate"])]
    if v.get("minrate"):
        args += ["-minrate", str(v["minrate"])]
    if v.get("maxrate"):
        args += ["-maxrate", str(v["maxrate"])]
    if v.get("bufsize"):
        args += ["-bufsize", str(v["bufsize"])]
    # Signal HRD + require VBV; with filler this makes the *video ES* CBR
    # (distinct from MPEG-TS muxrate null-packet padding).
    if v.get("nal_hrd"):
        args += ["-nal-hrd", str(v["nal_hrd"])]
    if v.get("gop"):
        args += ["-g", str(v["gop"])]
    if v.get("pix_fmt"):
        args += ["-pix_fmt", str(v["pix_fmt"])]
    if v.get("x264_params"):
        args += ["-x264-params", str(v["x264_params"])]
    vf = build_video_filters(cfg)
    if vf:
        args += ["-vf", ",".join(vf)]
    # audio
    args += ["-c:a", str(a.get("codec", "aac"))]
    if a.get("bitrate"):
        args += ["-b:a", str(a["bitrate"])]
    if a.get("channels"):
        args += ["-ac", str(a["channels"])]
    if a.get("sample_rate"):
        args += ["-ar", str(a["sample_rate"])]
    # sane defaults for streaming
    threads = v.get("threads", 0)
    args += ["-threads", str(threads), "-fflags", "+genpts", "-rtbufsize", "50M"]
    return args


def parse_bitrate_bps(value) -> int | None:
    """Parse ffmpeg-style bitrate strings (20M, 20500k, 20000000) to bits/s."""
    if value is None or value == "":
        return None
    s = str(value).strip().lower().replace(" ", "")
    try:
        if s.endswith("m"):
            return int(float(s[:-1]) * 1_000_000)
        if s.endswith("k"):
            return int(float(s[:-1]) * 1_000)
        return int(float(s))
    except ValueError:
        return None


def mpegts_args(cfg: dict) -> list[str]:
    """MPEG-TS mux options for constant bitrate / packet-sized output."""
    out = cfg.get("output") or {}
    lis = cfg.get("listen") or {}
    args: list[str] = []
    muxrate = out.get("muxrate")
    if muxrate:
        args += ["-muxrate", str(muxrate)]
        # Frequent PCR + PAT so receivers can lock clock on a CBR TS.
        args += [
            "-pcr_period", str(out.get("pcr_period_ms", 40)),
            "-pat_period", str(out.get("pat_period", 0.1)),
            "-sdt_period", str(out.get("sdt_period", 0.5)),
            "-flush_packets", "1",
            "-mpegts_flags", "+resend_headers",
        ]
    pkt = lis.get("payload_size") or out.get("pkt_size")
    if pkt:
        # 1316 = 7 × 188 (standard SRT live TS packetization)
        args += ["-pkt_size", str(pkt)]
    return args


def ffmpeg_srt_url(cfg: dict) -> str:
    lis = cfg.get("listen", {})
    port = lis.get("port", 8888)
    latency = lis.get("latency_ms", 120)
    params = [
        "mode=listener",
        "transtype=live",
        f"latency={latency}",
    ]
    if lis.get("payload_size"):
        params.append(f"pkt_size={lis['payload_size']}")
    if lis.get("passphrase"):
        params.append(f"passphrase={lis['passphrase']}")
    return f"srt://0.0.0.0:{port}?" + "&".join(params)


def tsp_srt_args(cfg: dict) -> list[str]:
    """Build `tsp` args for a TSDuck SRT relay.

    ffmpeg pushes (as SRT caller) into tsp's internal SRT listener on localhost.
    tsp optionally regulates packet timing (CBR pacing), then re-publishes the
    public SRT listener.
    """
    lis = cfg.get("listen", {})
    out = cfg.get("output") or {}
    port = lis.get("port", 8888)
    internal_port = lis.get("internal_port", 5000)
    latency = str(lis.get("latency_ms", 120))
    args = [
        "tsp",
        "-I", "srt", "--listener", f"127.0.0.1:{internal_port}",
        "--transtype", "live", "--messageapi", "--latency", latency,
    ]
    # Pace packets onto the wire at the declared TS muxrate (null/filler CBR).
    mux_bps = parse_bitrate_bps(out.get("muxrate"))
    if out.get("regulate", bool(mux_bps)) and mux_bps:
        burst = int(out.get("packet_burst") or 7)  # 7×188 = 1316
        args += [
            "-P", "regulate",
            "--bitrate", str(mux_bps),
            "--packet-burst", str(burst),
        ]
    args += [
        "-O", "srt", "--listener", f"0.0.0.0:{port}",
        "--transtype", "live", "--messageapi",
        "--latency", latency,
    ]
    if lis.get("payload_size"):
        args += ["--payload-size", str(lis["payload_size"])]
    if lis.get("passphrase"):
        args += ["--passphrase", str(lis["passphrase"])]
    return args


def ffmpeg_srt_push_url(cfg: dict) -> str:
    """ffmpeg pushes its MPEG-TS into tsp's internal SRT listener as a caller."""
    lis = cfg.get("listen") or {}
    internal_port = lis.get("internal_port", 5000)
    latency = lis.get("latency_ms", 120)
    params = [
        "mode=caller",
        "transtype=live",
        f"latency={latency}",
    ]
    if lis.get("payload_size"):
        params.append(f"pkt_size={lis['payload_size']}")
    return f"srt://127.0.0.1:{internal_port}?" + "&".join(params)


def ffprobe_duration(path: Path) -> float:
    try:
        out = subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            stderr=subprocess.DEVNULL,
        )
        return float(out.decode().strip() or 0)
    except Exception:
        return 0.0


def cache_key(src: Path, cfg: dict) -> str:
    """Hash source identity + normalize encode params so preset changes bust cache."""
    st = src.stat()
    v = cfg.get("video") or {}
    enc = "|".join(
        str(v.get(k))
        for k in ("codec", "preset", "crf", "fps", "pix_fmt")
    )
    h = hashlib.sha1(
        f"{src}|{st.st_size}|{st.st_mtime_ns}|{enc}".encode()
    ).hexdigest()
    return f"{src.stem}_{h[:10]}.mkv"


def normalize_one(src: Path, cfg: dict) -> Path:
    """Transcode a source to a common intermediate so concat works for any input."""
    out = CACHE_DIR / cache_key(src, cfg)
    if out.exists():
        LOG.info("cache hit: %s", out.name)
        return out
    tmp = out.with_suffix(".tmp.mkv")
    LOG.info("normalizing %s -> %s", src.name, out.name)
    v = cfg.get("video") or {}
    # Intermediate always uses CRF (even when the live output is CBR).
    crf = v.get("crf")
    if crf is None:
        crf = 20
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
           "-i", str(src),
           "-c:v", str(v.get("codec", "libx264")),
           "-preset", str(v.get("preset", "veryfast")),
           "-crf", str(crf),
           "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-b:a", "160k", "-ac", "2", "-ar", "48000",
           "-r", str(v.get("fps") or 30),
           "-video_track_timescale", "90000",
           "-fflags", "+genpts",
           str(tmp)]
    subprocess.run(cmd, check=True)
    tmp.rename(out)
    return out


def prune_cache(used: set[Path]):
    if not CACHE_DIR.is_dir():
        return
    for p in CACHE_DIR.iterdir():
        if p.is_file() and p not in used:
            LOG.info("pruning stale cache file %s", p.name)
            p.unlink(missing_ok=True)


def main():
    cfg = load_config()
    setup_logging(cfg.get("log_level", "info"))
    cfg = apply_encoding_preset(cfg)
    LOG.info("playr starting; media=%s", MEDIA)

    videos = scan_videos(cfg)
    if not videos:
        LOG.error("no videos found under %s", MEDIA / cfg.get("scan_path", "."))
        sys.exit(2)
    LOG.info("found %d video(s)", len(videos))

    if cfg.get("normalize", False):
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        normalized = []
        for v in videos:
            normalized.append(normalize_one(v, cfg))
        prune_cache(set(normalized))
        videos = normalized

    playlist = CACHE_DIR / "playlist.ffconcat"
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    write_playlist(videos, playlist)

    engine = (cfg.get("output", {}) or {}).get("engine", "tsduck").lower()
    if engine not in ("tsduck", "ffmpeg"):
        LOG.error("unknown output.engine: %s", engine)
        sys.exit(2)

    ffmpeg_cmd = ["ffmpeg", "-hide_banner",
                  "-loglevel", cfg.get("log_level", "info"),
                  "-re",
                  "-stream_loop", "-1",
                  "-f", "concat", "-safe", "0",
                  "-i", str(playlist)]
    ffmpeg_cmd += encode_args(cfg)
    ffmpeg_cmd += mpegts_args(cfg)

    if engine == "ffmpeg":
        ffmpeg_cmd += ["-f", "mpegts", ffmpeg_srt_url(cfg)]
        LOG.info("launching ffmpeg (engine=ffmpeg)")
        LOG.info("cmd: %s", " ".join(ffmpeg_cmd))
        proc = subprocess.Popen(ffmpeg_cmd)
        try:
            proc.wait()
        except KeyboardInterrupt:
            proc.terminate()
        rc = proc.returncode
        LOG.warning("ffmpeg exited with code %s", rc)
        return rc

    # tsduck: ffmpeg pushes (SRT caller) into tsp's internal SRT listener,
    # tsp optionally regulates packet timing, then re-publishes publicly.
    ffmpeg_cmd += ["-f", "mpegts", ffmpeg_srt_push_url(cfg)]
    tsp_cmd = tsp_srt_args(cfg)
    LOG.info("launching pipeline (engine=tsduck)")
    LOG.info("ffmpeg: %s", " ".join(ffmpeg_cmd))
    LOG.info("tsp:    %s", " ".join(tsp_cmd))

    # start tsp first so its internal + public SRT listeners are ready
    tp = subprocess.Popen(tsp_cmd)
    time.sleep(1)
    ff = subprocess.Popen(ffmpeg_cmd)
    try:
        tp_rc = tp.wait()
    except KeyboardInterrupt:
        tp.terminate()
        ff.terminate()
        return 130
    if ff.poll() is None:
        ff.terminate()
    try:
        ff_rc = ff.wait()
    except Exception:
        ff_rc = -1
    LOG.warning("pipeline ended: tsp rc=%s, ffmpeg rc=%s", tp_rc, ff_rc)
    return tp_rc or ff_rc


if __name__ == "__main__":
    sys.exit(main())
