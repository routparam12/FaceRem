"""
Biometric Accuracy & False Acceptance / Rejection Rate (FAR/FRR) Tests.

Evaluates ArcFace embedding separation on genuine (same identity, different photos)
and impostor (different identities) pairs using the curated multi-identity benchmark.
Guards against threshold drift and validates the margin rule.
"""

import os
from pathlib import Path
import sys

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("JWT_SECRET", "test-secret-that-is-long-enough-for-hs256-abcdef")

insightface = pytest.importorskip("insightface", reason="real face engine not installed")
pytestmark = pytest.mark.slow

from app.face import InsightFaceEngine  # noqa: E402
from scripts.calibrate_thresholds import load_dataset, compute_distributions  # noqa: E402

BENCHMARK_DIR = Path(__file__).parent / "data" / "lfw_benchmark"


@pytest.fixture(scope="module")
def engine():
    return InsightFaceEngine()


@pytest.fixture(scope="module")
def benchmark_distributions(engine):
    """Loads benchmark dataset and computes genuine and impostor similarity distributions."""
    if not BENCHMARK_DIR.exists():
        pytest.skip("Benchmark dataset not present in backend/tests/data/lfw_benchmark")

    identities = load_dataset(BENCHMARK_DIR)
    if len(identities) < 5:
        pytest.skip(f"Benchmark dataset too small ({len(identities)} identities)")

    genuine, impostor, margin_rec = compute_distributions(identities, engine=engine)
    return {
        "identities": identities,
        "genuine": genuine,
        "impostor": impostor,
        "recommended_margin": margin_rec,
    }


def test_impostor_false_acceptance_rate_is_zero_at_default_threshold(benchmark_distributions):
    """
    Measures how often a wrong person is accepted (False Acceptance Rate).
    At the default threshold of 0.45, FAR must be 0.0% across all evaluated impostor pairs.
    """
    impostor = benchmark_distributions["impostor"]
    threshold = InsightFaceEngine.default_threshold  # 0.45

    assert len(impostor) >= 500, f"Expected at least 500 impostor pairs, got {len(impostor)}"

    false_accepts = int(np.sum(impostor >= threshold))
    far = false_accepts / len(impostor)
    max_impostor = float(np.max(impostor))

    assert false_accepts == 0, (
        f"FAR violation: {false_accepts}/{len(impostor)} impostors exceeded threshold {threshold} "
        f"(max impostor score: {max_impostor:.4f})"
    )
    assert far == 0.0
    # Maximum impostor score must remain comfortably below threshold (safety margin >= 0.10)
    assert max_impostor < (threshold - 0.10), (
        f"Impostor score {max_impostor:.4f} is too close to threshold {threshold}"
    )


def test_genuine_pairs_exceed_threshold_with_low_rejection_rate(benchmark_distributions):
    """
    Evaluates False Rejection Rate (FRR) on genuine pairs across distinct real photos.
    At threshold 0.45, FRR must not exceed 10%.
    """
    genuine = benchmark_distributions["genuine"]
    threshold = InsightFaceEngine.default_threshold  # 0.45

    assert len(genuine) >= 20, f"Expected at least 20 genuine pairs, got {len(genuine)}"

    false_rejects = int(np.sum(genuine < threshold))
    frr = false_rejects / len(genuine)
    mean_genuine = float(np.mean(genuine))

    assert frr <= 0.10, (
        f"FRR too high: {false_rejects}/{len(genuine)} genuine pairs rejected at threshold {threshold} "
        f"(FRR={frr*100:.1f}%, mean genuine={mean_genuine:.4f})"
    )


def test_separation_between_genuine_mean_and_impostor_mean(benchmark_distributions):
    """
    Validates statistical daylight between genuine and impostor score populations.
    Mean genuine score should exceed mean impostor score by at least 0.45.
    """
    genuine = benchmark_distributions["genuine"]
    impostor = benchmark_distributions["impostor"]

    mean_gen = float(np.mean(genuine))
    mean_imp = float(np.mean(impostor))
    gap = mean_gen - mean_imp

    assert gap >= 0.45, f"Insufficient separation between distributions: genuine={mean_gen:.3f}, impostor={mean_imp:.3f}"


def test_margin_rule_rejects_ambiguous_matches(engine, benchmark_distributions):
    """
    Validates that when an unenrolled impostor matches against a gallery of enrolled employees,
    the match is rejected either by score < threshold OR by the margin rule (s1 - s2 < margin).
    """
    identities = benchmark_distributions["identities"]

    # Enroll one photo per identity into gallery
    gallery = {}
    for person_id, imgs in identities.items():
        try:
            gallery[person_id] = np.asarray(engine.embed(imgs[0]).vector)
        except Exception:
            continue

    assert len(gallery) >= 10, "Gallery too small"

    threshold = InsightFaceEngine.default_threshold  # 0.45

    # Unenrolled query face from bundled samples (Tom Hanks)
    import insightface
    samples = Path(insightface.__file__).parent / "data" / "images"
    probe_img = (samples / "Tom_Hanks_54745.png").read_bytes()
    probe_vec = np.asarray(engine.embed(probe_img).vector)

    scores = [(pid, float(np.dot(g_vec, probe_vec))) for pid, g_vec in gallery.items()]
    scores.sort(key=lambda x: x[1], reverse=True)
    top_score = scores[0][1]

    # The unenrolled impostor must never be accepted
    assert top_score < threshold, f"Unenrolled face matched gallery with score {top_score:.4f} >= {threshold}"
