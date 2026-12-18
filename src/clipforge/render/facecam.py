"""Facecam detection: where the streamer's webcam sits, and how each game clip is laid out (render.layout).

**Per clip (the render path, 2026-12-18).** A stream can change layout several times (a corner facecam while chatting,
an IRL segment with no overlay, gameplay with the facecam in another corner, a minute on full-screen camera), so one
box per source is the wrong model. `clip_facecam` samples `CLIP_SAMPLE_FRAMES` whole frames inside the clip and
`decide_clip_facecam` (pure apart from the presence callback) returns:
1. **camera_shot** — a confident, changing large face (median height >= `CAMSHOT_FACE_H_FRAC` of the frame, median
   score >= `CAMSHOT_MIN_SCORE`, `face_variation` >= `MIN_FACE_VARIATION`) in at least `MIN_HIT_RATIO` of the frames
   of a still scene (`scene_change` < `SCENE_CHANGE_MOVING`): the streamer on camera full-screen. A face-like photo or
   decoration in his room must not pass for a facecam then, so no overlay is looked for. The clip gets a vertical crop
   that follows his face (`camera_shot_detector` feeds the talk planner). A static false positive (a curtain, a poster)
   fails the score and movement tests.
2. **overlay** — a group of faces at one spot in at least `MIN_HIT_RATIO` of the frames whose median height is under
   `FACECAM_MAX_FACE_H_FRAC` of the frame and whose face region changes; at most `MAX_OVERLAY_TRIES` groups are checked
   with `face_presence` (2 fps crops of the padded box). The first that passes is the clip's facecam box (stacked). In
   a changing scene (gameplay, a broadcast) it wins over a big face, which is then the content (a cutscene close-up,
   a presenter on stage); that big face gives a camera shot only when no facecam passes.
3. **none** — with a short reason (it ends up in the render-failure alert).

**Per source (vision keyframe check only, best effort).** Sample `SAMPLE_FRAMES` frames inside the source's clip
windows and `pick_facecam`: classify each sample (`classify_frame`: a face at least `FULLCAM_FACE_H_FRAC` of the frame
height = full-screen camera), cluster the small faces of gameplay samples by centre, keep the most frequent group under
`FACECAM_MAX_FACE_H_FRAC` that is in `MIN_HIT_RATIO` of them and changes over time. Stored on `sources.facecam_json`
per `DETECTOR_VERSION`.

Small faces are found on overlapping tiles: BlazeFace short-range (the bundled MediaPipe model) scales its input to
128x128, so a facecam face of ~100 px in a 1080p frame would vanish on the whole frame; on a tile of `TILE_FRAC` x the
frame height it stays large enough. Boxes are mapped back to the frame and de-duplicated (NMS). Facecam box = the
median face padded to the 1080x640 panel aspect (`pad_face`), kept inside the frame.

A campaign can skip detection with a manual `facecam_box` (percent of the source frame; `pct_to_px`).
Frames come from ffmpeg (raw RGB on stdout); the readers are injectable so the logic is tested without media.
"""

from __future__ import annotations

import logging
import math
import statistics
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from clipforge.render.layout import STACKED_MIN_FACE_RATIO
from clipforge.render.reframe import FaceBox
from clipforge.render.shots import Shot
from clipforge.schemas import FacecamBoxPct, PxBox

log = logging.getLogger(__name__)

DETECTOR_VERSION = "facecam-v3"  # stored with each result; a new version re-detects (older results are ignored)
SAMPLE_FRAMES = 40
SKIP_EDGE_FRAC = 0.05
TILE_FRAC = 0.4  # tile side as a fraction of the frame height (432 px on 1080p), 50 % overlap
MIN_SCORE = 0.5
FULLCAM_FACE_H_FRAC = 0.25  # a face this tall (of the frame height) = full-screen camera shot
MAX_FACE_H_FRAC = FULLCAM_FACE_H_FRAC  # facecam faces are smaller than that
CLUSTER_TOL_FRAC = 0.04  # of the frame width, between face centres
MIN_HIT_RATIO = 0.6  # of the gameplay samples
MIN_HITS = 3
MIN_GAMEPLAY_FRAMES = 8
# Grey levels: mean per-pixel std of the brightness-normalised face region over frames. Measured 2026-12-17 on real
# streamer footage with `face_presence`: a still photo of the face encoded as video 0.4-0.9 (x264 crf 23-30); a live
# streamer talking calmly 5.7-5.9 (two moments the old 6.0 wrongly refused); live reactions 14-33. 2.5 keeps ~3x
# margin over a picture and stays well under the calmest live face.
MIN_FACE_VARIATION = 2.5
VARIATION_SIZE = 32
WORK_SCALE = 0.5  # grey frames kept for the variation check are half size
CLIP_SCENE_FRAMES = 8
STACKED_MAX_FULLCAM_RATIO = 0.5
NMS_IOU = 0.3
PANEL_ASPECT = 1080 / 640  # the stacked layout's facecam panel
FACE_TO_BOX_H = 2.4  # facecam box height = 2.4 x face height
FACE_CENTRE_Y = 0.45  # face centre sits 45 % down the box
PRESENCE_FPS = 2.0
PRESENCE_MIN_FACE_H = 0.12  # a face in the facecam crop is at least 12 % of its height
# Per clip (2026-12-18, measured on 4 streams of one streamer, 1080p): facecam overlay faces 97-156 px tall (at most
# 14.5 % of the frame height); the streamer on full-screen camera 175-304 px (16 % and up). A group's MEDIAN height is
# compared, so a streamer leaning into the webcam for a few frames does not split the facecam group.
CLIP_SAMPLE_FRAMES = 12
MIN_CLIP_FRAMES = 6  # fewer readable frames than this: no decision (one frame would weigh 17 %)
FACECAM_MAX_FACE_H_FRAC = 0.15
CAMSHOT_FACE_H_FRAC = 0.15
CAMSHOT_CLUSTER_TOL_FRAC = 0.10  # of the frame width: a person on camera moves more than a webcam face in a corner
CAMSHOT_MIN_SCORE = 0.75  # median detector score; the streamer on camera scored 0.95, a curtain false positive 0.59
MAX_OVERLAY_TRIES = 2  # each presence check decodes the clip once
# Median mean-absolute grey difference between consecutive samples (160x90 grey, 0-255), measured 2026-12-18 on real
# windows: the streamer on full-screen camera 9.2-11.4; gameplay 23-39; a broadcast with a facecam 25.5.
SCENE_CHANGE_MOVING = 18.0
GRAB_TIMEOUT_S = 120
MAX_GRAB_FAILURES = 3

ImageDetector = Callable[[Any], Sequence[FaceBox]]  # RGB HxWx3 uint8 array -> faces in its pixels
FrameGrabber = Callable[[Path, float, int, int], Any]  # (video, t, w, h) -> RGB array or None
CropGrabber = Callable[[Path, PxBox, float, float], list[Any]]  # (video, box, start, end) -> RGB crops
Window = tuple[float, float]  # (start_s, end_s) of a clip window in the source


@dataclass(frozen=True)
class FrameSample:
    """One sampled frame: its time, scene kind, every face found (frame px), and a grey copy at `scale`."""

    t: float
    kind: Literal["gameplay", "fullcam"]
    faces: tuple[FaceBox, ...]
    gray: Any = None  # HxW uint8 at `scale` of the frame, for the variation check
    scale: float = WORK_SCALE


@dataclass(frozen=True)
class FacecamDetection:
    """Result of `detect_facecam` for one source (stored as JSON on `sources.facecam_json`)."""

    status: Literal["found", "none"]
    src_w: int
    src_h: int
    hits: int
    samples: int
    box: PxBox | None = None  # facecam box (source px), the part drawn in the stacked layout's top panel
    face: PxBox | None = None  # median face box (source px)
    version: str = DETECTOR_VERSION
    gameplay: int = 0  # samples classified as gameplay (the only ones that count)
    fullcam: int = 0  # samples classified as full-screen camera
    variation: float | None = None  # face_variation of the winning cluster
    reason: str = ""
    debug_t: float | None = None  # a representative sample time (a hit, else a gameplay sample)

    def to_json(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "src_w": self.src_w,
            "src_h": self.src_h,
            "hits": self.hits,
            "samples": self.samples,
            "box": self.box.model_dump() if self.box else None,
            "face": self.face.model_dump() if self.face else None,
            "version": self.version,
            "gameplay": self.gameplay,
            "fullcam": self.fullcam,
            "variation": self.variation,
            "reason": self.reason,
            "debug_t": self.debug_t,
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> FacecamDetection:
        return cls(
            status="found" if data.get("status") == "found" else "none",
            src_w=int(data.get("src_w", 0)),
            src_h=int(data.get("src_h", 0)),
            hits=int(data.get("hits", 0)),
            samples=int(data.get("samples", 0)),
            box=PxBox.model_validate(data["box"]) if data.get("box") else None,
            face=PxBox.model_validate(data["face"]) if data.get("face") else None,
            version=str(data.get("version", "")),
            gameplay=int(data.get("gameplay", 0)),
            fullcam=int(data.get("fullcam", 0)),
            variation=float(data["variation"]) if data.get("variation") is not None else None,
            reason=str(data.get("reason", "")),
            debug_t=float(data["debug_t"]) if data.get("debug_t") is not None else None,
        )

    def summary(self) -> str:
        scenes = f"{self.gameplay} gameplay / {self.fullcam} full-screen camera of {self.samples} sampled frames"
        var = f", variation {self.variation:.1f}" if self.variation is not None else ""
        if self.status != "found" or self.box is None:
            why = f": {self.reason}" if self.reason else ""
            return f"no facecam found{why} ({scenes}{var})"
        b = self.box
        return (
            f"facecam x {b.x}, y {b.y}, {b.w}x{b.h} px of {self.src_w}x{self.src_h} "
            f"(face in {self.hits} of {self.gameplay} gameplay frames; {scenes}{var})"
        )


@dataclass(frozen=True)
class FacecamSpec:
    """The facecam a render uses: a detected box (source px) or the campaign's manual box (percent)."""

    origin: Literal["detected", "campaign"]
    box: PxBox | None = None
    box_pct: FacecamBoxPct | None = None

    def resolve(self, src_w: int, src_h: int) -> PxBox:
        if self.box_pct is not None:
            return pct_to_px(self.box_pct, src_w, src_h)
        if self.box is None:
            raise ValueError("facecam spec has no box")
        return clamp_box(self.box, src_w, src_h)


@dataclass(frozen=True)
class Presence:
    """How often a face shows in the facecam box over a clip; `face` = its median box in crop pixels."""

    ratio: float
    samples: int
    face: PxBox | None = None
    problem: str = ""
    variation: float | None = None  # face_variation of the face in the crops (None = not measured)
    fullcam_ratio: float = 0.0  # share of the clip's whole frames that are full-screen camera shots


# --------------------------------------------------------------------------------------------------
# Pure geometry
# --------------------------------------------------------------------------------------------------


def _even(n: float) -> int:
    return max(2, int(n // 2) * 2)


def clamp_box(box: PxBox, src_w: int, src_h: int) -> PxBox:
    """Even-sized box shifted (never grown) to lie inside the frame."""
    w = min(_even(box.w), src_w - src_w % 2)
    h = min(_even(box.h), src_h - src_h % 2)
    x = min(max(0, box.x), src_w - w)
    y = min(max(0, box.y), src_h - h)
    return PxBox(x=x, y=y, w=w, h=h)


def fit_aspect(box: PxBox, aspect: float = PANEL_ASPECT) -> PxBox:
    """The largest box of `aspect` (w/h) centred inside `box`, even-sized."""
    if box.w / box.h > aspect:
        h = _even(box.h)
        w = min(_even(h * aspect), _even(box.w))
    else:
        w = _even(box.w)
        h = min(_even(w / aspect), _even(box.h))
    return PxBox(x=box.x + (box.w - w) // 2, y=box.y + (box.h - h) // 2, w=w, h=h)


def pct_to_px(pct: FacecamBoxPct, src_w: int, src_h: int) -> PxBox:
    """A campaign's manual facecam box in source pixels, trimmed to the panel aspect around its centre."""
    raw = PxBox(
        x=max(0, round(pct.x_pct / 100 * src_w)),
        y=max(0, round(pct.y_pct / 100 * src_h)),
        w=max(2, round(pct.w_pct / 100 * src_w)),
        h=max(2, round(pct.h_pct / 100 * src_h)),
    )
    return clamp_box(fit_aspect(clamp_box(raw, src_w, src_h)), src_w, src_h)


def pad_face(face: PxBox, src_w: int, src_h: int) -> PxBox:
    """Facecam box around a face: panel aspect, `FACE_TO_BOX_H` x the face height, face centre `FACE_CENTRE_Y` down,
    shrunk to fit the frame if needed and shifted inside it."""
    h = face.h * FACE_TO_BOX_H
    w = h * PANEL_ASPECT
    if w > src_w:
        w, h = src_w, src_w / PANEL_ASPECT
    if h > src_h:
        h, w = src_h, src_h * PANEL_ASPECT
    w_i, h_i = _even(w), _even(h)
    cx, cy = face.x + face.w / 2, face.y + face.h / 2
    x = round(cx - w_i / 2)
    y = round(cy - FACE_CENTRE_Y * h_i)
    return clamp_box(PxBox(x=max(0, x), y=max(0, y), w=w_i, h=h_i), src_w, src_h)


def tiles(src_w: int, src_h: int) -> list[tuple[int, int, int]]:
    """(x, y, side) of overlapping square tiles covering the frame."""
    side = max(64, min(src_w, src_h, round(src_h * TILE_FRAC)))
    stride = max(1, side // 2)

    def starts(length: int) -> list[int]:
        out = list(range(0, max(1, length - side + 1), stride))
        if out[-1] + side < length:
            out.append(length - side)
        return out

    return [(x, y, side) for y in starts(src_h) for x in starts(src_w)]


def _iou(a: FaceBox, b: FaceBox) -> float:
    x0, y0 = max(a.x, b.x), max(a.y, b.y)
    x1, y1 = min(a.x + a.w, b.x + b.w), min(a.y + a.h, b.y + b.h)
    inter = max(0.0, x1 - x0) * max(0.0, y1 - y0)
    union = a.area + b.area - inter
    return inter / union if union > 0 else 0.0


def nms(boxes: Sequence[FaceBox], iou: float = NMS_IOU) -> list[FaceBox]:
    kept: list[FaceBox] = []
    for box in sorted(boxes, key=lambda b: b.score, reverse=True):
        if all(_iou(box, k) <= iou for k in kept):
            kept.append(box)
    return kept


def classify_frame(faces: Sequence[FaceBox], src_h: int) -> Literal["gameplay", "fullcam"]:
    """Pure: "fullcam" when a confident face is at least FULLCAM_FACE_H_FRAC of the frame height."""
    big = [f for f in faces if f.score >= MIN_SCORE and f.h >= FULLCAM_FACE_H_FRAC * src_h]
    return "fullcam" if big else "gameplay"


def face_variation(crops: Sequence[Any]) -> float | None:
    """Pure (numpy): how much a face region changes over frames. Each grey crop is resized to VARIATION_SIZE²,
    its mean brightness removed, and the per-pixel standard deviation across crops averaged. A real face (pose,
    expression, mouth) scores well above MIN_FACE_VARIATION; a printed face scores ~0 plus compression noise.
    None with fewer than 2 crops."""
    import cv2
    import numpy as np

    norm = []
    for c in crops:
        if c is None or c.size == 0:
            continue
        g = c if c.ndim == 2 else cv2.cvtColor(np.ascontiguousarray(c), cv2.COLOR_RGB2GRAY)
        r = cv2.resize(g, (VARIATION_SIZE, VARIATION_SIZE), interpolation=cv2.INTER_AREA).astype(np.float32)
        norm.append(r - r.mean())
    if len(norm) < 2:
        return None
    return float(np.stack(norm).std(axis=0).mean())


def _crop_gray(sample: FrameSample, box: PxBox) -> Any:
    if sample.gray is None:
        return None
    k = sample.scale
    x0, y0 = int(box.x * k), int(box.y * k)
    x1, y1 = max(x0 + 1, int((box.x + box.w) * k)), max(y0 + 1, int((box.y + box.h) * k))
    return sample.gray[y0:y1, x0:x1]


@dataclass(frozen=True)
class FaceCluster:
    """Faces at one spot across sampled frames: sample index -> the best face of this group in that frame."""

    members: dict[int, FaceBox]
    order: int  # creation order (ties go to the group seen first)

    @property
    def hits(self) -> int:
        return len(self.members)

    def box(self) -> PxBox:
        """Per-coordinate median of the faces (source px)."""
        faces = list(self.members.values())
        return PxBox(
            x=max(0, round(statistics.median(f.x for f in faces))),
            y=max(0, round(statistics.median(f.y for f in faces))),
            w=max(1, round(statistics.median(f.w for f in faces))),
            h=max(1, round(statistics.median(f.h for f in faces))),
        )

    def score(self) -> float:
        return float(statistics.median(f.score for f in self.members.values()))


def cluster_faces(samples: Sequence[FrameSample], tol_px: float, keep: Callable[[FaceBox], bool]) -> list[FaceCluster]:
    """Pure: group the kept faces of `samples` by centre (within `tol_px` of a group's median centre), in creation
    order. A frame counts once per group (its best-scoring face there)."""
    groups: list[dict[int, FaceBox]] = []
    for i, smp in enumerate(samples):
        for f in smp.faces:
            if f.w <= 0 or f.h <= 0 or not keep(f):
                continue
            cx, cy = f.x + f.w / 2, f.y + f.h / 2
            for group in groups:
                mx = statistics.median(c.x + c.w / 2 for c in group.values())
                my = statistics.median(c.y + c.h / 2 for c in group.values())
                if abs(cx - mx) <= tol_px and abs(cy - my) <= tol_px:
                    if i not in group or group[i].score < f.score:
                        group[i] = f
                    break
            else:
                groups.append({i: f})
    return [FaceCluster(members=g, order=k) for k, g in enumerate(groups)]


def cluster_variation(samples: Sequence[FrameSample], cluster: FaceCluster) -> float | None:
    """`face_variation` of the group's median face region over the frames it was found in."""
    face = cluster.box()
    return face_variation([_crop_gray(samples[i], face) for i in sorted(cluster.members)])


def pick_facecam(samples: Sequence[FrameSample], src_w: int, src_h: int) -> FacecamDetection:
    """Pure: the facecam among sampled frames, or status "none" with the reason (see module docstring)."""
    n = len(samples)
    gameplay = [s for s in samples if s.kind == "gameplay"]
    fullcam = n - len(gameplay)
    base = {"src_w": src_w, "src_h": src_h, "samples": n, "gameplay": len(gameplay), "fullcam": fullcam}
    first_t = gameplay[0].t if gameplay else (samples[0].t if samples else None)
    if len(gameplay) < MIN_GAMEPLAY_FRAMES:
        return FacecamDetection(
            status="none", hits=0, debug_t=first_t, **base,
            reason=f"only {len(gameplay)} gameplay frames (full-screen camera in {fullcam}), "
            f"needs {MIN_GAMEPLAY_FRAMES}",
        )  # fmt: skip
    groups = cluster_faces(
        gameplay, CLUSTER_TOL_FRAC * src_w, lambda f: f.score >= MIN_SCORE and f.h < MAX_FACE_H_FRAC * src_h
    )
    # camera-sized steady faces (the streamer on camera, a big false positive) are not facecams
    small = [g for g in groups if g.box().h < FACECAM_MAX_FACE_H_FRAC * src_h]
    best = max(small, key=lambda g: g.hits, default=None)
    hits = best.hits if best is not None else 0
    need = max(MIN_HITS, math.ceil(MIN_HIT_RATIO * len(gameplay)))
    if best is None or hits < need:
        return FacecamDetection(
            status="none", hits=hits, debug_t=first_t, **base,
            reason=f"no face in the same place in {MIN_HIT_RATIO:.0%} of gameplay frames (best: {hits})",
        )  # fmt: skip
    face = best.box()
    hit_t = gameplay[min(best.members)].t
    variation = cluster_variation(gameplay, best)
    if variation is None or variation < MIN_FACE_VARIATION:
        shown = "unmeasured" if variation is None else f"{variation:.1f}"
        return FacecamDetection(
            status="none", hits=hits, face=face, variation=variation, debug_t=hit_t, **base,
            reason=f"the face never changes (variation {shown} < {MIN_FACE_VARIATION:g}): a picture, not a person",
        )  # fmt: skip
    return FacecamDetection(
        status="found", hits=hits, box=pad_face(face, src_w, src_h), face=face, variation=variation, debug_t=hit_t,
        **base,
    )  # fmt: skip


def presence_from_faces(
    frames: Sequence[Sequence[FaceBox]], crop_w: int, crop_h: int, crops: Sequence[Any] | None = None
) -> Presence:
    """Pure: share of facecam crops with a real face (score, size), the median face box (crop pixels) and, given the
    crops themselves, how much that face region varies (`face_variation`)."""
    found: list[FaceBox] = []
    hit_idx: list[int] = []
    for i, faces in enumerate(frames):
        good = [f for f in faces if f.score >= MIN_SCORE and f.h >= PRESENCE_MIN_FACE_H * crop_h]
        if good:
            found.append(max(good, key=lambda f: f.area))
            hit_idx.append(i)
    if not frames:
        return Presence(ratio=0.0, samples=0, problem="no frames read from the facecam box")
    face = None
    if found:
        x0 = max(0.0, statistics.median(f.x for f in found))
        y0 = max(0.0, statistics.median(f.y for f in found))
        face = PxBox(
            x=round(x0),
            y=round(y0),
            w=max(1, min(round(statistics.median(f.w for f in found)), crop_w - round(x0))),
            h=max(1, min(round(statistics.median(f.h for f in found)), crop_h - round(y0))),
        )
    variation = None
    if face is not None and crops is not None:
        variation = face_variation(
            [crops[i][face.y : face.y + face.h, face.x : face.x + face.w] for i in hit_idx if i < len(crops)]
        )
    return Presence(ratio=len(found) / len(frames), samples=len(frames), face=face, variation=variation)


def scene_change(samples: Sequence[FrameSample]) -> float | None:
    """Pure: how much the whole picture changes between consecutive samples (median mean-absolute grey difference at
    160x90). Low for a camera pointed at a room, high for gameplay or a broadcast. None with fewer than 2 frames."""
    import cv2
    import numpy as np

    grays = [
        cv2.resize(s.gray, (160, 90), interpolation=cv2.INTER_AREA).astype(np.float32)
        for s in samples
        if s.gray is not None
    ]
    if len(grays) < 2:
        return None
    return float(statistics.median(float(np.abs(a - b).mean()) for a, b in zip(grays, grays[1:], strict=False)))


def presence_problem(p: Presence) -> str | None:
    """Pure: why a facecam box cannot be used for a stacked clip, or None when it can (a face in enough of the clip's
    crops, the clip not mostly a full-screen camera shot, the face changing over time)."""
    if p.face is None or p.ratio < STACKED_MIN_FACE_RATIO:
        detail = f" ({p.problem})" if p.problem else ""
        return (
            f"a face is in the facecam box in {p.ratio:.0%} of {p.samples} sampled frames, "
            f"needs {STACKED_MIN_FACE_RATIO:.0%}{detail}"
        )
    if p.fullcam_ratio > STACKED_MAX_FULLCAM_RATIO:
        return f"the clip is a full-screen camera shot in {p.fullcam_ratio:.0%} of its frames"
    if p.variation is None:
        return "the facecam face could not be checked for movement"
    if p.variation < MIN_FACE_VARIATION:
        return f"the face in the facecam box never changes (variation {p.variation:.1f}): a picture, not a person"
    return None


# --------------------------------------------------------------------------------------------------
# Per-clip decision (render path)
# --------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ClusterInfo:
    """One face group seen in a clip, for the debug command and the failure reason."""

    kind: Literal["camera", "overlay"]
    face: PxBox
    hits: int
    score: float
    variation: float | None
    verdict: str


@dataclass(frozen=True)
class ClipFacecamDecision:
    """How a game clip is laid out from its own frames (see module docstring)."""

    kind: Literal["overlay", "camera_shot", "none"]
    frames: int  # frames read
    requested: int
    src_h: int = 0
    box: PxBox | None = None  # overlay: the facecam box (source px)
    face: PxBox | None = None  # overlay / camera shot: the median face (source px)
    presence: Presence | None = None  # overlay: the presence check that passed
    members: tuple[tuple[float, FaceBox], ...] = ()  # camera shot: (sample time, the streamer's face)
    sample_times: tuple[float, ...] = ()  # every frame read (source seconds)
    camera_share: float = 0.0  # share of frames with the live large face
    scene_change: float | None = None  # `scene_change` of the sampled frames
    variation: float | None = None
    hits: int = 0
    clusters: tuple[ClusterInfo, ...] = ()
    reason: str = ""
    debug_t: float | None = None

    @property
    def camera_face_h(self) -> float | None:
        """The camera face's height as a share of the frame height (camera shots)."""
        if self.kind != "camera_shot" or self.face is None or not self.src_h:
            return None
        return self.face.h / self.src_h

    def summary(self) -> str:
        var = f", variation {self.variation:.1f}" if self.variation is not None else ""
        if self.kind == "overlay" and self.box is not None:
            b = self.box
            ratio = f", face in {self.presence.ratio:.0%} of the crops" if self.presence is not None else ""
            return (
                f"facecam at x {b.x}, y {b.y}, {b.w}x{b.h} px (face in {self.hits} of {self.frames} frames{ratio}{var})"
            )
        if self.kind == "camera_shot" and self.camera_face_h is not None:
            return (
                f"full-screen camera shot -> face crop (face {self.camera_face_h:.0%} of the frame height in "
                f"{self.hits} of {self.frames} frames{var})"
            )
        return self.reason


def decide_clip_facecam(
    samples: Sequence[FrameSample],
    src_w: int,
    src_h: int,
    presence: Callable[[PxBox], Presence],
    *,
    requested: int = CLIP_SAMPLE_FRAMES,
) -> ClipFacecamDecision:
    """Pure apart from `presence` (the 2 fps crop check of a facecam box over the clip): camera shot, overlay facecam
    or none, from the clip's own sampled frames (module docstring)."""
    n = len(samples)
    times = tuple(smp.t for smp in samples)
    base: dict[str, Any] = {"frames": n, "requested": requested, "src_h": src_h, "sample_times": times}
    if n < MIN_CLIP_FRAMES:
        return ClipFacecamDecision(kind="none", reason=f"read only {n} of {requested} frames of the clip", **base)
    need = max(MIN_HITS, math.ceil(MIN_HIT_RATIO * n))
    infos: list[ClusterInfo] = []

    def order(g: FaceCluster) -> tuple[int, float, int]:
        return (-g.hits, -g.score(), g.order)

    # 1. Large faces: a confident, changing one in most frames of a still scene is the streamer on camera.
    big = cluster_faces(
        samples, CAMSHOT_CLUSTER_TOL_FRAC * src_w, lambda f: f.score >= MIN_SCORE and f.h >= CAMSHOT_FACE_H_FRAC * src_h
    )
    camera: tuple[FaceCluster, float] | None = None
    for g in sorted(big, key=order):
        v = cluster_variation(samples, g)
        if g.score() < CAMSHOT_MIN_SCORE:
            verdict = f"score {g.score():.2f} under {CAMSHOT_MIN_SCORE:g}"
        elif v is None or v < MIN_FACE_VARIATION:
            verdict = "static (not a person)"
        else:
            verdict = "live"
            camera = camera or (g, v)
        infos.append(ClusterInfo("camera", g.box(), g.hits, round(g.score(), 2), v, verdict))
    camera_share = camera[0].hits / n if camera is not None else 0.0
    change = scene_change(samples)
    base["scene_change"] = None if change is None else round(change, 1)

    def camera_shot() -> ClipFacecamDecision:
        assert camera is not None
        g, v = camera
        members = tuple((samples[i].t, f) for i, f in sorted(g.members.items()))
        return ClipFacecamDecision(
            kind="camera_shot", face=g.box(), members=members, camera_share=camera_share, variation=v, hits=g.hits,
            clusters=tuple(infos), debug_t=members[0][0], **base,
        )  # fmt: skip

    still = change is not None and change < SCENE_CHANGE_MOVING
    if camera is not None and camera[0].hits >= need and still:
        return camera_shot()  # the streamer on camera in his room: face-like things there are not a facecam

    # 2. Facecam overlay: small faces at one spot, checked over the clip's own 2 fps crops. In a changing scene it wins
    # over a big face, which is then the content (a cutscene close-up, a presenter on stage).
    small = cluster_faces(
        samples, CLUSTER_TOL_FRAC * src_w, lambda f: f.score >= MIN_SCORE and f.h < MAX_FACE_H_FRAC * src_h
    )
    tried: list[str] = []
    static = runs = 0
    best_small = max((g.hits for g in small), default=0)
    for g in sorted(small, key=order):
        face = g.box()
        if g.hits < need or face.h >= FACECAM_MAX_FACE_H_FRAC * src_h:
            continue
        v = cluster_variation(samples, g)
        cx, cy = face.x + face.w // 2, face.y + face.h // 2
        if v is None or v < MIN_FACE_VARIATION:
            static += 1
            infos.append(ClusterInfo("overlay", face, g.hits, round(g.score(), 2), v, "static (not a person)"))
            continue
        if runs >= MAX_OVERLAY_TRIES:
            infos.append(ClusterInfo("overlay", face, g.hits, round(g.score(), 2), v, "not tried"))
            continue
        runs += 1
        box = pad_face(face, src_w, src_h)
        p = presence(box)
        problem = presence_problem(p)
        if problem is None:
            infos.append(ClusterInfo("overlay", face, g.hits, round(g.score(), 2), v, "facecam"))
            return ClipFacecamDecision(
                kind="overlay", box=box, face=face, presence=p, camera_share=camera_share, variation=p.variation,
                hits=g.hits, clusters=tuple(infos), debug_t=samples[min(g.members)].t, **base,
            )  # fmt: skip
        infos.append(ClusterInfo("overlay", face, g.hits, round(g.score(), 2), v, problem))
        tried.append(f"({cx},{cy}) {g.hits}/{n}: {problem}")

    # 3. No facecam: the large live face is the streamer on camera (a moving camera, IRL).
    if camera is not None and camera[0].hits >= need:
        return camera_shot()
    parts = [f"no live facecam in {need} of {n} frames (best spot {best_small}/{n})"]
    if camera is not None:
        parts.append(f"streamer on camera in {camera[0].hits}/{n}, needs {need}")
    if static:
        parts.append(f"{static} static face spot(s) ignored")
    parts += tried
    reason = "; ".join(parts)
    if len(reason) > 220:
        reason = reason[:217] + "..."
    return ClipFacecamDecision(
        kind="none", camera_share=camera_share, clusters=tuple(infos), reason=reason,
        debug_t=samples[0].t if samples else None, **base,
    )  # fmt: skip


def camera_shot_detector(decision: ClipFacecamDecision) -> Callable[[Shot], list[list[FaceBox]]]:
    """A `reframe.Detector` for a camera-shot clip built from the faces the decision already found: per shot, one
    frame per sample time inside it (the streamer's face, or none when he was not seen). A shot too short to hold a
    sample gets the median face. No extra I/O, and the stock whole-frame detector (which misses a face this size and
    would pick up a false positive) is not used."""
    seen = dict(decision.members)
    median = decision.face

    def detect(shot: Shot) -> list[list[FaceBox]]:
        frames = [[seen[t]] if t in seen else [] for t in decision.sample_times if shot.start_s <= t < shot.end_s]
        if not frames and median is not None:
            frames = [[FaceBox(x=median.x, y=median.y, w=median.w, h=median.h, score=1.0)]]
        return frames

    return detect


def sample_times_in_windows(windows: Sequence[Window], n: int = SAMPLE_FRAMES) -> list[float]:
    """n times inside the clip windows, spread in proportion to their lengths (overlaps merged). [] without windows."""
    merged: list[list[float]] = []
    for a, b in sorted((float(a), float(b)) for a, b in windows if b > a):
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    total = sum(b - a for a, b in merged)
    if total <= 0:
        return []
    out: list[float] = []
    for k in range(n):
        pos = total * (k + 0.5) / n
        for a, b in merged:
            if pos <= b - a:
                out.append(round(a + pos, 3))
                break
            pos -= b - a
    return out


def sample_times(duration_s: float, n: int = SAMPLE_FRAMES) -> list[float]:
    lo, hi = duration_s * SKIP_EDGE_FRAC, duration_s * (1 - SKIP_EDGE_FRAC)
    if n <= 1 or hi <= lo:
        return [duration_s / 2]
    return [round(lo + (hi - lo) * i / (n - 1), 3) for i in range(n)]


def detect_tiled(
    rgb: Any, detector: ImageDetector, src_w: int, src_h: int, tile_list: Sequence[tuple[int, int, int]] | None = None
) -> list[FaceBox]:
    """Faces in one full frame (frame pixels), found tile by tile."""
    faces: list[FaceBox] = []
    for x, y, side in tile_list if tile_list is not None else tiles(src_w, src_h):
        for f in detector(rgb[y : y + side, x : x + side]):
            faces.append(FaceBox(x=f.x + x, y=f.y + y, w=f.w, h=f.h, score=f.score))
    return nms(faces)


def large_tiles(src_w: int, src_h: int) -> list[tuple[int, int, int]]:
    """Frame-height square tiles at half stride: large (full-screen camera) faces fill a good part of one."""
    side = min(src_w, src_h)
    starts = list(range(0, max(1, src_w - side + 1), max(1, side // 2)))
    if starts[-1] + side < src_w:
        starts.append(src_w - side)
    return [(x, 0, side) for x in starts]


def detect_large(rgb: Any, detector: ImageDetector, src_w: int, src_h: int) -> list[FaceBox]:
    """Large faces: the whole frame plus frame-height tiles (BlazeFace scales its input to 128x128)."""
    return nms([*detector(rgb), *detect_tiled(rgb, detector, src_w, src_h, large_tiles(src_w, src_h))])


def sample_frame(rgb: Any, t: float, detector: ImageDetector, src_w: int, src_h: int) -> FrameSample:
    """Detect and classify one frame; keep a half-size grey copy for the variation check."""
    import cv2

    faces = nms([*detect_large(rgb, detector, src_w, src_h), *detect_tiled(rgb, detector, src_w, src_h)])
    gray = cv2.resize(
        cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY), (max(1, int(src_w * WORK_SCALE)), max(1, int(src_h * WORK_SCALE)))
    )
    return FrameSample(t=t, kind=classify_frame(faces, src_h), faces=tuple(faces), gray=gray, scale=WORK_SCALE)


# --------------------------------------------------------------------------------------------------
# Frame readers (ffmpeg, raw RGB on stdout)
# --------------------------------------------------------------------------------------------------


def _ffmpeg_rgb(args: list[str]) -> bytes:
    try:
        done = subprocess.run(args, check=True, capture_output=True, timeout=GRAB_TIMEOUT_S)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
        raise OSError(f"ffmpeg frame read failed: {type(exc).__name__}") from exc
    return done.stdout


def grab_frame(path: Path, t: float, w: int, h: int, crop: PxBox | None = None) -> Any:
    """One RGB frame at `t` seconds (fast input seek), optionally cropped. None if it cannot be read."""
    import numpy as np

    vf = ["-vf", f"crop={crop.w}:{crop.h}:{crop.x}:{crop.y}"] if crop is not None else []
    out_w, out_h = (crop.w, crop.h) if crop is not None else (w, h)
    args = [
        "ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-ss", f"{t:.3f}", "-i", str(path),
        "-an", "-sn", "-dn", *vf, "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
    ]  # fmt: skip
    try:
        data = _ffmpeg_rgb(args)
    except OSError:
        return None
    if len(data) < out_w * out_h * 3:
        return None
    return np.frombuffer(data[: out_w * out_h * 3], dtype=np.uint8).reshape(out_h, out_w, 3)


def grab_crops(path: Path, box: PxBox, start_s: float, end_s: float, fps: float = PRESENCE_FPS) -> list[Any]:
    """The facecam box cropped out of [start_s, end_s] at `fps` (one ffmpeg run)."""
    import numpy as np

    args = [
        "ffmpeg", "-nostdin", "-hide_banner", "-v", "error",
        "-ss", f"{start_s:.3f}", "-t", f"{max(0.1, end_s - start_s):.3f}", "-i", str(path),
        "-an", "-sn", "-dn", "-vf", f"fps={fps:g},crop={box.w}:{box.h}:{box.x}:{box.y}",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
    ]  # fmt: skip
    data = _ffmpeg_rgb(args)
    size = box.w * box.h * 3
    return [
        np.frombuffer(data[i : i + size], dtype=np.uint8).reshape(box.h, box.w, 3)
        for i in range(0, len(data) - size + 1, size)
    ]


# --------------------------------------------------------------------------------------------------
# Detection runs
# --------------------------------------------------------------------------------------------------


def read_samples(
    path: Path, times: Sequence[float], src_w: int, src_h: int, *, detector: ImageDetector, grab: FrameGrabber
) -> list[FrameSample]:
    """Read and analyse one frame per time; stops early when the first `MAX_GRAB_FAILURES` reads all fail."""
    samples: list[FrameSample] = []
    failures = 0
    for t in times:
        rgb = grab(path, t, src_w, src_h)
        if rgb is None:
            failures += 1
            if failures >= MAX_GRAB_FAILURES and not samples:
                break
            continue
        samples.append(sample_frame(rgb, t, detector, src_w, src_h))
    return samples


def detect_facecam(
    path: Path,
    src_w: int,
    src_h: int,
    duration_s: float,
    *,
    detector: ImageDetector,
    windows: Sequence[Window] = (),
    grab: FrameGrabber = grab_frame,
    n: int = SAMPLE_FRAMES,
) -> FacecamDetection | None:
    """Sample the source inside its clip windows (or across it without any) and pick its facecam. None when too few
    frames could be read (nothing to store)."""
    times = sample_times_in_windows(windows, n) or sample_times(duration_s, n)
    samples = read_samples(path, times, src_w, src_h, detector=detector, grab=grab)
    if len(samples) < max(MIN_HITS, len(times) // 2):
        log.warning("facecam detection read only %d of %d frames of %s", len(samples), len(times), path.name)
        return None
    return pick_facecam(samples, src_w, src_h)


def face_presence(
    path: Path,
    box: PxBox,
    start_s: float,
    end_s: float,
    *,
    detector: ImageDetector,
    grab: CropGrabber = grab_crops,
) -> Presence:
    try:
        crops = grab(path, box, start_s, end_s)
    except OSError as exc:
        return Presence(ratio=0.0, samples=0, problem=str(exc))
    return presence_from_faces([list(detector(c)) for c in crops], box.w, box.h, crops)


def clip_fullcam_ratio(
    path: Path,
    start_s: float,
    end_s: float,
    src_w: int,
    src_h: int,
    *,
    detector: ImageDetector,
    grab: FrameGrabber = grab_frame,
    n: int = CLIP_SCENE_FRAMES,
) -> float | None:
    """Share of `n` whole frames of the clip that are full-screen camera shots. None if none could be read."""
    kinds = []
    for t in sample_times_in_windows([(start_s, end_s)], n):
        rgb = grab(path, t, src_w, src_h)
        if rgb is not None:
            kinds.append(classify_frame(detect_large(rgb, detector, src_w, src_h), src_h))
    if not kinds:
        return None
    return sum(k == "fullcam" for k in kinds) / len(kinds)


def clip_facecam(
    path: Path,
    start_s: float,
    end_s: float,
    src_w: int,
    src_h: int,
    *,
    detector: ImageDetector,
    grab: FrameGrabber = grab_frame,
    crops: CropGrabber = grab_crops,
    n: int = CLIP_SAMPLE_FRAMES,
) -> ClipFacecamDecision:
    """The per-clip layout decision from `n` frames inside [start_s, end_s] (module docstring)."""
    times = sample_times_in_windows([(start_s, end_s)], n)
    samples = read_samples(path, times, src_w, src_h, detector=detector, grab=grab)

    def presence(box: PxBox) -> Presence:
        return face_presence(path, box, start_s, end_s, detector=detector, grab=crops)

    return decide_clip_facecam(samples, src_w, src_h, presence, requested=len(times))


def default_clip_facecam(path: Path, start_s: float, end_s: float, src_w: int, src_h: int) -> ClipFacecamDecision:
    """`clip_facecam` with the bundled MediaPipe model."""
    try:
        from clipforge.render.face_detect import MediaPipeImageDetector

        detector = MediaPipeImageDetector()
    except ImportError:
        return ClipFacecamDecision(
            kind="none", frames=0, requested=CLIP_SAMPLE_FRAMES, reason="no face detector (mediapipe not installed)"
        )
    with detector:
        return clip_facecam(path, start_s, end_s, src_w, src_h, detector=detector)


def default_detect(path: Path, windows: Sequence[Window] = ()) -> FacecamDetection | None:
    """Facecam detection with the bundled MediaPipe model, sampled inside `windows` (the source's clip windows).
    None if mediapipe or the media is unavailable."""
    from clipforge.qa.probe import ProbeError, probe

    try:
        from clipforge.render.face_detect import MediaPipeImageDetector
    except ImportError:
        log.warning("mediapipe not installed; facecam detection skipped")
        return None
    try:
        src = probe(path)
    except (ProbeError, OSError) as exc:
        log.warning("facecam detection: cannot probe %s (%s)", path.name, exc)
        return None
    if not src.width or not src.height or src.duration_s <= 0:
        return None
    try:
        detector = MediaPipeImageDetector()
    except ImportError:
        log.warning("mediapipe not installed; facecam detection skipped")
        return None
    with detector:
        return detect_facecam(path, src.width, src.height, src.duration_s, detector=detector, windows=windows)


def default_presence(path: Path, box: PxBox, start_s: float, end_s: float) -> Presence:
    """The clip's own frames: a varying face in the facecam box, and how much of the clip is full-screen camera."""
    from dataclasses import replace

    from clipforge.qa.probe import ProbeError, probe

    try:
        from clipforge.render.face_detect import MediaPipeImageDetector

        detector = MediaPipeImageDetector()
    except ImportError:
        return Presence(ratio=0.0, samples=0, problem="no face detector (mediapipe not installed)")
    with detector:
        presence = face_presence(path, box, start_s, end_s, detector=detector)
        try:
            src = probe(path)
        except (ProbeError, OSError) as exc:
            return replace(presence, ratio=0.0, problem=f"cannot probe the source ({exc})")
        fullcam = clip_fullcam_ratio(path, start_s, end_s, src.width or 0, src.height or 0, detector=detector)
    if fullcam is None:
        return replace(presence, ratio=0.0, problem="no whole frames read from the clip")
    return replace(presence, fullcam_ratio=fullcam)


def draw_debug(rgb: Any, detection: FacecamDetection | None, box: PxBox | None, out: Path) -> None:
    """Write a JPEG of `rgb` with the face (green), facecam (red) and centre stacked-gameplay window (blue) drawn."""
    import cv2

    img = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
    h, w = img.shape[:2]
    if detection is not None and detection.face is not None:
        f = detection.face
        cv2.rectangle(img, (f.x, f.y), (f.x + f.w, f.y + f.h), (0, 255, 0), 3)
    if box is not None:
        cv2.rectangle(img, (box.x, box.y), (box.x + box.w, box.y + box.h), (0, 0, 255), 4)
    gw = min(w, _even(h * 1080 / 1280))
    gx = (w - gw) // 2
    cv2.rectangle(img, (gx, 0), (gx + gw, h - 1), (255, 0, 0), 2)
    if not cv2.imwrite(str(out), img, [cv2.IMWRITE_JPEG_QUALITY, 85]):
        raise OSError(f"could not write {out}")


def draw_debug_stacked(rgb: Any, box: PxBox, out: Path) -> None:
    """Write a half-size JPEG mock of the stacked layout (facecam box on top, centre gameplay crop below)."""
    import cv2
    import numpy as np

    h, w = rgb.shape[:2]
    top = cv2.resize(np.ascontiguousarray(rgb[box.y : box.y + box.h, box.x : box.x + box.w]), (540, 320))
    gw = min(w, _even(h * 1080 / 1280))
    gx = (w - gw) // 2
    bottom = cv2.resize(np.ascontiguousarray(rgb[:, gx : gx + gw]), (540, 640))
    img = cv2.cvtColor(np.vstack([top, bottom]), cv2.COLOR_RGB2BGR)
    if not cv2.imwrite(str(out), img, [cv2.IMWRITE_JPEG_QUALITY, 85]):
        raise OSError(f"could not write {out}")


def draw_debug_clip(rgb: Any, decision: ClipFacecamDecision, out: Path) -> None:
    """Write a JPEG of `rgb` with the per-clip decision drawn: every face group (grey), the overlay facecam box (red)
    and face (green), or the camera-shot face (yellow)."""
    import cv2

    img = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
    for c in decision.clusters:
        f = c.face
        cv2.rectangle(img, (f.x, f.y), (f.x + f.w, f.y + f.h), (160, 160, 160), 2)
    if decision.kind == "overlay" and decision.box is not None and decision.face is not None:
        b, f = decision.box, decision.face
        cv2.rectangle(img, (b.x, b.y), (b.x + b.w, b.y + b.h), (0, 0, 255), 4)
        cv2.rectangle(img, (f.x, f.y), (f.x + f.w, f.y + f.h), (0, 255, 0), 3)
    if decision.kind == "camera_shot" and decision.face is not None:
        f = decision.face
        cv2.rectangle(img, (f.x, f.y), (f.x + f.w, f.y + f.h), (0, 255, 255), 4)
    if not cv2.imwrite(str(out), img, [cv2.IMWRITE_JPEG_QUALITY, 85]):
        raise OSError(f"could not write {out}")


def draw_debug_facecrop(rgb: Any, face: PxBox, out: Path) -> None:
    """Write a half-size JPEG mock of a face crop: the full-height 9:16 crop centred on `face`."""
    import cv2
    import numpy as np

    from clipforge.render.reframe import crop_width

    h, w = rgb.shape[:2]
    cw = crop_width(w, h)
    x = min(max(0, round(face.x + face.w / 2 - cw / 2)), w - cw)
    img = cv2.resize(np.ascontiguousarray(rgb[:, x : x + cw]), (540, 960))
    if not cv2.imwrite(str(out), cv2.cvtColor(img, cv2.COLOR_RGB2BGR), [cv2.IMWRITE_JPEG_QUALITY, 85]):
        raise OSError(f"could not write {out}")
