from pathlib import Path
import subprocess


root = Path(__file__).resolve().parent
columns = [23, 109, 274, 366, 511, 688]
rain = "+".join(
    f"lt(abs(X-{x}),1.2)*lt(mod(Y-65*T+{index * 73},520),{10 + index % 3 * 3})"
    for index, x in enumerate(columns)
)
filters = (
    "[0:v]scale=1920:1080:force_original_aspect_ratio=increase,crop=1920:1080[scene];"
    f"[1:v]format=rgba,geq=r=160:g=190:b=215:a='min(26,26*({rain}))'[rain];"
    "[2:v]format=rgba,geq=r=255:g=180:b=95:"
    "a='6*(0.5+0.5*sin(2*PI*T/8))*exp(-((X-110)^2+(Y-130)^2)/5000)'[glow];"
    "[scene][rain]overlay=x=1080:y=18:shortest=1[wet];"
    "[wet][glow]overlay=x=1100:y=400:shortest=1,format=yuv420p[out]"
)
output = root / "welcome.tmp.mp4"
subprocess.run([
    "ffmpeg", "-v", "error", "-y", "-loop", "1", "-framerate", "30", "-i", str(root / "welcome.png"),
    "-f", "lavfi", "-i", "nullsrc=size=760x520:rate=30",
    "-f", "lavfi", "-i", "nullsrc=size=220x260:rate=30",
    "-filter_complex", filters, "-map", "[out]", "-t", "32", "-c:v", "libx264",
    "-preset", "fast", "-threads", "4", "-crf", "20", "-movflags", "+faststart", str(output),
], check=True)
output.replace(root / "welcome.mp4")
