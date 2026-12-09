from importlib import resources

import numpy as np
import onnxruntime

SAMPLE_RATE = 16_000
WINDOW = 512
CONTEXT = 64
SPEECH_PROB = 0.5


class SpeechDetector:
    def __init__(self) -> None:
        options = onnxruntime.SessionOptions()
        options.inter_op_num_threads = 1
        options.intra_op_num_threads = 1
        model = resources.files("stakeout_perception").joinpath("silero_vad.onnx").read_bytes()
        self._session = onnxruntime.InferenceSession(
            model, sess_options=options, providers=["CPUExecutionProvider"]
        )

    def speech_seconds(self, samples: np.ndarray) -> float:
        padded = np.pad(samples.astype(np.float32), (0, -len(samples) % WINDOW))
        state = np.zeros((2, 1, 128), dtype=np.float32)
        context = np.zeros((1, CONTEXT), dtype=np.float32)
        rate = np.array(SAMPLE_RATE, dtype=np.int64)
        speech_windows = 0
        for start in range(0, len(padded), WINDOW):
            window = np.concatenate([context, padded[None, start : start + WINDOW]], axis=1)
            prob, state = self._session.run(None, {"input": window, "state": state, "sr": rate})
            context = window[:, -CONTEXT:]
            speech_windows += float(prob.item()) >= SPEECH_PROB
        return speech_windows * WINDOW / SAMPLE_RATE
