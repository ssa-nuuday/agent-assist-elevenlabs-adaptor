"""Generate synthetic audio fixture files for testing.

Creates minimal WAV files (PCM L16, 8000 Hz, mono) that are valid for the
AudioHook pipeline but do NOT contain real speech.  The E2E latency test
needs a file that ElevenLabs can return at least a partial transcript for;
real Danish speech clips will produce better results, but these serve as
CI-safe fallbacks.

Usage
-----
    python tests/fixtures/generate.py

Outputs
-------
  tests/fixtures/sample_en.wav   — 3 s English-ish sine tones (440 Hz)
  tests/fixtures/sample_da.wav   — 3 s Danish-ish sine tones (different freq)
  tests/fixtures/silence.wav     — 2 s of silence
  tests/fixtures/short.wav       — 0.1 s very short clip
"""

import math
import os
import struct
import wave

FIXTURES_DIR = os.path.dirname(__file__)


def _sine_wave(freq_hz: float, duration_s: float, sample_rate: int = 8000) -> bytes:
    n = int(sample_rate * duration_s)
    samples = []
    for i in range(n):
        t = i / sample_rate
        val = int(32767 * math.sin(2 * math.pi * freq_hz * t))
        # clamp to 16-bit signed
        val = max(-32768, min(32767, val))
        samples.append(val)
    return struct.pack(f"<{n}h", *samples)


def _silence(duration_s: float, sample_rate: int = 8000) -> bytes:
    n = int(sample_rate * duration_s)
    return b"\x00\x00" * n


def _write_wav(path: str, data: bytes, sample_rate: int = 8000) -> None:
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)       # 16-bit
        wf.setframerate(sample_rate)
        wf.writeframes(data)
    print(f"  wrote {path}  ({len(data)//2 // sample_rate:.1f}s, {sample_rate}Hz)")


def main() -> None:
    os.makedirs(FIXTURES_DIR, exist_ok=True)

    # sample_en.wav: 3s of 440Hz sine (Middle A) as a stand-in for speech
    _write_wav(
        os.path.join(FIXTURES_DIR, "sample_en.wav"),
        _sine_wave(440, 3.0) + _silence(0.5),
    )

    # sample_da.wav: 3s of 220Hz + 330Hz to produce a different-sounding tone
    da_audio = bytearray()
    for i in range(int(8000 * 3.0)):
        t = i / 8000
        val = int(16000 * math.sin(2 * math.pi * 220 * t)
                  + 8000 * math.sin(2 * math.pi * 330 * t))
        val = max(-32768, min(32767, val))
        da_audio += struct.pack("<h", val)
    _write_wav(
        os.path.join(FIXTURES_DIR, "sample_da.wav"),
        bytes(da_audio) + _silence(0.5),
    )

    # silence.wav: 2s of silence (tests graceful handling)
    _write_wav(
        os.path.join(FIXTURES_DIR, "silence.wav"),
        _silence(2.0),
    )

    # short.wav: 0.1s (tests very short clip)
    _write_wav(
        os.path.join(FIXTURES_DIR, "short.wav"),
        _sine_wave(440, 0.1),
    )

    print("Done. Replace sample_da.wav with real Danish speech for a meaningful STT test.")


if __name__ == "__main__":
    main()
