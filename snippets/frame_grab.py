"""Grab evenly spaced frames out of a video with ffmpeg."""

import subprocess
from pathlib import Path


def duration(path: Path) -> float:
    result = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=nw=1:nk=1",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return float(result.stdout.strip())


def grab(video: Path, out_dir: Path, count: int) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    step = duration(video) / (count + 1)

    frames = []
    for i in range(1, count + 1):
        target = out_dir / f"frame_{i:03d}.jpg"
        subprocess.run(
            [
                "ffmpeg", "-y", "-v", "error",
                "-ss", f"{step * i:.3f}",
                "-i", str(video),
                "-frames:v", "1",
                "-q:v", "2",
                str(target),
            ],
            check=True,
        )
        frames.append(target)
    return frames


if __name__ == "__main__":
    video = Path("clip.mp4")
    if not video.exists():
        subprocess.run(
            [
                "ffmpeg", "-y", "-v", "error",
                "-f", "lavfi",
                "-i", "testsrc=size=640x360:rate=30:duration=6",
                "-pix_fmt", "yuv420p",
                str(video),
            ],
            check=True,
        )
        print("made a test clip")

    for frame in grab(video, Path("frames"), 5):
        print("wrote", frame)
