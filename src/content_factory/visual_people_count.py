"""Count simultaneous visible people, independently of story, names and dialogue."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re

PROJECT = Path(__file__).resolve().parents[2]
YOLO = Path(
    os.environ.get(
        "H3_PERSON_ONNX",
        PROJECT.parent / "AI_vido/ComfyUI/models/detection/process_checkpoint/det/yolov10m.onnx",
    )
)
YUNET = Path(os.environ.get("H3_FACE_ONNX", PROJECT / "data/models/yunet/face_detection_yunet_2023mar.onnx"))
SCHEMA = "visual_people_count/v1"
PROMPT = (
    "只做一件事，数这张照片中同时入画的不同真人。先检查左右边缘和近处被画框裁掉的人，再看中间和远处。"
    "侧脸、后脑、背影、只露出部分头肩的人也计入。同一人的脸和身体合计一次。"
    "忽略镜中倒影、屏幕、照片和单独伸入的手。不推断身份或画外人员。"
    "只输出一个JSON对象，唯一字段count填非负整数。若整张只有手部特写或看不清则填null。"
)


def bind(path):
    path = Path(path).resolve()
    with path.open("rb") as stream:
        return {"path": str(path), "sha256": hashlib.file_digest(stream, "sha256").hexdigest()}


def checked_path(ref):
    if bind(ref["path"])["sha256"] != ref["sha256"]:
        raise ValueError("people_count_source_changed")
    return Path(ref["path"])


def _read_answer(raw):
    if not isinstance(raw, str):
        return False, None
    try:
        obj = json.loads(re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", raw, flags=re.I))
    except ValueError:
        return False, None
    if isinstance(obj, dict) and set(obj) == {"count"}:
        n = obj["count"]
        if n is None or (type(n) is int and n >= 0):
            return True, n
    return False, None


def count_value(raw):
    return _read_answer(raw)[1]


class Detector:
    """Low-priority CPU inference. Use unpadded coordinates for both detectors."""

    def __init__(self, yolo=YOLO, yunet=YUNET):
        import cv2
        import onnxruntime as ort

        cv2.setNumThreads(1)
        self.models = {"person": bind(yolo), "face": bind(yunet)}
        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        options.inter_op_num_threads = 1
        options.add_session_config_entry("session.intra_op.allow_spinning", "0")
        self.net = ort.InferenceSession(str(yolo), options, providers=["CPUExecutionProvider"])
        self.face = cv2.FaceDetectorYN.create(str(yunet), "", (640, 640), 0.65, 0.3, 5000)

    def detect(self, image):
        import cv2
        import numpy as np

        h, w = image.shape[:2]
        scale = 640 / max(w, h)
        w, h = round(w * scale), round(h * scale)
        small = cv2.resize(image, (w, h), interpolation=cv2.INTER_LINEAR)
        x, y = (640 - w) // 2, (640 - h) // 2
        padded = np.full((640, 640, 3), 114, np.uint8)
        padded[y : y + h, x : x + w] = small
        blob = cv2.dnn.blobFromImage(padded, scalefactor=1 / 255.0, swapRB=True)
        rows = self.net.run(None, {self.net.get_inputs()[0].name: blob})[0][0]
        people = [
            [
                round(float(a - x)),
                round(float(b - y)),
                round(float(c - x)),
                round(float(d - y)),
                round(float(score), 4),
            ]
            for a, b, c, d, score, cls in rows
            if int(cls) == 0 and score >= 0.15
        ]
        self.face.setInputSize((w, h))
        faces = self.face.detect(small)[1]
        return {
            "people": people,
            "faces": []
            if faces is None
            else [[*map(round, map(float, row[:4])), round(float(row[-1]), 4)] for row in faces],
        }


def decode(source, frames):
    import cv2

    path = checked_path(source)
    cap = cv2.VideoCapture(str(path), cv2.CAP_FFMPEG, [cv2.CAP_PROP_N_THREADS, 1])
    try:
        for index in range(frames):
            ok, image = cap.read()
            if not ok:
                raise ValueError(f"people_count_incomplete_decode_{index}")
            yield index, image
    finally:
        cap.release()


def scan(detector, source, frames):
    import cv2

    if type(frames) is not int or frames < 1:
        raise ValueError("people_count_invalid_frame_range")
    previous = None
    observed = []
    for index, image in decode(source, frames):
        tiny = cv2.resize(image, (48, 48), interpolation=cv2.INTER_AREA)
        delta = 0 if previous is None else round(float(cv2.absdiff(previous, tiny).mean()), 2)
        previous = tiny
        observed.append(dict(frame=index, delta=delta, **detector.detect(image)))
    return dict(models=detector.models, source=source, frames=observed)


def distinct_boxes(boxes, threshold=0.4):
    """Suppress repeated torso/full-body proposals. Retain spatially separate partial people."""
    kept = []
    for box in sorted(boxes, key=lambda b: -b[4]):
        x, y, X, Y, confidence = box
        if confidence < threshold or X <= x or Y <= y:
            continue
        for a, b, A, B, _ in kept:
            intersection = max(0, min(X, A) - max(x, a)) * max(0, min(Y, B) - max(y, b))
            if intersection >= 0.75 * min((X - x) * (Y - y), (A - a) * (B - b)):
                break
        else:
            kept.append(box)
    return kept


def counts(observation, threshold=0.4):
    faces = [(x + w / 2, y + h / 2) for x, y, w, h, _ in observation["faces"]]
    bodies = distinct_boxes(observation["people"], threshold)
    # A face outside a box may belong to that body. Only use the unmatched
    # proposals as corroboration when every face has a matching body.
    matches = [
        {i for i, (cx, cy) in enumerate(faces) if x <= cx <= X and y <= cy <= Y} for x, y, X, Y, _ in bodies
    ]
    covered = set().union(*matches)
    extra = sum(not hit for hit in matches) if covered and len(covered) == len(faces) else 0
    return len(bodies), len(faces), extra


def request_for(shot, video, retained, fps):
    """Keep the limits on the evaluator side only, never in a model message."""
    roles = set(shot.get("continuity_roles", ())) | set(shot["visible_roles"])
    beats = []
    for beat in shot.get("camera_beats", []):
        visible = set(beat["boundary"]["visible"])
        roles.update(visible)
        beats.append([round(beat["start"] * fps), round(beat["end"] * fps), len(visible)])
    return dict(
        schema=SCHEMA,
        video={k: video[k] for k in ("path", "sha256")},
        frames=retained,
        fps=fps,
        scene_limit=len(roles),
        beats=beats or [[0, retained, len(shot["visible_roles"])]],
        prompt=PROMPT,
    )


def windows(observations, beats, fps):
    """Partition at hard cuts and authored boundaries. Half-open, native frame coordinates."""
    n = len(observations)
    starts = {0, n}
    starts.update(row["frame"] for row in observations if row["delta"] >= 24)
    starts.update(k for a, b, _ in beats for k in (a, b) if 0 < k < n)
    edges = sorted(starts)
    for start, end in zip(edges, edges[1:]):
        visible = next((limit for a, b, limit in beats if a <= start < b), None)
        # One mid-frame per second or cut, plus a peak if the detector sees
        # a higher count in between. Do not merge people across frames.
        probes = set()
        for a in range(start, end, fps):
            b = min(a + fps, end)
            middle = (a + b - 1) // 2
            probes.add(middle)

            def rank(i):
                bodies, faces, extra = counts(observations[i])
                return max(bodies, faces + extra), -abs(i - middle)

            probes.add(max(range(a, b), key=rank))
        if end - start >= 6 and len(probes) < 3:
            quarter = (end - start) // 4
            probes.update((start + quarter, end - 1 - quarter))
        yield start, end, visible, sorted(probes)


def blind_review(spec, measurements, ask):
    from PIL import Image
    import cv2

    frames = measurements["frames"]
    if (
        spec["schema"] != SCHEMA
        or spec["prompt"] != PROMPT
        or measurements["source"] != spec["video"]
        or len(frames) != spec["frames"]
        or any(z["frame"] != i for i, z in enumerate(frames))
    ):
        raise ValueError("people_count_subject_changed")
    probes = {k for _, _, _, indices in windows(frames, spec["beats"], spec["fps"]) for k in indices}
    answers = []
    for i, bgr in decode(spec["video"], len(frames)):
        if i not in probes:
            continue
        image = Image.fromarray(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB))
        image.thumbnail((768, 1280))
        digest = hashlib.sha256(image.tobytes()).hexdigest()
        raw = ask([image], PROMPT, 48)
        answers.append(dict(frame=i, rgb_sha256=digest, raw=raw, count=count_value(raw)))
    return answers


def evaluate(spec, measurements, answers):
    """No inference here. A review flag is not an edit, a re-render, or an identity verdict."""
    frames = measurements["frames"]
    if (
        len(frames) != spec["frames"]
        or measurements["source"] != spec["video"]
        or any(row["frame"] != i for i, row in enumerate(frames))
    ):
        raise ValueError("people_count_incomplete_scan")
    cap = spec["scene_limit"]
    observed = {answer["frame"]: count_value(answer["raw"]) for answer in answers}
    segments = []
    required = set()
    for start, end, planned, probes in windows(frames, spec["beats"], spec["fps"]):
        required.update(probes)
        values = [observed[k] for k in probes if observed.get(k) is not None]
        max_count = max(values, default=None)
        boxes, supported, weak_support, faces_over = [], [], [], []
        face_samples = 0
        for row in frames[start:end]:
            bodies, faces, extra = counts(row)
            face_samples += int(faces > 0)
            if bodies > cap:
                boxes.append(row["frame"])
            if faces > cap:
                faces_over.append(row["frame"])
            if faces > cap or (faces and faces >= cap and extra):
                supported.append(row["frame"])
            elif faces and faces == cap and counts(row, 0.15)[2]:
                # Weak extra boxes are never a verdict on their own.
                weak_support.append(row["frame"])
        # A sustained, face-backed outlier is independently reviewable even
        # when the language model overlooks a partially cropped foreground.
        sustained = len(supported) >= 3 and any(c - a <= 4 for a, c in zip(supported, supported[2:]))
        blind_over = [k for k in probes if (observed.get(k) or 0) > cap]
        repeated = len(blind_over) >= 2 and 2 * len(blind_over) > len(values)
        isolated = len(blind_over) == 1 and len(values) >= 3 and not (supported or weak_support or boxes)
        if sustained or (repeated and (supported or len(weak_support) >= 2)):
            status = "excess"
        elif (blind_over and not isolated) or faces_over or supported:
            status = "disagreement"
        elif not face_samples:
            status = "indeterminate"
        elif not values:
            status = "unverified"
        else:
            status = "no_excess_observed"
        segments.append(
            dict(
                start=start,
                end_exclusive=end,
                samples=probes,
                planned_visible=planned,
                peak_blind_count=max_count,
                blind_excess=blind_over,
                box_excess=boxes,
                face_supported=supported,
                weak_support=weak_support,
                isolated_blind_vote=isolated,
                status=status,
                framing_over=bool(
                    planned is not None and max_count is not None and planned < max_count <= cap
                ),
            )
        )
    # An explicit null means an inconclusive view. Invalid JSON or a missing
    # sample is a technical failure, even if the detector also saw no face.
    incomplete = set(observed) != required or len(answers) != len(required)
    for answer in answers:
        if not _read_answer(answer["raw"])[0]:
            incomplete = True
    states = {part["status"] for part in segments}
    if "excess" in states:
        status = "excess"
    elif "disagreement" in states:
        status = "disagreement"
    elif incomplete or "unverified" in states:
        status = "unverified"
    elif states == {"indeterminate"}:
        status = "indeterminate"
    else:
        status = "no_excess_observed"
    return dict(
        status=status,
        limit=cap,
        frames=len(frames),
        samples=len(answers),
        incomplete=incomplete,
        segments=segments,
        framing_over=any(s["framing_over"] for s in segments),
    )
