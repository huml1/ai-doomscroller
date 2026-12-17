"""ai-doomscroller: Autonomous AI doomscrolling agent & feed curator for Instagram Reels & Threads over Android ADB."""

from .adb_controller import AndroidADBController, ReelSnapshot
from .audio_transcriber import ReelAudioTranscriber, TranscriptResult
from .decision_client import (
    DecisionResult,
    DryRunEvaluator,
    GeminiDecisionEvaluator,
    GeminiJsonEvaluator,
    create_evaluator,
)
from .threads_controller import ThreadPost, ThreadsController, ThreadsScreenState

__version__ = "0.1.0"

__all__ = [
    "__version__",
    "AndroidADBController",
    "ReelSnapshot",
    "ThreadsController",
    "ThreadPost",
    "ThreadsScreenState",
    "DecisionResult",
    "DryRunEvaluator",
    "GeminiDecisionEvaluator",
    "GeminiJsonEvaluator",
    "create_evaluator",
    "ReelAudioTranscriber",
    "TranscriptResult",
]
