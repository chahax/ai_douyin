"""H3 shot review coordinator. The host supplies media, dialogue and receipt adapters.

Both the durable count receipt and the general visual answer refer to one
immutable request. No generation, automatic retake or publishing is performed.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import urllib.request

from src.content_factory import visual_people_count as people


def visual_review(
    output, shot, grid_ref, tail_ref, guide_ref, speech, controller, plan, count_spec=None, *, host
):
    evidence = host.evidence
    speech_check = host.speech_visual_check(shot)
    prompt = host.visual_prompt(shot, speech)
    subject = {"grid": grid_ref, "tail": tail_ref, "guide": guide_ref}
    if count_spec:
        subject["people_count"] = count_spec
    request_path = output / "VISION_REQUEST.json"
    result_path = output / "VISION_RESULT.json"
    process_path = output / "VISION_PROCESS.json"
    if process_path.is_file():
        # A previous completed review retains the exact prompt it actually used.
        request = evidence.bind(request_path)
        prior = evidence.read(request)
        evidence.need(
            all(prior.get(k) == v for k, v in subject.items() if k != "people_count")
            and prior.get("people_count") in (None, count_spec),
            "vision_subject_changed",
        )
    else:
        request = evidence.freeze(request_path, dict(subject, prompt=prompt))
    if not process_path.is_file():
        config = plan["config"]
        with controller.native._gpu(plan):
            evidence.need(
                not (output / "VISION_CLAIM.json").exists(), "story_quality_vision_unsettled_no_duplicate_run"
            )
            queue = controller.native._queue(config)
            if queue["queue_running"] or queue["queue_pending"]:
                raise RuntimeError("local visual review is waiting for the shared GPU")
            # ComfyUI can acknowledge /free with an empty response body.
            release = urllib.request.Request(
                config["service_url"] + "/free",
                data=b'{"unload_models":true,"free_memory":true}',
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(release, timeout=30) as response:
                response.read()
            env = dict(
                os.environ, HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", TOKENIZERS_PARALLELISM="false"
            )
            worker = (
                [str(people.PROJECT / "scripts/h3_people_count_worker.py")]
                if count_spec
                else [str(host.BASELINE / "auto_run.py"), "--worker"]
            )
            evidence.process(
                [sys.executable, "-B", "-X", "utf8", *worker, request["path"], str(result_path)],
                output,
                "VISION",
                timeout=900,
                env=env,
            )
    process_ref = evidence.bind(process_path)
    terminal = evidence.read(process_ref)
    evidence.need(
        terminal["natural_exit"] is True and terminal["returncode"] == 0,
        "story_quality_local_vision_not_terminal",
    )
    response_ref = evidence.bind(result_path)
    response = evidence.read(response_ref)
    evidence.need(response["request"] == request, "story_quality_vision_request_changed")
    bindings = {"vision": response_ref, "vision_request": request, "vision_process": process_ref}
    if count_spec and response.get("people_count"):
        count_ref = response["people_count"]
        evidence.need(evidence.read(count_ref)["request"] == request, "people_count_request_changed")
        bindings["people_count"] = count_ref
    try:
        assessment = host.parse_visual(
            response["raw"], speech_check, shot.get("frame_boundary"), shot.get("camera_beats")
        )
        if speech_check == "speaker_correct" and not speech and assessment["checks"][speech_check] is True:
            assessment["checks"][speech_check] = None
        return assessment, bindings
    except (TypeError, ValueError, KeyError):
        return None, bindings


def apply_people_count(spec, bindings, vision, reasons):
    # The count survives malformed identity/action JSON. Conversely, an
    # optimistic identity vote must not override extra people in the source.
    if not spec:
        return None
    ref = bindings.get("people_count")
    count = json.loads(people.checked_path(ref).read_text(encoding="utf-8-sig")) if ref else {}
    verdict = count.get("verdict", {"status": "unverified"})
    if "scan" in count:
        if people.evaluate(spec, count["scan"], count["answers"]) != verdict:
            raise ValueError("people_count_verdict_changed")
    elif verdict.get("status") != "unverified":
        raise ValueError("missing_people_count_evidence")
    status = verdict["status"]
    if status != "no_excess_observed":
        reasons.append("unexpected_people_count" if status == "excess" else "people_count_" + status)
        if vision is not None:
            vision["checks"]["tail_usable"] = False
            vision["tail_actors"] = {}
            vision["tail_physical_state"] = "本帧细节未经确认，依实际图像承接。"
    return verdict


def review_shot(run_root, shot, folder, guide, controller, *, host):
    """Bind and audit one completed take. Never dispatch another generation."""
    evidence = host.evidence
    run_root, folder = Path(run_root).resolve(), Path(folder).resolve()
    evidence.need(folder.is_relative_to(run_root) and folder != run_root, "story_quality_attempt_outside_run")
    result, plan, row, frames, target, audio_ms, refs = host.native_inputs(folder, shot, guide, controller)
    retained = min(target, frames)
    path = folder / "QUALITY.json"
    context = {"bindings": refs, "shot_plan_row": shot, "native_id": result["prompt_id"]}
    if path.is_file():
        existing = evidence.read(evidence.bind(path))
        evidence.need(
            existing["schema"] == host.SCHEMA
            and all(existing[key] == value for key, value in context.items())
            and existing["audio_mode"] == ("native" if row["dialogue"] else "mute")
            and existing["status"] == ("review_required" if existing["reasons"] else "accepted"),
            "story_quality_cached_subject_changed",
        )
        for ref in existing["evidence"].values():
            if ref:
                host.checked(ref)
        return existing

    output = folder / "quality"
    output.mkdir(exist_ok=True)
    audio_mode, speech, asr_ref, reasons = host.speech_review(
        output, shot, row, refs["result"], result["prompt_id"], audio_ms, target, frames
    )
    visual_ref = host.visual_contacts(output, refs["result"], result, frames)
    frame_refs = evidence.read(visual_ref)["frame_artifacts"]
    tail_ref = {key: result["files"]["last"][key] for key in ("path", "sha256")}
    figures = host.frame_checks(refs["guide"], frame_refs, retained, tail_ref)
    temporal = host.scan_film(
        result["files"]["video"]["path"],
        {"fps": host.FPS, "frames": frames, "rows": [{"shot": shot["id"], "frames": frames}]},
    )
    if figures["anchor_echo_candidate"]:
        reasons.append("composition_returns_to_opening_after_deviation")
    if any(any(step["frame"] < retained for step in finding["exposure_steps"]) for finding in temporal):
        reasons.append("repeating_exposure_flip_in_retained_frames")

    window = speech["timed_expected_speech_seconds"] if speech else None
    grid_ref = host.review_grid(output, frame_refs, retained, window, refs["guide"])
    visual_speech = (speech or {}).get("cue_timings") if shot.get("shared_segment") else window
    count_spec = (
        people.request_for(shot, result["files"]["video"], retained, host.FPS)
        if shot.get("shared_segment")
        else None
    )
    args = (output, shot, grid_ref, tail_ref, refs["guide"], visual_speech, controller, plan)
    if count_spec:
        vision, vision_bindings = visual_review(*args, count_spec, host=host)
    else:
        vision, vision_bindings = host.visual_review(*args)
    count_verdict = apply_people_count(count_spec, vision_bindings, vision, reasons)
    if vision is None:
        reasons.append("no_valid_visual_model_assessment")
    else:
        for check in ("cast_correct", "camera_correct", host.speech_visual_check(shot)):
            if vision["checks"][check] is not True:
                reasons.append(check + "_requires_review")
        if shot.get("shared_segment") and vision["checks"]["tail_usable"] is not True:
            reasons.append("tail_state_requires_review")
        if shot.get("shared_segment") and vision["checks"].get("action_correct") is not True:
            reasons.append("action_or_prop_requires_review")
    tail_usable = (
        vision is not None
        and vision["checks"]["tail_usable"] is True
        and retained == frames
        and not figures["native_tail_chroma_growth_candidate"]
        and not temporal
    )
    if figures["retained_end_chroma_growth_candidate"]:
        reasons.append("retained_tail_chroma_growth_requires_review")

    report = {
        "schema": host.SCHEMA,
        **context,
        "status": "review_required" if reasons else "accepted",
        "audio_mode": audio_mode,
        "speech": speech,
        "trim_frames": [0, retained]
        if "dialogue_overlaps_protected_trim_margin" not in reasons
        else [0, frames],
        "reasons": reasons,
        "temporal_findings": temporal,
        "frame_checks": figures,
        "visual_assessment": vision,
        "tail_review": None,
        "human_listening_performed": False,
        "evidence": {"asr": asr_ref, "visual_frames": visual_ref, "grid": grid_ref, **vision_bindings},
    }
    if count_verdict is not None:
        report["people_count"] = count_verdict
    if not reasons:
        report["tail_review"] = {
            "reference": tail_ref,
            "usable_for_followon": tail_usable,
            "native_frame_index": frames - 1,
            "scene": shot["scene"],
            "camera": shot["camera"],
            "visible_roles": shot["visible_roles"],
            "physical_state": vision["tail_physical_state"],
        }
    evidence.freeze(path, report)
    return report
