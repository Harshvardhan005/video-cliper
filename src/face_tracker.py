"""
Face Tracker & Motion Smoother Module
Detects face positions, tracks active speakers, and applies temporal smoothing (EMA)
to generate stable pan-and-scan camera trajectories for 9:16 vertical reframing.
"""

import logging
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from typing import List, Optional, Tuple

logger = logging.getLogger(__name__)


@dataclass
class FaceBox:
    frame_idx: int
    timestamp: float
    x: int
    y: int
    w: int
    h: int
    center_x: float
    center_y: float
    confidence: float


@dataclass
class GamerFacecamRegion:
    """Represents the detected screen region for a streamer/gamer's facecam overlay."""
    x: int
    y: int
    w: int
    h: int
    face_cx: float
    face_cy: float
    face_w: int
    face_h: int
    confidence: float
    is_corner_cam: bool = True


class FaceTracker:
    """Detects faces in video frames, locates gamer facecams, and computes smooth crop trajectories."""

    def __init__(self, sample_interval: int = 4, smoothing_alpha: float = 0.15):
        self.sample_interval = sample_interval
        self.smoothing_alpha = smoothing_alpha
        self.cascade = self._load_cascade("haarcascade_frontalface_default.xml")
        self.profile_cascade = self._load_cascade("haarcascade_profileface.xml")
        self.yunet_model = os.path.abspath("models/face_detection_yunet_2023mar.onnx")

    def _load_cascade(self, xml_name: str = "haarcascade_frontalface_default.xml"):
        try:
            import cv2
            if hasattr(cv2, "CascadeClassifier") and hasattr(cv2, "data"):
                cascade_path = os.path.join(cv2.data.haarcascades, xml_name)
                if os.path.exists(cascade_path):
                    clf = cv2.CascadeClassifier(cascade_path)
                    if not clf.empty():
                        return clf
        except Exception:
            pass
        return None

    @staticmethod
    def _find_ffmpeg() -> str:
        local_bin = os.path.abspath("bin/ffmpeg.exe")
        if os.path.exists(local_bin):
            return local_bin
        return shutil.which("ffmpeg") or "ffmpeg"

    def _sample_frames(
        self,
        video_path: str,
        start_time: float,
        end_time: float,
        num_samples: int = 8,
        ffmpeg_path: Optional[str] = None
    ) -> List["cv2.Mat"]:
        """Samples frames reliably via OpenCV or FFmpeg fallback (works for MP4 and MPEG-TS)."""
        import cv2
        frames = []
        duration = max(1.0, end_time - start_time)
        timestamps = [
            start_time + (duration * (i + 0.5) / num_samples)
            for i in range(num_samples)
        ]

        # Try OpenCV first
        cap = cv2.VideoCapture(video_path)
        if cap.isOpened():
            fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
            for t in timestamps:
                cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000.0)
                ret, frame = cap.read()
                if ret and frame is not None and frame.size > 0:
                    frames.append(frame)
            cap.release()

        if len(frames) >= max(2, num_samples // 2):
            return frames

        # Fallback: FFmpeg frame extraction (handles live MPEG-TS buffers reliably)
        frames = []
        ff = ffmpeg_path or self._find_ffmpeg()
        with tempfile.TemporaryDirectory() as tmpdir:
            for idx, t in enumerate(timestamps):
                img_path = os.path.join(tmpdir, f"sample_{idx}.jpg")
                cmd = [
                    ff, "-y",
                    "-ss", f"{t:.2f}",
                    "-i", video_path,
                    "-vframes", "1",
                    "-q:v", "3",
                    img_path
                ]
                subprocess.run(cmd, capture_output=True)
                if os.path.exists(img_path) and os.path.getsize(img_path) > 1000:
                    frame = cv2.imread(img_path)
                    if frame is not None and frame.size > 0:
                        frames.append(frame)
        return frames

    def _detect_faces_in_frame(self, frame) -> List[Tuple[int, int, int, int]]:
        """Detects faces in a BGR frame using YuNet DNN (primary) or Haar cascades (fallback)."""
        import cv2
        h, w = frame.shape[:2]
        found: List[Tuple[int, int, int, int]] = []

        # 1. YuNet DNN Face Detector (fast, accurate on angled faces, glasses, caps, small facecams)
        if hasattr(cv2, "FaceDetectorYN") and os.path.exists(self.yunet_model):
            try:
                detector = cv2.FaceDetectorYN.create(
                    self.yunet_model,
                    "",
                    (w, h),
                    score_threshold=0.45,
                    nms_threshold=0.3,
                    top_k=15
                )
                _, faces = detector.detect(frame)
                if faces is not None:
                    for det in faces:
                        fx, fy, fw, fh = int(det[0]), int(det[1]), int(det[2]), int(det[3])
                        if fw > 12 and fh > 12:
                            found.append((max(0, fx), max(0, fy), fw, fh))
                if found:
                    return found
            except Exception as e:
                logger.debug(f"YuNet detection skipped: {e}")

        # 2. Fallback: Haar cascades if available
        if self.cascade is None and self.profile_cascade is None:
            return found

        scale = 0.5 if w >= 960 else 1.0
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        small = cv2.resize(gray, (0, 0), fx=scale, fy=scale) if scale != 1.0 else gray
        inv_scale = 1.0 / scale
        min_face = max(20, int(min(small.shape[:2]) * 0.04))

        if self.cascade is not None:
            faces = self.cascade.detectMultiScale(
                small,
                scaleFactor=1.1,
                minNeighbors=4,
                minSize=(min_face, min_face)
            )
            for (fx, fy, fw, fh) in faces:
                found.append((
                    int(fx * inv_scale),
                    int(fy * inv_scale),
                    int(fw * inv_scale),
                    int(fh * inv_scale)
                ))

        if not found and self.profile_cascade is not None:
            profiles = self.profile_cascade.detectMultiScale(
                small,
                scaleFactor=1.1,
                minNeighbors=4,
                minSize=(min_face, min_face)
            )
            for (fx, fy, fw, fh) in profiles:
                found.append((
                    int(fx * inv_scale),
                    int(fy * inv_scale),
                    int(fw * inv_scale),
                    int(fh * inv_scale)
                ))
            if not found:
                flipped = cv2.flip(small, 1)
                sw = small.shape[1]
                r_profiles = self.profile_cascade.detectMultiScale(
                    flipped,
                    scaleFactor=1.1,
                    minNeighbors=4,
                    minSize=(min_face, min_face)
                )
                for (fx, fy, fw, fh) in r_profiles:
                    orig_fx = sw - (fx + fw)
                    found.append((
                        int(orig_fx * inv_scale),
                        int(fy * inv_scale),
                        int(fw * inv_scale),
                        int(fh * inv_scale)
                    ))

        return found

    @staticmethod
    def _refine_webcam_box_bounds(
        frames: List,
        face_cx: float,
        face_cy: float,
        face_w: int,
        face_h: int,
        src_w: int,
        src_h: int,
        target_aspect: float = 544.0 / 384.0
    ) -> Tuple[int, int, int, int]:
        """
        Computes a tight, clean webcam crop around the gamer's face.
        Checks for true straight static OBS webcam borders well outside the face,
        or frames a balanced head-and-shoulders portrait crop clamped inside the source.
        """
        import numpy as np
        import cv2

        # Ideal balanced head-and-shoulders crop matching reference PiP (~55% head, ~14% headroom, shoulders visible)
        crop_h = int(max(face_h * 2.05, src_h * 0.21))
        crop_h = min(crop_h, int(src_h * 0.42))
        crop_w = int(round(crop_h * target_aspect))

        # Check for true straight OBS webcam box boundaries across sampled frames
        if len(frames) >= 2:
            try:
                sample_subset = frames[:min(5, len(frames))]
                gray_stack = np.stack([cv2.cvtColor(f, cv2.COLOR_BGR2GRAY) for f in sample_subset], axis=0)
                med = np.median(gray_stack, axis=0).astype(np.uint8)

                gx = np.abs(cv2.Sobel(med, cv2.CV_32F, 1, 0, ksize=3))
                gy = np.abs(cv2.Sobel(med, cv2.CV_32F, 0, 1, ksize=3))

                y1 = max(0, int(face_cy - face_h * 0.9))
                y2 = min(src_h, int(face_cy + face_h * 1.1))
                x1 = max(0, int(face_cx - face_w * 1.3))
                x2 = min(src_w, int(face_cx + face_w * 1.3))

                if y2 - y1 > face_h and x2 - x1 > face_w:
                    col_energy = gx[y1:y2, :].mean(axis=0)
                    row_energy = gy[:, x1:x2].mean(axis=1)

                    left_edge = 0 if face_cx < src_w * 0.20 else None
                    right_edge = src_w if face_cx > src_w * 0.80 else None

                    # Look outside face_w (at least 1.0*face_w away) to find true OBS box borders
                    l_s = max(0, int(face_cx - face_w * 2.8))
                    l_e = max(0, int(face_cx - face_w * 1.05))
                    if left_edge is None and l_e > l_s + 8:
                        l_idx = int(np.argmax(col_energy[l_s:l_e])) + l_s
                        if col_energy[l_idx] > 32.0:
                            left_edge = l_idx
                    elif left_edge is None:
                        pass

                    # If anchored to right screen edge, still check for inner-left OBS border
                    if face_cx > src_w * 0.78 and l_e > l_s + 8:
                        l_idx = int(np.argmax(col_energy[l_s:l_e])) + l_s
                        if col_energy[l_idx] > 32.0:
                            left_edge = l_idx

                    r_s = min(src_w, int(face_cx + face_w * 1.05))
                    r_e = min(src_w, int(face_cx + face_w * 2.8))
                    if right_edge is None and r_e > r_s + 8:
                        r_idx = int(np.argmax(col_energy[r_s:r_e])) + r_s
                        if col_energy[r_idx] > 32.0:
                            right_edge = r_idx

                    # If anchored to left screen edge, still check for inner-right OBS border
                    if face_cx < src_w * 0.22 and r_e > r_s + 8:
                        r_idx = int(np.argmax(col_energy[r_s:r_e])) + r_s
                        if col_energy[r_idx] > 32.0:
                            right_edge = r_idx

                    top_edge = 0 if face_cy < src_h * 0.20 else None
                    bot_edge = src_h if face_cy > src_h * 0.80 else None

                    t_s = max(0, int(face_cy - face_h * 1.9))
                    t_e = max(0, int(face_cy - face_h * 0.75))
                    if top_edge is None and t_e > t_s + 6:
                        t_idx = int(np.argmax(row_energy[t_s:t_e])) + t_s
                        if row_energy[t_idx] > 35.0:
                            top_edge = t_idx

                    b_s = min(src_h, int(face_cy + face_h * 0.90))
                    b_e = min(src_h, int(face_cy + face_h * 2.3))
                    if bot_edge is None and b_e > b_s + 6:
                        b_idx = int(np.argmax(row_energy[b_s:b_e])) + b_s
                        if row_energy[b_idx] > 35.0:
                            bot_edge = b_idx

                    min_crop_h = int(face_h * 1.90)
                    min_crop_w = int(face_w * 2.15)

                    if left_edge is not None and right_edge is not None:
                        box_w = right_edge - left_edge
                        if min_crop_w <= box_w <= src_w * 0.44:
                            inset = 4 if box_w > 120 else 2
                            cand_w = box_w - (inset * 2)
                            cand_h = max(min_crop_h, int(round(cand_w / target_aspect)))
                            cx_box = left_edge + inset + (cand_w / 2.0)

                            if top_edge is not None and bot_edge is not None and (bot_edge - top_edge) >= min_crop_h:
                                box_h = (bot_edge - top_edge) - (inset * 2)
                                cand_h = min(cand_h, box_h) if box_h >= min_crop_h else min_crop_h
                                cand_y = top_edge + inset + max(0, (box_h - cand_h) // 2)
                            else:
                                cand_y = int(face_cy - cand_h * 0.36)
                                if top_edge is not None:
                                    cand_y = max(cand_y, top_edge + inset)
                                if bot_edge is not None:
                                    cand_y = min(cand_y, bot_edge - inset - cand_h)

                            cand_x = int(cx_box - cand_w / 2.0)
                            cand_x = max(0, min(src_w - cand_w, cand_x))
                            cand_y = max(0, min(src_h - cand_h, cand_y))
                            cand_w = max(80, cand_w - (cand_w % 2))
                            cand_h = max(60, cand_h - (cand_h % 2))
                            cand_x -= cand_x % 2
                            cand_y -= cand_y % 2
                            return cand_x, cand_y, cand_w, cand_h
            except Exception as e:
                logger.debug(f"Webcam border refinement skipped: {e}")

        # Balanced head-and-shoulders framing around face center
        crop_x = int(face_cx - (crop_w / 2.0))
        crop_y = int(face_cy - (crop_h * 0.36))

        crop_x = max(0, min(src_w - crop_w, crop_x))
        crop_y = max(0, min(src_h - crop_h, crop_y))

        crop_w = max(80, min(src_w - crop_x, crop_w))
        crop_h = max(60, min(src_h - crop_y, crop_h))
        crop_w -= crop_w % 2
        crop_h -= crop_h % 2
        crop_x -= crop_x % 2
        crop_y -= crop_y % 2
        return crop_x, crop_y, crop_w, crop_h

    def detect_gamer_facecam(
        self,
        video_path: str,
        start_time: float,
        end_time: float,
        source_width: int,
        source_height: int,
        ffmpeg_path: Optional[str] = None,
        pip_aspect: float = 544.0 / 384.0
    ) -> Optional[GamerFacecamRegion]:
        """
        Detects a persistent gamer/streamer facecam overlay in a gameplay video.
        Prioritizes stationary faces anchored near frame edges/corners over moving in-game NPCs.
        """
        has_yunet = os.path.exists(self.yunet_model)
        if (not has_yunet and self.cascade is None and self.profile_cascade is None) or not os.path.isfile(video_path):
            return None

        try:
            frames = self._sample_frames(
                video_path=video_path,
                start_time=start_time,
                end_time=end_time,
                num_samples=8,
                ffmpeg_path=ffmpeg_path
            )
            if not frames:
                return None

            actual_h, actual_w = frames[0].shape[:2]
            src_w = source_width or actual_w
            src_h = source_height or actual_h

            # Collect all detected faces across sampled frames
            clusters: List[dict] = []
            match_radius = max(actual_w, actual_h) * 0.08

            for frame in frames:
                faces = self._detect_faces_in_frame(frame)
                for (fx, fy, fw, fh) in faces:
                    # Ignore absurdly huge or tiny detections
                    if fh < actual_h * 0.03 or fh > actual_h * 0.55:
                        continue

                    fcx = fx + (fw / 2.0)
                    fcy = fy + (fh / 2.0)

                    # Match to nearest cluster
                    matched = None
                    for c in clusters:
                        dist = ((c["cx"] - fcx) ** 2 + (c["cy"] - fcy) ** 2) ** 0.5
                        if dist <= match_radius:
                            matched = c
                            break

                    if matched is not None:
                        n = matched["count"]
                        matched["cx"] = (matched["cx"] * n + fcx) / (n + 1)
                        matched["cy"] = (matched["cy"] * n + fcy) / (n + 1)
                        matched["fw"] = (matched["fw"] * n + fw) / (n + 1)
                        matched["fh"] = (matched["fh"] * n + fh) / (n + 1)
                        matched["count"] += 1
                    else:
                        clusters.append({
                            "cx": fcx,
                            "cy": fcy,
                            "fw": float(fw),
                            "fh": float(fh),
                            "count": 1
                        })

            if not clusters:
                return None

            # Score clusters: persistence + perimeter/corner cam anchor bias
            best_cluster = None
            best_score = -1.0
            fallback_cluster = None
            fallback_score = -1.0
            for c in clusters:
                norm_x = c["cx"] / actual_w
                norm_y = c["cy"] / actual_h
                is_edge = (norm_x < 0.35 or norm_x > 0.65 or norm_y < 0.32 or norm_y > 0.68)
                persistence = c["count"] / float(len(frames))
                edge_bonus = 1.6 if is_edge else 0.75
                score = persistence * edge_bonus
                c["is_edge"] = is_edge
                c["confidence"] = min(1.0, persistence)

                if c["count"] >= 2 or len(frames) < 4:
                    if score > best_score:
                        best_score = score
                        best_cluster = c
                elif is_edge and score > fallback_score:
                    fallback_score = score
                    fallback_cluster = c

            if best_cluster is None:
                best_cluster = fallback_cluster
            if best_cluster is None:
                return None

            # Scale face coordinates back to source_width x source_height if frame resolution differed
            sx = src_w / float(actual_w)
            sy = src_h / float(actual_h)
            face_cx = best_cluster["cx"] * sx
            face_cy = best_cluster["cy"] * sy
            face_w = int(round(best_cluster["fw"] * sx))
            face_h = int(round(best_cluster["fh"] * sy))

            crop_x, crop_y, crop_w, crop_h = self._refine_webcam_box_bounds(
                frames=frames if (sx == 1.0 and sy == 1.0) else [],
                face_cx=face_cx,
                face_cy=face_cy,
                face_w=face_w,
                face_h=face_h,
                src_w=src_w,
                src_h=src_h,
                target_aspect=pip_aspect
            )

            region = GamerFacecamRegion(
                x=crop_x,
                y=crop_y,
                w=crop_w,
                h=crop_h,
                face_cx=face_cx,
                face_cy=face_cy,
                face_w=face_w,
                face_h=face_h,
                confidence=best_cluster["confidence"],
                is_corner_cam=best_cluster["is_edge"]
            )
            logger.info(
                f"Detected gamer facecam region: crop=({region.w}x{region.h} @ {region.x},{region.y}), "
                f"confidence={region.confidence:.2f}, corner={region.is_corner_cam}"
            )
            return region

        except Exception as e:
            logger.warning(f"Gamer facecam detection error: {e}")
            return None

    def track_video_crop_center(
        self,
        video_path: str,
        start_time: float,
        end_time: float,
        source_width: int,
        source_height: int,
        crop_width: int
    ) -> List[Tuple[float, int]]:
        """
        Samples video frames within [start_time, end_time], detects faces,
        and returns a smoothed trajectory of crop X-coordinates over time [(time, crop_x), ...].
        """
        default_x = int((source_width - crop_width) / 2)
        has_yunet = os.path.exists(self.yunet_model)
        if (not has_yunet and self.cascade is None) or not os.path.isfile(video_path):
            return [(start_time, default_x), (end_time, default_x)]

        try:
            import cv2
            cap = cv2.VideoCapture(video_path)
            if not cap.isOpened():
                return [(start_time, default_x), (end_time, default_x)]

            fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
            start_frame = int(start_time * fps)
            end_frame = int(end_time * fps)

            cap.set(cv2.CAP_PROP_POS_FRAMES, start_frame)

            raw_positions: List[Tuple[float, float]] = []
            current_frame = start_frame
            smoothed_x = float(source_width / 2.0)

            while current_frame <= end_frame:
                ret, frame = cap.read()
                if not ret:
                    break

                if (current_frame - start_frame) % self.sample_interval == 0:
                    t = current_frame / fps
                    faces = self._detect_faces_in_frame(frame)

                    if len(faces) > 0:
                        best_face = max(faces, key=lambda f: f[2] * f[3])
                        bx, by, bw, bh = best_face
                        face_center_x = bx + (bw / 2.0)
                        raw_positions.append((t, face_center_x))
                    else:
                        raw_positions.append((t, smoothed_x))

                current_frame += 1

            cap.release()

            if not raw_positions:
                return [(start_time, default_x), (end_time, default_x)]

            smoothed_trajectory: List[Tuple[float, int]] = []
            cur_smooth = raw_positions[0][1]

            for t, raw_x in raw_positions:
                cur_smooth = (self.smoothing_alpha * raw_x) + ((1.0 - self.smoothing_alpha) * cur_smooth)
                crop_x = int(cur_smooth - (crop_width / 2.0))
                crop_x = max(0, min(source_width - crop_width, crop_x))
                smoothed_trajectory.append((t, crop_x))

            return smoothed_trajectory

        except Exception as e:
            logger.warning(f"Face tracking error: {e}. Using center crop.")
            return [(start_time, default_x), (end_time, default_x)]
