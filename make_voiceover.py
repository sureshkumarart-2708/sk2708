"""
Generate a Tamil Neural Voice-Over MP3 using edge-tts and output base64 for inline embedding.
"""

import asyncio
import base64
import sys
from pathlib import Path

import edge_tts


async def synth(text: str, out_mp3: Path, voice: str = "ta-IN-PallaviNeural") -> None:
    communicate = edge_tts.Communicate(text, voice)
    await communicate.save(str(out_mp3))


def main():
    if len(sys.argv) < 3:
        raise SystemExit("Usage: python make_voiceover.py <out_mp3> <out_b64> [text]")

    out_mp3 = Path(sys.argv[1])
    out_b64 = Path(sys.argv[2])
    text = sys.argv[3] if len(sys.argv) > 3 else (
        "வணக்கம்! இது Antigravity தமிழ் வாய்ஸ் ஓவர் டெமோ. "
        "இனி உங்கள் ஒவ்வொரு பதிலுக்கும் கீழே, சுத்தமான தமிழ் குரலில் இந்த மாதிரி Audio Player இணைத்துத் தர முடியும். "
        "இதில் நீங்கள் Play அழுத்தி, பேச்சை நேரடியாகக் கேட்கலாம்!"
    )

    out_mp3.parent.mkdir(parents=True, exist_ok=True)
    out_b64.parent.mkdir(parents=True, exist_ok=True)

    asyncio.run(synth(text, out_mp3))
    b64 = base64.b64encode(out_mp3.read_bytes()).decode("ascii")
    out_b64.write_text(b64, encoding="ascii")
    js_path = out_mp3.with_name("voice_data.js")
    js_path.write_text(f'window.VOICE_DATA = "data:audio/mpeg;base64,{b64}";', encoding="ascii")
    print(f"Generated MP3: {out_mp3} ({out_mp3.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
