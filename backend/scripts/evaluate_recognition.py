#!/usr/bin/env python3
"""
Biometric Evaluation Harness for FaceAttend Recognition Pipeline.

Evaluates gallery enrollment and probe matching on folder structure:
  <dataset_dir>/enroll/<person>/*.jpg
  <dataset_dir>/probe/<person>/*.jpg

Computes:
  - Genuine and Impostor cosine similarity distributions
  - Rank-1 Recognition Accuracy
  - Threshold sweep table (FAR, FRR)
  - Top-1 vs Top-2 Margin distribution
  - Highest Impostor Score
  - Recommended threshold (highest impostor score + safety margin)
  - Dataset validity check (<20 people or <1,000 impostor comparisons warning)
  - Exports a comprehensive Markdown report
"""

import argparse
from datetime import datetime, timezone
import io
import os
from pathlib import Path
import sys
import time

import numpy as np
from PIL import Image

# Ensure backend root is in sys.path
backend_root = Path(__file__).resolve().parents[1]
if str(backend_root) not in sys.path:
    sys.path.insert(0, str(backend_root))

from app.config import get_settings
from app.face import InsightFaceEngine, get_engine


VALID_EXTS = {".jpg", ".jpeg", ".png", ".webp"}


def load_partition(partition_dir: Path) -> dict[str, list[bytes]]:
    """Loads images grouped by identity: partition_dir/<person>/*.jpg"""
    identities: dict[str, list[bytes]] = {}
    if not partition_dir.is_dir():
        return identities

    for person_dir in sorted(partition_dir.iterdir()):
        if not person_dir.is_dir():
            continue
        person_name = person_dir.name
        images = []
        for img_path in sorted(person_dir.iterdir()):
            if img_path.is_file() and img_path.suffix.lower() in VALID_EXTS:
                try:
                    images.append(img_path.read_bytes())
                except Exception as exc:
                    print(f"Warning: could not read {img_path}: {exc}", file=sys.stderr)
        if images:
            identities[person_name] = images

    return identities


def evaluate_model(
    model_name: str,
    enroll_data: dict[str, list[bytes]],
    probe_data: dict[str, list[bytes]],
    safety_margin: float = 0.10,
) -> dict:
    """Evaluates a single model architecture on enroll and probe sets."""
    print(f"\n{'='*70}\nEVALUATING MODEL ARCHITECTURE: {model_name}\n{'='*70}", flush=True)

    os.environ["INSIGHTFACE_MODEL_NAME"] = model_name
    settings = get_settings()
    settings.insightface_model_name = model_name
    get_engine.cache_clear()
    engine = InsightFaceEngine()

    # 1. Enroll Gallery
    print(f"Enrolling {len(enroll_data)} identities into gallery...", flush=True)
    gallery_vectors: dict[str, list[np.ndarray]] = {}
    for person_id, img_list in enroll_data.items():
        embs = []
        for img_bytes in img_list:
            try:
                emb = engine.embed(img_bytes)
                vec = np.asarray(emb.vector, dtype=np.float32)
                norm = float(np.linalg.norm(vec))
                if norm > 1e-6:
                    vec = vec / norm
                embs.append(vec)
            except Exception as exc:
                print(f"  Warning: enrollment failed for {person_id}: {exc}", file=sys.stderr)
        if embs:
            gallery_vectors[person_id] = embs

    enrolled_persons = list(gallery_vectors.keys())
    if not enrolled_persons:
        raise ValueError(f"No valid gallery embeddings extracted for model {model_name}")

    # 2. Extract Probes
    print(f"Processing probes for {len(probe_data)} identities...", flush=True)
    probes: list[tuple[str, np.ndarray]] = []
    for person_id, img_list in probe_data.items():
        for img_bytes in img_list:
            try:
                emb = engine.embed(img_bytes)
                vec = np.asarray(emb.vector, dtype=np.float32)
                norm = float(np.linalg.norm(vec))
                if norm > 1e-6:
                    vec = vec / norm
                probes.append((person_id, vec))
            except Exception as exc:
                print(f"  Warning: probe extraction failed for {person_id}: {exc}", file=sys.stderr)

    if not probes:
        raise ValueError(f"No valid probe embeddings extracted for model {model_name}")

    # 3. Matching & Metrics
    genuine_scores: list[float] = []
    impostor_scores: list[float] = []
    rank_1_hits = 0
    margin_distribution: list[float] = []

    for true_id, probe_vec in probes:
        # Score probe against all enrolled gallery persons
        person_scores: list[tuple[str, float]] = []
        for gid in enrolled_persons:
            # Person similarity = max similarity across their enrolled photos
            sim = max(float(np.dot(probe_vec, g_vec)) for g_vec in gallery_vectors[gid])
            person_scores.append((gid, sim))

            # Record genuine vs impostor
            if gid == true_id:
                genuine_scores.append(sim)
            else:
                impostor_scores.append(sim)

        # Sort candidate persons descending
        person_scores.sort(key=lambda x: x[1], reverse=True)
        top1_id, top1_sim = person_scores[0]
        top2_sim = person_scores[1][1] if len(person_scores) > 1 else -1.0

        if top1_id == true_id:
            rank_1_hits += 1

        if top2_sim > -1.0:
            margin_distribution.append(top1_sim - top2_sim)

    genuine_arr = np.asarray(genuine_scores, dtype=np.float32)
    impostor_arr = np.asarray(impostor_scores, dtype=np.float32)
    margin_arr = np.asarray(margin_distribution, dtype=np.float32)

    total_probes = len(probes)
    rank1_accuracy = (rank_1_hits / total_probes * 100.0) if total_probes > 0 else 0.0

    # Distributions
    def dist_summary(arr: np.ndarray) -> dict:
        if len(arr) == 0:
            return {"min": 0.0, "mean": 0.0, "median": 0.0, "p95": 0.0, "max": 0.0, "p5": 0.0, "p99": 0.0}
        return {
            "min": float(np.min(arr)),
            "p5": float(np.percentile(arr, 5)),
            "mean": float(np.mean(arr)),
            "median": float(np.median(arr)),
            "p95": float(np.percentile(arr, 95)),
            "p99": float(np.percentile(arr, 99)) if len(arr) >= 100 else float(np.max(arr)),
            "max": float(np.max(arr)),
        }

    genuine_summary = dist_summary(genuine_arr)
    impostor_summary = dist_summary(impostor_arr)
    margin_summary = dist_summary(margin_arr)

    highest_impostor_score = impostor_summary["max"]
    recommended_threshold = round(highest_impostor_score + safety_margin, 3)

    # Threshold Sweep (0.20 to 0.70 in 0.05 steps)
    sweep_thresholds = [round(t, 2) for t in np.arange(0.20, 0.75, 0.05)]
    sweep_table = []
    total_gen = len(genuine_arr) if len(genuine_arr) > 0 else 1
    total_imp = len(impostor_arr) if len(impostor_arr) > 0 else 1

    for t in sweep_thresholds:
        fa_count = int(np.sum(impostor_arr >= t))
        fr_count = int(np.sum(genuine_arr < t))
        sweep_table.append({
            "threshold": t,
            "far_pct": (fa_count / total_imp) * 100.0,
            "frr_pct": (fr_count / total_gen) * 100.0,
            "fa_count": fa_count,
            "fr_count": fr_count,
        })

    return {
        "model_name": model_name,
        "num_gallery_identities": len(enrolled_persons),
        "num_probes": total_probes,
        "num_genuine_comparisons": len(genuine_arr),
        "num_impostor_comparisons": len(impostor_arr),
        "rank_1_hits": rank_1_hits,
        "rank_1_accuracy": rank1_accuracy,
        "genuine_distribution": genuine_summary,
        "impostor_distribution": impostor_summary,
        "margin_distribution": margin_summary,
        "highest_impostor_score": highest_impostor_score,
        "safety_margin": safety_margin,
        "recommended_threshold": recommended_threshold,
        "sweep_table": sweep_table,
    }


def format_markdown_report(results: list[dict], dataset_path: Path) -> str:
    """Formats comprehensive evaluation results as Markdown."""
    lines = [
        "# Biometric Recognition Evaluation Report",
        "",
        f"**Evaluated on**: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}",
        f"**Dataset Path**: `{dataset_path}`",
        "",
        "---",
    ]

    for res in results:
        m_name = res["model_name"]
        num_identities = res["num_gallery_identities"]
        num_impostors = res["num_impostor_comparisons"]
        is_small = num_identities < 20 or num_impostors < 1000

        lines.extend([
            f"## Model: `{m_name}`",
            "",
            f"- **Enrolled Gallery Identities**: {num_identities}",
            f"- **Probe Frames Evaluated**: {res['num_probes']}",
            f"- **Genuine Comparisons**: {res['num_genuine_comparisons']:,}",
            f"- **Impostor Comparisons**: {num_impostors:,}",
            f"- **Rank-1 Accuracy**: **{res['rank_1_accuracy']:.2f}%** ({res['rank_1_hits']}/{res['num_probes']})",
            f"- **Highest Impostor Score**: **`{res['highest_impostor_score']:.4f}`**",
            f"- **Safety Margin Added**: `{res['safety_margin']:.2f}`",
            f"- **Recommended Match Threshold**: **`{res['recommended_threshold']:.3f}`**",
            "",
        ])

        if is_small:
            lines.extend([
                "> [!WARNING]",
                f"> **Dataset Size Warning**: The evaluation dataset contains only {num_identities} identities "
                f"and {num_impostors:,} impostor comparisons. At least 20 identities and 1,000 impostor comparisons "
                "are recommended for error rates to be statistically meaningful.",
                "",
            ])

        g = res["genuine_distribution"]
        i = res["impostor_distribution"]
        m = res["margin_distribution"]

        lines.extend([
            "### Similarity Score Distributions",
            "",
            "| Population | Min | 5th Pct | Mean | Median | 95th Pct | Max |",
            "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
            f"| **Genuine (Same Person)** | {g['min']:.4f} | {g['p5']:.4f} | {g['mean']:.4f} | {g['median']:.4f} | {g['p95']:.4f} | {g['max']:.4f} |",
            f"| **Impostor (Different People)** | {i['min']:.4f} | {i['p5']:.4f} | {i['mean']:.4f} | {i['median']:.4f} | {i['p95']:.4f} | **{i['max']:.4f}** |",
            "",
            f"**Top-1 vs Top-2 Margin Distribution** (runner-up gap):",
            f"- Min: `{m['min']:.4f}` | Median: `{m['median']:.4f}` | Mean: `{m['mean']:.4f}` | Max: `{m['max']:.4f}`",
            "",
            "### Threshold Sweep Table (FAR & FRR)",
            "",
            "| Threshold | FAR (%) | False Accepts | FRR (%) | False Rejects | Status / Notes |",
            "| :---: | :---: | :---: | :---: | :---: | :--- |",
        ])

        for row in res["sweep_table"]:
            notes = []
            if abs(row["threshold"] - 0.45) < 1e-3:
                notes.append("System Default (0.45)")
            if abs(row["threshold"] - res["recommended_threshold"]) < 0.025:
                notes.append("Recommended Operating Point")
            note_str = ", ".join(notes) if notes else ""
            lines.append(
                f"| {row['threshold']:.2f} | {row['far_pct']:8.4f}% | {row['fa_count']:,} | "
                f"{row['frr_pct']:8.4f}% | {row['fr_count']:,} | {note_str} |"
            )

        lines.extend(["", "---", ""])

    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description="Evaluate face recognition models on enroll/probe dataset.")
    parser.add_argument(
        "--dataset",
        type=Path,
        required=True,
        help="Path to folder containing enroll/<person>/*.jpg and probe/<person>/*.jpg",
    )
    parser.add_argument(
        "--models",
        type=str,
        default="buffalo_s,buffalo_l",
        help="Comma-separated model names to evaluate (default: buffalo_s,buffalo_l)",
    )
    parser.add_argument(
        "--safety-margin",
        type=float,
        default=0.10,
        help="Safety margin added to highest impostor score for threshold recommendation (default: 0.10)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("evaluation_report.md"),
        help="Path to write the Markdown evaluation report (default: evaluation_report.md)",
    )

    args = parser.parse_args()

    dataset_dir = args.dataset.resolve()
    enroll_dir = dataset_dir / "enroll"
    probe_dir = dataset_dir / "probe"

    if not enroll_dir.is_dir() or not probe_dir.is_dir():
        print(f"Error: Dataset directory must contain 'enroll/' and 'probe/' subdirectories: {dataset_dir}", file=sys.stderr)
        sys.exit(1)

    enroll_data = load_partition(enroll_dir)
    probe_data = load_partition(probe_dir)

    print(f"Loaded dataset from: {dataset_dir}")
    print(f"  Enroll identities: {len(enroll_data)} ({sum(len(v) for v in enroll_data.values())} images)")
    print(f"  Probe identities:  {len(probe_data)} ({sum(len(v) for v in probe_data.values())} images)")

    models = [m.strip() for m in args.models.split(",") if m.strip()]
    results = []

    for model in models:
        try:
            res = evaluate_model(model, enroll_data, probe_data, safety_margin=args.safety_margin)
            results.append(res)
        except Exception as exc:
            print(f"Error evaluating model {model}: {exc}", file=sys.stderr)

    if not results:
        print("No evaluation results produced.", file=sys.stderr)
        sys.exit(1)

    # Format Markdown
    md_report = format_markdown_report(results, dataset_dir)
    args.output.write_text(md_report, encoding="utf-8")
    print(f"\n[OK] Evaluation report successfully written to: {args.output.resolve()}\n")

    # Print summary to stdout
    print(md_report)


if __name__ == "__main__":
    main()
