"""Persistent local Cohere ASR over JSON lines; no microphone or app control.

stdin requests contain base64 little-endian float32, mono 16 kHz PCM. Finite
capture peaks are clamped to [-1, 1]; NaN and infinity are rejected. stdout
is reserved for protocol records; imports and model output go to stderr.
Optional maxTokens is an integer 1..256 (default 256).
Prepare the pinned local runtime with scripts/setup-cohere.sh before launch.
"""
from __future__ import annotations

import argparse
import array
import base64
import binascii
import contextlib
import json
import math
import os
from pathlib import Path
import sys
import time

MODEL_ID = "mlx-community/cohere-transcribe-2.0-bf16"
MODEL_REVISION = "238024eb52ebbcdda2d2aa90dc5c6bc8f178106b"
SAMPLE_RATE = 16000
MAX_SAMPLES = 30 * SAMPLE_RATE
MAX_PCM_BYTES = MAX_SAMPLES * 4
MAX_AUDIO_CHARACTERS = 4 * ((MAX_PCM_BYTES + 2) // 3)
MAX_REQUEST_BYTES = MAX_AUDIO_CHARACTERS + 4096
LANGUAGES = frozenset({"ar", "de", "el", "en", "es", "fr", "it", "ja", "ko", "nl", "pl", "pt", "vi", "zh", "auto"})
_NORMALIZATION_REPORTED = False


def _emit(output, message):
    output.write(json.dumps(message, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n")
    output.flush()


def _error(error):
    return f"{type(error).__name__}: {error}"[:1024]


def _request(payload):
    global _NORMALIZATION_REPORTED
    if not isinstance(payload, dict):
        raise ValueError("request must be an object")
    request_id = payload.get("id")
    if not isinstance(request_id, str) or not request_id or len(request_id) > 128:
        raise ValueError("id must be a nonempty string of at most 128 characters")
    if type(payload.get("sampleRate")) is not int or payload["sampleRate"] != SAMPLE_RATE:
        raise ValueError("sampleRate must be 16000")
    language = payload.get("language")
    if not isinstance(language, str) or language not in LANGUAGES:
        raise ValueError("unsupported language")
    max_tokens = payload.get("maxTokens", 256)
    if type(max_tokens) is not int or not 1 <= max_tokens <= 256:
        raise ValueError("maxTokens must be an integer from 1 to 256")
    audio = payload.get("audio")
    if not isinstance(audio, str) or len(audio) > MAX_AUDIO_CHARACTERS:
        raise ValueError("audio must be base64 float32 PCM of at most 30 seconds")
    try:
        pcm = base64.b64decode(audio, validate=True)
    except (ValueError, binascii.Error) as error:
        raise ValueError("audio must be valid base64") from error
    if len(pcm) > MAX_PCM_BYTES or len(pcm) % 4:
        raise ValueError("audio must contain complete float32 samples, at most 30 seconds")
    samples = array.array("f")
    samples.frombytes(pcm)
    if sys.byteorder != "little":
        samples.byteswap()
    clipped, peak = 0, 0.0
    for index, sample in enumerate(samples):
        if not math.isfinite(sample):
            raise ValueError("audio samples must be finite float32")
        if sample > 1:
            samples[index] = 1.0
            clipped += 1
            peak = max(peak, sample)
        elif sample < -1:
            samples[index] = -1.0
            clipped += 1
            peak = max(peak, -sample)
    if clipped and not _NORMALIZATION_REPORTED:
        print(f"Cohere PCM: normalized clipped={clipped}/{len(samples)} peak={peak:.6g}", file=sys.stderr, flush=True)
        _NORMALIZATION_REPORTED = True
    return request_id, samples, language, max_tokens



def _metrics(transcriber):
    metrics = getattr(transcriber, "last_metrics", None)
    if not isinstance(metrics, dict):
        return {}
    result = {}
    seconds = metrics.get("modelSeconds")
    if type(seconds) in (int, float):
        try:
            seconds = float(seconds)
            if math.isfinite(seconds) and seconds >= 0:
                result["modelSeconds"] = seconds
        except OverflowError:
            pass
    tokens = metrics.get("generationTokens")
    if type(tokens) is int and 0 <= tokens <= sys.maxsize:
        result["generationTokens"] = tokens
    return result


def run_worker(transcriber, source, output):
    """Serve serial requests to EOF with an injected transcriber (stdlib tests)."""
    try:
        with contextlib.redirect_stdout(sys.stderr):
            transcriber.warmup()
    except Exception as error:
        _emit(output, {"type": "error", "id": None, "error": "startup: " + _error(error)})
        return 1
    _emit(output, {"type": "ready", "model": MODEL_ID, "revision": MODEL_REVISION, "sampleRate": SAMPLE_RATE})
    while True:
        line = source.readline(MAX_REQUEST_BYTES + 1)
        if not line:
            return 0
        if len(line) > MAX_REQUEST_BYTES:
            # Drain one oversized record in bounded pieces so the next record survives.
            while not line.endswith(b"\n"):
                line = source.readline(MAX_REQUEST_BYTES + 1)
                if not line:
                    break
            _emit(output, {"type": "error", "id": None, "error": "request exceeds maximum JSON line size"})
            continue
        if not line.strip():
            continue
        request_id = None
        try:
            payload = json.loads(line)
            if isinstance(payload, dict):
                candidate = payload.get("id")
                if isinstance(candidate, str) and 0 < len(candidate) <= 128:
                    request_id = candidate
            request_id, samples, language, max_tokens = _request(payload)
            # Do not ask a generative recognizer to invent words from silence or clicks.
            quiet = len(samples) < SAMPLE_RATE // 10 or sum(sample * sample for sample in samples) < len(samples) * 1e-8
            with contextlib.redirect_stdout(sys.stderr):
                text = "" if quiet else transcriber.transcribe(samples, language, max_tokens=max_tokens)
            if not isinstance(text, str):
                raise TypeError("model returned a non-string transcript")
            result = {"type": "result", "id": request_id, "text": text}
            if not quiet:
                result.update(_metrics(transcriber))
            _emit(output, result)
        except Exception as error:
            _emit(output, {"type": "error", "id": request_id, "error": _error(error)})


class LocalCohere:
    """Own one materialized MLX model for the lifetime of the worker."""
    def __init__(self, model_path):
        # No runtime network requests or analytics; setup owns public model download.
        os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
        os.environ["HF_HUB_OFFLINE"] = "1"
        os.environ["TRANSFORMERS_OFFLINE"] = "1"
        os.environ["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"
        import mlx.core as mx
        import numpy as np
        from mlx_audio.stt import load
        self.mx, self.np = mx, np
        self.model = load(str(model_path))
        mx.eval(self.model.parameters())
        mx.synchronize()

    def warmup(self):
        # Discard output, compile kernels before native sees ready. No audio playback.
        self._generate(array.array("f", [0.0]) * SAMPLE_RATE, "ko", max_tokens=32)

    def _generate(self, samples, language, *, max_tokens):
        self.last_metrics = {}
        started = time.perf_counter()
        self.mx.synchronize()
        try:
            result = self.model.generate(
                self.np.asarray(samples, dtype=self.np.float32),
                language=language, transcript_mode="verbatim",
                word_timestamps=False, max_tokens=max_tokens,
            )
            text = str(result.text)
        finally:
            self.mx.synchronize()
            self.last_metrics["modelSeconds"] = time.perf_counter() - started
        self.last_metrics["generationTokens"] = getattr(result, "generation_tokens", None)
        return text

    def transcribe(self, samples, language, *, max_tokens=256):
        return self._generate(samples, language, max_tokens=max_tokens)


def _model_path(options):
    if options.model_path:
        path = Path(options.model_path).expanduser()
    else:
        metadata_path = Path(options.runtime_dir).expanduser() / "runtime.json"
        try:
            runtime = json.loads(metadata_path.read_text(encoding="utf-8"))
            if not isinstance(runtime, dict) or runtime.get("model") != MODEL_ID or runtime.get("revision") != MODEL_REVISION or runtime.get("sampleRate") != SAMPLE_RATE:
                raise ValueError("runtime metadata does not match the pinned model")
            path = Path(runtime["modelPath"]).expanduser()
        except (OSError, ValueError, TypeError, KeyError) as error:
            raise RuntimeError("Cohere runtime is unavailable; run scripts/setup-cohere.sh: " + str(error)) from error
    if not path.is_dir() or not (path / "config.json").is_file():
        raise RuntimeError("Cohere local model is unavailable; run scripts/setup-cohere.sh")
    return path


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-path", help="existing local pinned model snapshot (never downloads)")
    parser.add_argument("--runtime-dir", default=os.environ.get("ATTICUS_COHERE_DIR", str(Path.home() / ".config" / "atticus" / "cohere")))
    options = parser.parse_args(argv)
    # Duplicate the protocol fd before redirecting OS stdout too, including native
    # library writes which contextlib alone cannot capture.
    with os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8", buffering=1) as output:
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
        with contextlib.redirect_stdout(sys.stderr):
            try:
                transcriber = LocalCohere(_model_path(options))
            except Exception as error:
                _emit(output, {"type": "error", "id": None, "error": "startup: " + _error(error)})
                return 1
            return run_worker(transcriber, sys.stdin.buffer, output)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except BrokenPipeError:
        raise SystemExit(0)
