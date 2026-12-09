"""Cohere worker protocol tests need only the Python standard library."""
from __future__ import annotations

import array
import base64
import importlib
import io
import json
import math
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest


class FakeTranscriber:
    def __init__(self):
        self.calls = []
        self.warmed = False
        self.failure = None

    def warmup(self):
        self.warmed = True

    def transcribe(self, samples, language, *, max_tokens=256):
        assert self.warmed
        self.calls.append((samples, language, max_tokens))
        if self.failure:
            failure, self.failure = self.failure, None
            raise failure
        return "유튜브 재생해줘."


class CohereWorkerTests(unittest.TestCase):
    def setUp(self):
        try:
            self.worker = importlib.import_module("assistant.cohere_worker")
        except ModuleNotFoundError as error:
            if error.name != "assistant.cohere_worker":
                raise
            self.fail("The persistent Cohere worker has not been implemented")

    def request(self, **changes):
        pcm = struct.pack("<" + "f" * 3200, *([0.02, -0.02] * 1600))
        request = {"id": "request-1", "audio": base64.b64encode(pcm).decode("ascii"), "sampleRate": 16000, "language": "ko"}
        request.update(changes)
        return request

    def run_stream(self, lines, transcriber=None):
        transcriber = transcriber or FakeTranscriber()
        source = io.BytesIO(b"".join((json.dumps(line).encode() if not isinstance(line, bytes) else line) + b"\n" for line in lines))
        sink = io.StringIO()
        code = self.worker.run_worker(transcriber, source, sink)
        return code, [json.loads(line) for line in sink.getvalue().splitlines()], transcriber

    def test_warms_before_ready_then_returns_unicode_and_preserves_id(self):
        transcriber = FakeTranscriber()
        sink = io.StringIO()
        original_warmup = transcriber.warmup
        def warmup():
            self.assertEqual(sink.getvalue(), "")
            original_warmup()
        transcriber.warmup = warmup
        code = self.worker.run_worker(transcriber, io.BytesIO(json.dumps(self.request(id="재생-1")).encode()+b"\n"), sink)
        output = [json.loads(line) for line in sink.getvalue().splitlines()]
        self.assertEqual(code, 0)
        self.assertEqual(output[0], {"type": "ready", "model": "mlx-community/cohere-transcribe-2.0-bf16", "revision": "238024eb52ebbcdda2d2aa90dc5c6bc8f178106b", "sampleRate": 16000})
        self.assertEqual(output[1], {"type": "result", "id": "재생-1", "text": "유튜브 재생해줘."})
        self.assertAlmostEqual(transcriber.calls[0][0][0], 0.02, places=6)
        self.assertEqual(transcriber.calls[0][1], "ko")

    def test_invalid_json_utf8_and_scalar_do_not_crash_next_request(self):
        code, out, transcriber = self.run_stream([b"{invalid", b"\xff", [], self.request()])
        self.assertEqual(code, 0)
        self.assertEqual([item["type"] for item in out], ["ready", "error", "error", "error", "result"])
        self.assertEqual(len(transcriber.calls), 1)

    def test_rejects_invalid_shape_rate_language_id_and_base64(self):
        invalid = [self.request(id=""), self.request(id=12), self.request(sampleRate=True), self.request(sampleRate=48000), self.request(language="xx"), self.request(language=None), self.request(audio="!invalid"), self.request(audio=10), self.request(audio="AAAA")]
        _, out, transcriber = self.run_stream(invalid + [self.request(id="valid")])
        self.assertTrue(all(item["type"] == "error" for item in out[1:-1]))
        self.assertEqual(out[-1]["id"], "valid")
        self.assertEqual(len(transcriber.calls), 1)

    def test_optional_token_budget_defaults_to_256_and_passes_wake_64(self):
        _, out, transcriber = self.run_stream([self.request(), self.request(maxTokens=64), self.request(maxTokens=1), self.request(maxTokens=256)])
        self.assertTrue(all(item["type"] == "result" for item in out[1:]))
        self.assertEqual([call[2] for call in transcriber.calls], [256, 64, 1, 256])

    def test_token_budget_rejects_non_integer_or_out_of_range_and_recovers(self):
        invalid = [self.request(maxTokens=value) for value in [0, 257, -1, 64.0, True, False, None, "64"]]
        _, out, transcriber = self.run_stream(invalid + [self.request(maxTokens=64)])
        self.assertTrue(all(item["type"] == "error" for item in out[1:-1]))
        self.assertEqual(out[-1]["type"], "result")
        self.assertEqual([call[2] for call in transcriber.calls], [64])

    def test_optional_metrics_are_returned_even_for_empty_model_text(self):
        transcriber = FakeTranscriber()
        transcriber.last_metrics = {"modelSeconds": 0.25, "generationTokens": 0}
        transcriber.transcribe = lambda samples, language, **kwargs: ""
        _, out, _ = self.run_stream([self.request()], transcriber)
        self.assertEqual(out[1], {"type": "result", "id": "request-1", "text": "", "modelSeconds": 0.25, "generationTokens": 0})

    def test_invalid_optional_metrics_are_omitted_without_losing_text(self):
        invalid = [(math.nan, math.nan), (math.inf, math.inf), (-1, -1), (True, True), ("1", "1"), (None, None), (10**400, 10**400), (0.1, 1.0)]
        for seconds, tokens in invalid:
            with self.subTest(seconds=seconds, tokens=tokens):
                transcriber = FakeTranscriber()
                transcriber.last_metrics = {"modelSeconds": seconds, "generationTokens": tokens}
                _, out, _ = self.run_stream([self.request()], transcriber)
                self.assertEqual(out[1]["text"], "유튜브 재생해줘.")
                self.assertNotIn("generationTokens", out[1])
                if seconds != 0.1:
                    self.assertNotIn("modelSeconds", out[1])

    def test_silent_request_does_not_repeat_previous_model_metrics(self):
        transcriber = FakeTranscriber()
        transcriber.last_metrics = {"modelSeconds": 0.25, "generationTokens": 7}
        zero = base64.b64encode(b"\0" * 16000 * 4).decode()
        _, out, _ = self.run_stream([self.request(), self.request(audio=zero)], transcriber)
        self.assertEqual(out[-1], {"type": "result", "id": "request-1", "text": ""})

    def test_rejects_nonfinite_pcm(self):
        invalid = []
        for sample in [math.nan, math.inf, -math.inf]:
            pcm = struct.pack("<f", sample) * 3200
            invalid.append(self.request(audio=base64.b64encode(pcm).decode()))
        _, out, transcriber = self.run_stream(invalid)
        self.assertTrue(all(item["type"] == "error" for item in out[1:]))
        self.assertEqual(transcriber.calls, [])

    def test_finite_capture_peaks_are_clamped_before_model(self):
        values = [1.01, 2.0, -2.0, 0.25, -0.5, 0.0, 1.0, -1.0] * 400
        pcm = struct.pack("<" + "f" * len(values), *values)
        code, out, transcriber = self.run_stream([self.request(audio=base64.b64encode(pcm).decode())])
        self.assertEqual(code, 0)
        self.assertEqual(out[1]["type"], "result")
        self.assertEqual(list(transcriber.calls[0][0][:8]), [1.0, 1.0, -1.0, 0.25, -0.5, 0.0, 1.0, -1.0])

    def test_thirty_second_limit_and_oversized_line_recover(self):
        maximum = struct.pack("<f", 0.02) * (16000 * 30)
        too_large = self.request(audio=base64.b64encode(maximum+b"\0\0\0\0").decode())
        huge_line = b"x" * (self.worker.MAX_REQUEST_BYTES + 10)
        _, out, transcriber = self.run_stream([too_large, huge_line, self.request(audio=base64.b64encode(maximum).decode())])
        self.assertEqual([item["type"] for item in out], ["ready", "error", "error", "result"])
        self.assertEqual(len(transcriber.calls), 1)
        self.assertEqual(len(transcriber.calls[0][0]), 16000 * 30)

    def test_silence_and_too_short_audio_return_empty_without_model(self):
        zero = base64.b64encode(b"\0" * 16000 * 4).decode()
        short = base64.b64encode(struct.pack("<f", 0.5) * 100).decode()
        _, out, transcriber = self.run_stream([self.request(audio=zero), self.request(audio=short), self.request(audio="")])
        self.assertEqual([item["text"] for item in out[1:]], ["", "", ""])
        self.assertEqual(transcriber.calls, [])

    def test_original_model_error_is_clear_and_next_request_survives(self):
        transcriber = FakeTranscriber()
        transcriber.failure = RuntimeError("Metal command failed")
        _, out, transcriber = self.run_stream([self.request(), self.request(id="next")], transcriber)
        self.assertEqual(out[1]["type"], "error")
        self.assertIn("RuntimeError: Metal command failed", out[1]["error"])
        self.assertEqual(out[2]["type"], "result")
        self.assertEqual(len(transcriber.calls), 2)

    def test_warmup_failure_emits_startup_error_and_no_ready(self):
        transcriber = FakeTranscriber()
        def warmup():
            raise RuntimeError("weights unavailable")
        transcriber.warmup = warmup
        code, out, _ = self.run_stream([], transcriber)
        self.assertEqual(code, 1)
        self.assertEqual(out[0]["type"], "error")
        self.assertIsNone(out[0]["id"])
        self.assertIn("weights unavailable", out[0]["error"])

    def test_model_adapter_uses_fixed_generation_settings_and_materializes(self):
        class MX:
            def __init__(self): self.syncs = 0
            def synchronize(self): self.syncs += 1
        class Model:
            def __init__(self): self.kwargs = None
            def generate(self, audio, **kwargs):
                self.kwargs = kwargs
                return type("Result", (), {"text": "결과"})()
        backend = self.worker.LocalCohere.__new__(self.worker.LocalCohere)
        backend.mx = MX()
        backend.model = Model()
        backend.np = type("NP", (), {"asarray": staticmethod(lambda x, dtype: x), "float32": "float32"})()
        self.assertEqual(backend.transcribe(array.array("f", [0.1] * 3200), "ko"), "결과")
        self.assertEqual(backend.model.kwargs, {"language": "ko", "transcript_mode": "verbatim", "word_timestamps": False, "max_tokens": 256})
        self.assertEqual(backend.mx.syncs, 2)

    def test_model_adapter_passes_custom_budget_and_records_empty_result_metrics(self):
        class MX:
            def synchronize(self): pass
        class Model:
            def generate(self, audio, **kwargs):
                self.kwargs = kwargs
                return type("Result", (), {"text": "", "generation_tokens": 3})()
        backend = self.worker.LocalCohere.__new__(self.worker.LocalCohere)
        backend.mx = MX()
        backend.model = Model()
        backend.np = type("NP", (), {"asarray": staticmethod(lambda x, dtype: x), "float32": "float32"})()
        self.assertEqual(backend.transcribe(array.array("f", [0.1] * 3200), "ko", max_tokens=64), "")
        self.assertEqual(backend.model.kwargs["max_tokens"], 64)
        self.assertEqual(backend.last_metrics["generationTokens"], 3)
        self.assertTrue(math.isfinite(backend.last_metrics["modelSeconds"]))
        self.assertGreaterEqual(backend.last_metrics["modelSeconds"], 0)
        def fail(audio, **kwargs):
            raise RuntimeError("model failed")
        backend.model.generate = fail
        with self.assertRaisesRegex(RuntimeError, "model failed"):
            backend.transcribe(array.array("f", [0.1] * 3200), "ko", max_tokens=64)
        self.assertNotIn("generationTokens", backend.last_metrics)

    def test_malformed_runtime_metadata_points_to_setup_without_importing_mlx(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "runtime.json").write_text("[]")
            options = type("Options", (), {"model_path": None, "runtime_dir": directory})()
            with self.assertRaisesRegex(RuntimeError, "setup-cohere.sh"):
                self.worker._model_path(options)

    def test_missing_runtime_reports_error_without_importing_mlx(self):
        result = subprocess.run([sys.executable, "assistant/cohere_worker.py", "--runtime-dir", "/path/that/does/not/exist"], input="", text=True, capture_output=True)
        self.assertEqual(result.returncode, 1)
        message = json.loads(result.stdout)
        self.assertEqual(message["type"], "error")
        self.assertIn("setup-cohere.sh", message["error"])
        self.assertNotIn("ModuleNotFoundError", message["error"])


@unittest.skipUnless(os.environ.get("ATTICUS_COHERE_INTEGRATION") == "1", "opt-in local model integration")
class CohereRealModelIntegrationTests(unittest.TestCase):
    def test_known_synthetic_wav_through_stdio(self):
        import wave
        model_path = os.environ["ATTICUS_COHERE_MODEL_PATH"]
        audio_path = os.environ["ATTICUS_COHERE_TEST_WAV"]
        with wave.open(audio_path, "rb") as wav:
            self.assertEqual((wav.getframerate(),wav.getnchannels(),wav.getsampwidth()), (16000,1,2))
            raw = wav.readframes(wav.getnframes())
        samples = array.array("h"); samples.frombytes(raw)
        if sys.byteorder != "little": samples.byteswap()
        pcm = b"".join(struct.pack("<f", value/32768.0) for value in samples)
        request = {"id":"integration", "audio":base64.b64encode(pcm).decode(), "sampleRate":16000, "language":"ko"}
        result = subprocess.run([sys.executable,"assistant/cohere_worker.py","--model-path",model_path],input=json.dumps(request)+"\n",text=True,capture_output=True,timeout=60)
        self.assertEqual(result.returncode,0,result.stderr)
        output=[json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual([line["type"] for line in output],["ready","result"])
        self.assertEqual(output[1]["id"],"integration")
        self.assertIn("유튜브",output[1]["text"])
        self.assertIn("재생",output[1]["text"])


if __name__ == "__main__":
    unittest.main()
