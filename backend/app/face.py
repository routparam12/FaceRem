"""
Face embedding, quality evaluation, and organization-scoped vector search.

Recognition is a server responsibility. All inference is offloaded from the async event loop.
Embeddings are L2-normalized 512-d ArcFace vectors.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
from dataclasses import dataclass
from functools import lru_cache
import io
import logging

import numpy as np
from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import get_settings
from .models import Employee, FaceProfile
from .security import AppError

logger = logging.getLogger("faceattend.face")

_executor = concurrent.futures.ThreadPoolExecutor(max_workers=4)


@dataclass(frozen=True)
class QualityMetrics:
    passed: bool
    reason: str
    det_score: float
    face_width: int
    face_height: int
    blur_score: float
    brightness: float
    yaw: float
    pitch: float
    roll: float
    ear: float
    vector: list[float]
    bbox: tuple[float, float, float, float] | None = None


@dataclass(frozen=True)
class Embedding:
    vector: list[float]
    quality: float
    model_name: str
    model_version: str
    pose: str = "FRONT"
    yaw: float = 0.0
    ear: float = 0.3
    bbox: tuple[float, float, float, float] | None = None


def compute_blur_score(image: Image.Image) -> float:
    """Computes Laplacian variance as an edge-density / sharpness indicator.

    To be scale- and resolution-invariant, images larger than 640px in their
    maximum dimension are scaled down to canonical 640px so high-resolution camera
    captures (e.g. 1080p, 4K) from mobile sensors do not have their Laplacian
    gradients artificially diluted across a large pixel grid.
    """
    w, h = image.size
    max_dim = 640
    if max(w, h) > max_dim:
        scale = max_dim / max(w, h)
        image = image.resize(
            (max(1, int(w * scale)), max(1, int(h * scale))),
            Image.Resampling.BILINEAR,
        )
    gray = np.array(image.convert("L"), dtype=np.float32)
    if gray.shape[0] < 3 or gray.shape[1] < 3:
        return 0.0
    laplacian = (
        -4 * gray[1:-1, 1:-1]
        + gray[:-2, 1:-1] + gray[2:, 1:-1]
        + gray[1:-1, :-2] + gray[1:-1, 2:]
    )
    return float(laplacian.var())


def compute_eye_aspect_ratio(landmarks: np.ndarray) -> float:
    """Computes Eye Aspect Ratio (EAR) from 106-point facial landmarks."""
    if landmarks is None or len(landmarks) < 106:
        return 0.3
    # Left eye: corners 35, 39; eyelids 37, 41
    left_v = np.linalg.norm(landmarks[37] - landmarks[41])
    left_h = np.linalg.norm(landmarks[35] - landmarks[39])
    left_ear = left_v / (left_h + 1e-6)

    # Right eye: corners 89, 93; eyelids 91, 95
    right_v = np.linalg.norm(landmarks[91] - landmarks[95])
    right_h = np.linalg.norm(landmarks[89] - landmarks[93])
    right_ear = right_v / (right_h + 1e-6)

    return float((left_ear + right_ear) / 2.0)


class StubEngine:
    """
    A normalised grayscale descriptor for dev/test suites.
    Simulates quality and pose evaluation without downloading models.
    """

    model_name = "stub-gray16"
    model_version = "0"

    @property
    def default_threshold(self) -> float:
        return get_settings().get_recognition_threshold("stub")

    @property
    def default_margin(self) -> float:
        return get_settings().get_recognition_margin("stub")

    def extract_frame_metrics(
        self,
        image_bytes: bytes,
        require_pose: bool = False,
        require_ear: bool = False,
    ) -> QualityMetrics:
        try:
            image = Image.open(io.BytesIO(image_bytes))
            image = ImageOps.exif_transpose(image).convert("L")
        except Exception:
            raise AppError("FACE_QUALITY_LOW", "The uploaded image could not be read.", 422, reason="CORRUPT")

        # Deterministic simulation for test suites based on image width
        if image.width == 111:
            raise AppError("MULTIPLE_FACES", "More than one face was detected.", 422, reason="MULTIPLE_FACES")
        if image.width == 112:
            raise AppError("FACE_NOT_FOUND", "No face was detected in the frame.", 422, reason="NO_FACE")
        if image.width == 113:
            raise AppError("FACE_QUALITY_LOW", "Frame is too blurry.", 422, reason="BLURRY")

        pixels = np.asarray(image, dtype=np.float32)
        if pixels.size == 0 or pixels.std() < 1e-4:
            raise AppError("FACE_QUALITY_LOW", "The image is blank or has no detail.", 422, reason="BLANK")

        resized = image.resize((16, 16))
        px16 = np.asarray(resized, dtype=np.float32).flatten()
        centred = px16 - px16.mean()
        norm = float(np.linalg.norm(centred))
        vec = (centred / max(norm, 1e-6)).tolist()

        return QualityMetrics(
            passed=True,
            reason="VALID",
            det_score=0.99,
            face_width=image.width,
            face_height=image.height,
            blur_score=50.0,
            brightness=float(pixels.mean()),
            yaw=0.0,
            pitch=0.0,
            roll=0.0,
            ear=0.3,
            vector=vec,
            bbox=(0.0, 0.0, float(image.width), float(image.height)),
        )

    def extract_burst_metrics(
        self,
        burst_bytes: bytes,
        tracking_bbox: tuple[float, float, float, float] | None = None,
        require_pose: bool = False,
        require_ear: bool = False,
    ) -> QualityMetrics:
        return self.extract_frame_metrics(burst_bytes, require_pose=require_pose, require_ear=require_ear)

    def embed(self, image_bytes: bytes, expected_pose: str | None = None) -> Embedding:
        try:
            image = Image.open(io.BytesIO(image_bytes))
            image = ImageOps.exif_transpose(image).convert("L")
        except Exception:
            raise AppError("FACE_QUALITY_LOW", "The uploaded image could not be read.", 422, reason="CORRUPT")

        if image.width == 111:
            raise AppError("MULTIPLE_FACES", "More than one face was detected.", 422, reason="MULTIPLE_FACES")
        if image.width == 112:
            raise AppError("FACE_NOT_FOUND", "No face was detected in the frame.", 422, reason="NO_FACE")
        if image.width == 113:
            raise AppError("FACE_QUALITY_LOW", "Frame is too blurry.", 422, reason="BLURRY")
        if image.width == 114:
            raise AppError("FACE_QUALITY_LOW", "Pose mismatch.", 422, reason="POSE_MISMATCH")

        pixels = np.asarray(image.resize((16, 16)), dtype=np.float32).flatten()
        centred = pixels - pixels.mean()
        norm = float(np.linalg.norm(centred))
        if norm < 1e-6:
            raise AppError("FACE_QUALITY_LOW", "The image is blank or has no detail.", 422, reason="BLANK")

        quality = float(min(1.0, pixels.std() / 64.0))
        pose = expected_pose or "FRONT"
        yaw = 0.0 if pose == "FRONT" else (-25.0 if pose == "LEFT" else 25.0)

        return Embedding(
            vector=(centred / norm).tolist(),
            quality=quality,
            model_name=self.model_name,
            model_version=self.model_version,
            pose=pose,
            yaw=yaw,
            bbox=(0.0, 0.0, float(image.width), float(image.height)),
        )


class InsightFaceEngine:
    """
    Real face recognition: RetinaFace detection + 106-point alignment + ArcFace 512-d embeddings.
    """

    model_name = "buffalo_l"
    model_version = "1"
    _PAD_RATIO = 0.5

    @property
    def default_threshold(self) -> float:
        return get_settings().get_recognition_threshold(self.model_name)

    @property
    def default_margin(self) -> float:
        return get_settings().get_recognition_margin(self.model_name)

    def __init__(self) -> None:
        from insightface.app import FaceAnalysis

        self.model_name = get_settings().insightface_model_name
        self._app = FaceAnalysis(
            name=self.model_name,
            allowed_modules=["detection", "recognition", "landmark_3d_68", "landmark_2d_106"],
        )
        self._app.prepare(ctx_id=-1, det_size=(320, 320))

    def _detect_faces_fast(
        self,
        img_bgr: np.ndarray,
        det_size: tuple[int, int] = (320, 320),
        max_num: int = 0,
        require_pose: bool = False,
        require_ear: bool = False,
    ) -> list:
        """
        Fast-path face analysis:
        Runs SCRFD detection and ArcFace recognition directly.
        Executes landmark_3d_68 and landmark_2d_106 ONLY when explicitly required
        by pose verification or eye-aspect-ratio (blink) liveness challenges.
        """
        det_model = self._app.models.get("detection")
        if det_model is None:
            return []
        bboxes, kpss = det_model.detect(img_bgr, input_size=det_size, max_num=max_num, metric="default")
        if bboxes.shape[0] == 0:
            return []

        from insightface.app.common import Face
        rec_model = self._app.models.get("recognition")
        pose_model = self._app.models.get("landmark_3d_68") if require_pose else None
        ear_model = self._app.models.get("landmark_2d_106") if require_ear else None

        faces = []
        for i in range(bboxes.shape[0]):
            bbox = bboxes[i, 0:4]
            det_score = float(bboxes[i, 4])
            kps = kpss[i] if kpss is not None else None
            face = Face(bbox=bbox, kps=kps, det_score=det_score)

            if pose_model is not None:
                pose_model.get(img_bgr, face)
            if ear_model is not None:
                ear_model.get(img_bgr, face)
            if rec_model is not None:
                rec_model.get(img_bgr, face)
            faces.append(face)
        return faces

    def _detect(self, image: Image.Image) -> list:
        rgb = np.asarray(image)
        bgr = np.ascontiguousarray(rgb[:, :, ::-1])
        return self._detect_faces_fast(bgr, det_size=(320, 320), require_pose=True, require_ear=True)

    def extract_burst_metrics(
        self,
        burst_bytes: bytes,
        tracking_bbox: tuple[float, float, float, float] | None = None,
        require_pose: bool = False,
        require_ear: bool = False,
    ) -> QualityMetrics:
        """
        Fast-path metric extraction for burst liveness frames.
        Crops ROI around primary face bounding box with 35% margin to avoid full detection.
        Falls back to downscaled burst frame if face moves outside tracking window.
        """
        try:
            image = Image.open(io.BytesIO(burst_bytes))
            image = ImageOps.exif_transpose(image).convert("RGB")
        except (UnidentifiedImageError, OSError, Exception):
            raise AppError("FACE_QUALITY_LOW", "The uploaded burst image could not be read.", 422, reason="CORRUPT")

        # Fast tracking path: if primary face bbox is known, crop the ROI with 35% margin
        if tracking_bbox is not None:
            x1, y1, x2, y2 = tracking_bbox
            w, h = x2 - x1, y2 - y1
            pad = 0.35
            crop_box = (
                max(0, int(x1 - w * pad)),
                max(0, int(y1 - h * pad)),
                min(image.width, int(x2 + w * pad)),
                min(image.height, int(y2 + h * pad)),
            )
            cropped = image.crop(crop_box)
            # Downscale cropped ROI to max 224px if larger for accelerated inference
            max_c = max(cropped.size)
            if max_c > 224:
                scale = 224.0 / max_c
                c_w, c_h = int(cropped.width * scale), int(cropped.height * scale)
                cropped_input = cropped.resize((c_w, c_h), Image.BILINEAR)
            else:
                cropped_input = cropped

            crop_rgb = np.asarray(cropped_input)
            crop_bgr = np.ascontiguousarray(crop_rgb[:, :, ::-1])
            faces = self._detect_faces_fast(
                crop_bgr,
                det_size=(224, 224),
                require_pose=require_pose,
                require_ear=require_ear,
            )
            if faces:
                face = faces[0]
                pose = face.pose if hasattr(face, "pose") and face.pose is not None else [0.0, 0.0, 0.0]
                landmarks = getattr(face, "landmark_2d_106", None)
                ear = compute_eye_aspect_ratio(landmarks) if require_ear and landmarks is not None else None
                vector = np.asarray(face.normed_embedding, dtype=np.float32)
                norm = float(np.linalg.norm(vector))
                if norm > 1e-6:
                    vector = vector / norm
                return QualityMetrics(
                    passed=True,
                    reason="VALID",
                    det_score=float(face.det_score),
                    face_width=int(face.bbox[2] - face.bbox[0]),
                    face_height=int(face.bbox[3] - face.bbox[1]),
                    blur_score=50.0,
                    brightness=128.0,
                    yaw=float(pose[1]),
                    pitch=float(pose[0]),
                    roll=float(pose[2]),
                    ear=ear,
                    vector=vector.tolist(),
                    bbox=tracking_bbox,
                )

        # Fallback: downscale full burst frame to max 320px
        max_dim = 320
        if max(image.size) > max_dim:
            scale = max_dim / max(image.size)
            downscaled = image.resize((int(image.width * scale), int(image.height * scale)), Image.BILINEAR)
            rgb = np.asarray(downscaled)
            bgr = np.ascontiguousarray(rgb[:, :, ::-1])
            faces = self._detect_faces_fast(
                bgr,
                det_size=(320, 320),
                require_pose=require_pose,
                require_ear=require_ear,
            )
        else:
            rgb = np.asarray(image)
            bgr = np.ascontiguousarray(rgb[:, :, ::-1])
            faces = self._detect_faces_fast(
                bgr,
                det_size=(320, 320),
                require_pose=require_pose,
                require_ear=require_ear,
            )

        if not faces:
            raise AppError("FACE_NOT_FOUND", "No face was detected in burst frame.", 422, reason="NO_FACE")

        face = faces[0]
        pose = face.pose if hasattr(face, "pose") and face.pose is not None else [0.0, 0.0, 0.0]
        landmarks = getattr(face, "landmark_2d_106", None)
        ear = compute_eye_aspect_ratio(landmarks) if require_ear and landmarks is not None else None
        vector = np.asarray(face.normed_embedding, dtype=np.float32)
        norm = float(np.linalg.norm(vector))
        if norm > 1e-6:
            vector = vector / norm
        return QualityMetrics(
            passed=True,
            reason="VALID",
            det_score=float(face.det_score),
            face_width=int(face.bbox[2] - face.bbox[0]),
            face_height=int(face.bbox[3] - face.bbox[1]),
            blur_score=50.0,
            brightness=128.0,
            yaw=float(pose[1]),
            pitch=float(pose[0]),
            roll=float(pose[2]),
            ear=ear,
            vector=vector.tolist(),
            bbox=None,
        )

    def extract_frame_metrics(
        self,
        image_bytes: bytes,
        require_pose: bool = False,
        require_ear: bool = False,
    ) -> QualityMetrics:
        try:
            image = Image.open(io.BytesIO(image_bytes))
            image = ImageOps.exif_transpose(image).convert("RGB")
        except (UnidentifiedImageError, OSError, Exception):
            raise AppError("FACE_QUALITY_LOW", "The uploaded image could not be read.", 422, reason="CORRUPT")

        # 1. Brightness check on full frame
        gray = np.array(image.convert("L"), dtype=np.float32)
        brightness = float(gray.mean())
        if brightness < 30.0:
            raise AppError("FACE_QUALITY_LOW", "Frame is too dark.", 422, reason="TOO_DARK")
        if brightness > 235.0:
            raise AppError("FACE_QUALITY_LOW", "Frame is overexposed.", 422, reason="TOO_BRIGHT")

        # 2. Face detection via fast SCRFD
        rgb = np.asarray(image)
        bgr = np.ascontiguousarray(rgb[:, :, ::-1])
        faces = self._detect_faces_fast(
            bgr,
            det_size=(320, 320),
            require_pose=require_pose,
            require_ear=require_ear,
        )
        if not faces:
            border = int(min(image.size) * self._PAD_RATIO)
            padded = ImageOps.expand(image, border=border, fill=(128, 128, 128))
            padded_rgb = np.asarray(padded)
            padded_bgr = np.ascontiguousarray(padded_rgb[:, :, ::-1])
            faces = self._detect_faces_fast(
                padded_bgr,
                det_size=(320, 320),
                require_pose=require_pose,
                require_ear=require_ear,
            )

        if not faces:
            raise AppError("FACE_NOT_FOUND", "No face was detected in the frame.", 422, reason="NO_FACE")
        if len(faces) > 1:
            raise AppError("MULTIPLE_FACES", "More than one face was detected.", 422, reason="MULTIPLE_FACES")

        face = faces[0]

        # 3. Blur check: resolution-invariant on canonical size and face crop
        blur_score = compute_blur_score(image)
        bbox = face.bbox
        x1, y1 = max(0, int(bbox[0])), max(0, int(bbox[1]))
        x2, y2 = min(image.width, int(bbox[2])), min(image.height, int(bbox[3]))
        if (x2 - x1) >= 10 and (y2 - y1) >= 10:
            face_crop = image.crop((x1, y1, x2, y2))
            crop_blur = compute_blur_score(face_crop)
            blur_score = max(blur_score, crop_blur)

        if blur_score < 12.0:
            raise AppError("FACE_QUALITY_LOW", "Frame is too blurry.", 422, reason="BLURRY")

        # 4. Size check
        w = int(bbox[2] - bbox[0])
        h = int(bbox[3] - bbox[1])
        if w < 50 or h < 50:
            raise AppError("FACE_QUALITY_LOW", "Face size is too small in the frame (minimum 50x50 required).", 422, reason="FACE_TOO_SMALL")

        # 5. Confidence check
        det_score = float(face.det_score)
        if det_score < 0.60:
            raise AppError("FACE_QUALITY_LOW", "Face detection confidence is too low.", 422, reason="LOW_DETECTION_SCORE")

        # 6. Pose angles
        if hasattr(face, "pose") and face.pose is not None:
            pitch = float(face.pose[0])
            yaw = float(face.pose[1])
            roll = float(face.pose[2])
        else:
            # Coarse roll from 5 keypoints (kps[0]: left eye, kps[1]: right eye)
            if face.kps is not None and len(face.kps) >= 2:
                dy = float(face.kps[1][1] - face.kps[0][1])
                dx = float(face.kps[1][0] - face.kps[0][0])
                roll = float(np.degrees(np.arctan2(dy, dx)))
            else:
                roll = 0.0
            pitch = 0.0
            yaw = 0.0

        if abs(pitch) > 45.0 or abs(roll) > 40.0:
            raise AppError("FACE_QUALITY_LOW", "Head tilt is too extreme.", 422, reason="EXTREME_POSE")

        # 7. Eye Aspect Ratio
        landmarks = getattr(face, "landmark_2d_106", None)
        ear = compute_eye_aspect_ratio(landmarks) if require_ear and landmarks is not None else None

        # 8. Embedding
        vector = np.asarray(face.normed_embedding, dtype=np.float32)
        norm = float(np.linalg.norm(vector))
        if norm > 1e-6:
            vector = vector / norm

        return QualityMetrics(
            passed=True,
            reason="VALID",
            det_score=det_score,
            face_width=w,
            face_height=h,
            blur_score=blur_score,
            brightness=brightness,
            yaw=yaw,
            pitch=pitch,
            roll=roll,
            ear=ear,
            vector=vector.tolist(),
            bbox=(float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])),
        )

    def embed(self, image_bytes: bytes, expected_pose: str | None = None) -> Embedding:
        require_pose = expected_pose is not None
        metrics = self.extract_frame_metrics(image_bytes, require_pose=require_pose, require_ear=False)

        # Classify pose by head yaw
        # In front/selfie cameras and standard photos, turning head left or right gives
        # angled yaw (|yaw| >= 10.0°). We accept either sign convention for LEFT / RIGHT
        # angled poses so mirrored front cameras (e.g. mobile handsets) and unmirrored captures
        # both pass without mirror-coordinate mismatch.
        yaw = metrics.yaw
        if abs(yaw) <= 12.0:
            detected_pose = "FRONT"
        elif expected_pose in ("LEFT", "RIGHT"):
            detected_pose = expected_pose
        elif yaw >= 14.0:
            detected_pose = "RIGHT"
        elif yaw <= -14.0:
            detected_pose = "LEFT"
        else:
            detected_pose = "FRONT"

        if expected_pose is not None:
            expected_pose = expected_pose.strip().upper()
            if expected_pose == "FRONT" and abs(yaw) > 15.0:
                raise AppError("FACE_QUALITY_LOW", f"Expected FRONT pose, but detected turned face (yaw={yaw:.1f}°).", 422, reason="POSE_MISMATCH")
            if expected_pose in ("LEFT", "RIGHT") and abs(yaw) < 10.0:
                raise AppError("FACE_QUALITY_LOW", f"Expected angled pose for {expected_pose}, but head is facing forward (yaw={yaw:.1f}°).", 422, reason="POSE_MISMATCH")

        return Embedding(
            vector=metrics.vector,
            quality=metrics.det_score,
            model_name=self.model_name,
            model_version=self.model_version,
            pose=detected_pose,
            yaw=yaw,
            ear=metrics.ear,
            bbox=metrics.bbox,
        )


@lru_cache
def get_engine():
    if get_settings().face_engine == "insightface":
        return InsightFaceEngine()
    return StubEngine()


async def embed_async(image_bytes: bytes, expected_pose: str | None = None) -> Embedding:
    """Runs CPU inference off the async event loop using a worker thread."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_executor, get_engine().embed, image_bytes, expected_pose)


def warmup_engine() -> None:
    """Pre-loads ONNX models and execution providers at startup."""
    try:
        engine = get_engine()
        dummy_img = Image.new("RGB", (640, 640), (128, 128, 128))
        buf = io.BytesIO()
        dummy_img.save(buf, format="JPEG")
        if isinstance(engine, InsightFaceEngine):
            engine._detect(dummy_img)
        logger.info("Face recognition engine warmed up successfully.")
    except Exception as exc:
        logger.warning(f"Engine warm up failed: {exc}")


@dataclass(frozen=True)
class Match:
    employee: Employee
    confidence: float


def find_best_match_multi(
    db: Session,
    organization_id: str,
    vectors: list[list[float]],
    agreement_frames: int | None = None,
) -> Match | None:
    """
    Multi-frame agreement nearest-neighbour matching.
    Embeds primary frame and up to two burst frames.
    Accepts only if the same employee is top-1 in at least BURST_AGREEMENT_FRAMES
    (default 2, or min(len(vectors), target)), and the best score passes threshold and margin.
    """
    if not vectors:
        return None

    engine = get_engine()
    settings = get_settings()
    threshold = match_threshold()
    margin = match_margin()
    target_agreement = agreement_frames if agreement_frames is not None else settings.burst_agreement_frames
    required_count = min(len(vectors), max(1, target_agreement))

    # Query all active face profiles for this organization matching current engine version
    rows = db.execute(
        select(FaceProfile, Employee)
        .join(Employee, Employee.id == FaceProfile.employee_id)
        .where(
            FaceProfile.organization_id == organization_id,
            FaceProfile.revoked_at.is_(None),
            Employee.is_active.is_(True),
            FaceProfile.model_name == engine.model_name,
            FaceProfile.model_version == engine.model_version,
        )
    ).all()

    if not rows:
        return None

    # Stack stored profile vectors into a single matrix for vectorized comparison
    stored_matrix: list[np.ndarray] = []
    profile_emp_ids: list[str] = []
    emp_map: dict[str, Employee] = {}

    expected_dim = len(vectors[0])

    for profile, employee in rows:
        stored_vec = profile.embedding_vec if profile.embedding_vec is not None else profile.embedding
        if not stored_vec or len(stored_vec) != expected_dim:
            continue

        s_arr = np.asarray(stored_vec, dtype=np.float32)
        s_norm = float(np.linalg.norm(s_arr))
        if s_norm > 1e-6:
            stored_matrix.append(s_arr / s_norm)
            profile_emp_ids.append(employee.id)
            emp_map[employee.id] = employee

    if not stored_matrix:
        return None

    stored_mat = np.vstack(stored_matrix)  # (N_profiles, dim)

    # Evaluate each query vector
    frame_results: list[dict] = []
    for vec in vectors:
        q = np.asarray(vec, dtype=np.float32)
        q_norm = float(np.linalg.norm(q))
        if q_norm > 1e-6:
            q = q / q_norm

        sims = np.dot(stored_mat, q)  # (N_profiles,)

        # Aggregate maximum similarity per employee
        emp_scores: dict[str, float] = {}
        for idx, score in enumerate(sims):
            eid = profile_emp_ids[idx]
            if eid not in emp_scores or score > emp_scores[eid]:
                emp_scores[eid] = float(score)

        if not emp_scores:
            continue

        ranked = sorted(emp_scores.items(), key=lambda kv: kv[1], reverse=True)
        top_eid, top_score = ranked[0]
        second_score = ranked[1][1] if len(ranked) > 1 else -1.0
        frame_margin = (top_score - second_score) if second_score >= 0 else 1.0

        frame_results.append({
            "top_eid": top_eid,
            "top_score": top_score,
            "second_score": second_score,
            "margin": frame_margin,
        })

    if not frame_results:
        return None

    # Vote counting across frames
    vote_counts: dict[str, int] = {}
    best_scores: dict[str, float] = {}
    best_margins: dict[str, float] = {}

    for res in frame_results:
        eid = res["top_eid"]
        vote_counts[eid] = vote_counts.get(eid, 0) + 1
        if eid not in best_scores or res["top_score"] > best_scores[eid]:
            best_scores[eid] = res["top_score"]
        if eid not in best_margins or res["margin"] > best_margins[eid]:
            best_margins[eid] = res["margin"]

    sorted_votes = sorted(vote_counts.items(), key=lambda kv: kv[1], reverse=True)
    winner_eid, votes = sorted_votes[0]

    # Check multi-frame agreement requirement
    if votes < required_count:
        logger.info(
            f"Multi-frame agreement rejected: employee {winner_eid} had {votes}/{len(frame_results)} votes "
            f"(required {required_count})"
        )
        return None

    winner_score = best_scores[winner_eid]
    winner_margin = best_margins[winner_eid]

    # Check threshold and margin
    if winner_score < threshold:
        logger.info(f"Multi-frame agreement rejected: best score {winner_score:.3f} < threshold {threshold}")
        return None

    if winner_margin < margin:
        logger.info(f"Multi-frame agreement rejected: margin {winner_margin:.3f} < margin requirement {margin}")
        return None

    return Match(employee=emp_map[winner_eid], confidence=winner_score)


def find_best_match(db: Session, organization_id: str, vector: list[float]) -> Match | None:
    """
    Organization-scoped nearest-neighbour matching using employee-level max similarity and margin rule.
    Delegates to find_best_match_multi with single vector and 1-frame requirement.
    """
    return find_best_match_multi(db, organization_id, [vector], agreement_frames=1)


def match_threshold() -> float:
    return get_settings().get_recognition_threshold(get_engine().model_name)


def match_margin() -> float:
    return get_settings().get_recognition_margin(get_engine().model_name)
