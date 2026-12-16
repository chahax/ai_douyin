"""Count-only regressions. No model, service, video generation or publishing."""

import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from PIL import Image
import pytest

from src.content_factory import visual_people_count as pc

from src.content_factory import h3_shot_review as quality


def freeze(path, value):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream)
    return pc.bind(path)


def read(ref):
    return json.loads(pc.checked_path(ref).read_text(encoding="utf-8"))


def need(flag, message):
    if not flag:
        raise ValueError(message)


def fixture(bodies=2, faces=2, n=12, planned=2, cap=2):
    ids = [str(i) for i in range(cap)]
    shot = dict(continuity_roles=ids, visible_roles=ids[:planned])
    spec = pc.request_for(shot, dict(path="video", sha256="subject"), n, 24)
    data = dict(
        source=spec["video"],
        frames=[
            dict(
                frame=i,
                delta=0,
                people=[[j * 60, 0, j * 60 + 55, 100, 0.81] for j in range(bodies)],
                faces=[[j * 60 + 10, 8, 20, 20, 0.95] for j in range(faces)],
            )
            for i in range(n)
        ],
    )
    return spec, data


def samples(spec, data, counts):
    indices = [k for _, _, _, probes in pc.windows(data["frames"], spec["beats"], 24) for k in probes]
    return [dict(frame=k, raw=json.dumps({"count": v})) for k, v in zip(indices, counts, strict=True)]


@pytest.mark.parametrize(
    "invalid",
    ['{"count":"3"}', '{"count":true}', "[]", '{"count":-1}', '{"count":2,"role":"actor"}', "not json", None],
)
def test_no_implicit_coercion(invalid):
    assert pc.count_value(invalid) is None


def test_independent_single_frame_inputs(monkeypatch):
    spec, data = fixture()
    seen = []

    def ask(images, prompt, limit):
        assert len(images) == 1 and prompt == pc.PROMPT and limit == 48
        assert all(x not in prompt for x in ["主管", "宁晓", "C01", "C02", "两人", "三人", "计划"])
        seen.append(images[0].getpixel((0, 0))[0])
        return '{"count":1}'

    monkeypatch.setattr(
        pc, "decode", lambda ref, n: ((i, np.full((6, 6, 3), i, dtype=np.uint8)) for i in range(n))
    )
    answers = pc.blind_review(spec, data, ask)
    assert seen == [a["frame"] for a in answers] and len(seen) == 3
    assert all(a["count"] == 1 for a in answers)


def test_foreground_disappears_in_language_review_but_detector_finds_it():
    spec, data = fixture(3, 2)
    result = pc.evaluate(spec, data, samples(spec, data, [2, 2, 2]))
    assert result["status"] == "excess"
    assert len(result["segments"][0]["face_supported"]) == 12


def test_weak_partial_body_requires_independent_confirmation():
    spec, data = fixture(3, 2)
    for row in data["frames"]:
        row["people"][2][-1] = 0.18
    assert pc.evaluate(spec, data, samples(spec, data, [2, 2, 2]))["status"] == "no_excess_observed"
    assert pc.evaluate(spec, data, samples(spec, data, [3, 2, 3]))["status"] == "excess"


def test_single_wrong_vote_and_contrary_sustained_votes():
    spec, data = fixture()
    result = pc.evaluate(spec, data, samples(spec, data, [2, 3, 2]))
    assert result["status"] == "no_excess_observed" and result["segments"][0]["isolated_blind_vote"]
    assert pc.evaluate(spec, data, samples(spec, data, [3, 3, 3]))["status"] == "disagreement"


def test_only_hands_with_spurious_boxes_are_inconclusive():
    spec, data = fixture(4, 0)
    assert pc.evaluate(spec, data, samples(spec, data, [None, None, None]))["status"] == "indeterminate"
    assert pc.evaluate(spec, data, samples(spec, data, [1, 2, 1]))["status"] == "indeterminate"


def test_closeup_does_not_require_every_actor():
    spec, data = fixture(1, 1)
    assert pc.evaluate(spec, data, samples(spec, data, [1, 1, 1]))["status"] == "no_excess_observed"
    spec, data = fixture(2, 2, planned=1)
    result = pc.evaluate(spec, data, samples(spec, data, [2, 2, 2]))
    assert result["framing_over"] and result["status"] == "no_excess_observed"


def test_different_scene_size_and_nested_boxes():
    spec, data = fixture(4, 3, planned=3, cap=3)
    assert pc.evaluate(spec, data, samples(spec, data, [4, 4, 4]))["status"] == "excess"
    assert len(pc.distinct_boxes([[0, 0, 90, 90, 0.95], [7, 7, 33, 33, 0.88], [82, 4, 120, 50, 0.95]])) == 2


def test_split_at_real_cut_and_planned_boundary_without_vote_bleed():
    spec, data = fixture(n=12)
    data["frames"][3]["delta"] = 51
    spec["beats"] = [[0, 7, 2], [7, 12, 1]]
    parts = list(pc.windows(data["frames"], spec["beats"], 24))
    assert [(a, b, c) for a, b, c, _ in parts] == [(0, 3, 2), (3, 7, 2), (7, 12, 1)]
    assert all(a <= i < b for a, b, _, indices in parts for i in indices)


def test_missing_malformed_or_unbound_evidence():
    spec, data = fixture()
    answers = samples(spec, data, [1, 1, 1])
    assert pc.evaluate(spec, data, answers[:-1])["status"] == "unverified"
    answers[0]["raw"] = '{"count": false}'
    assert pc.evaluate(spec, data, answers)["status"] == "unverified"
    data["frames"].pop()
    with pytest.raises(ValueError):
        pc.evaluate(spec, data, answers)


@pytest.mark.parametrize("has_vision", [False, True])
def test_saved_result_survives_malformed_main_review_and_vetoes_optimistic_one(tmp_path, has_vision):
    spec, data = fixture(3, 2)
    answers = samples(spec, data, [3, 3, 3])
    report = dict(scan=data, answers=answers, verdict=pc.evaluate(spec, data, answers))
    ref = freeze(tmp_path / "people.json", report)
    reasons = []
    vision = (
        dict(checks=dict(tail_usable=True), tail_actors={"C01": {}}, tail_physical_state="old")
        if has_vision
        else None
    )
    verdict = quality.apply_people_count(spec, {"people_count": ref}, vision, reasons)
    assert verdict["status"] == "excess" and reasons == ["unexpected_people_count"]
    if has_vision:
        assert not vision["checks"]["tail_usable"] and not vision["tail_actors"]
    reasons = []
    quality.apply_people_count(spec, {}, None, reasons)
    assert reasons == ["people_count_unverified"]


def test_actual_worker_writes_separate_count_before_invalid_main_json(tmp_path, monkeypatch):
    from scripts import h3_people_count_worker as worker

    spec, data = fixture(3, 2)
    monkeypatch.setattr(pc, "Detector", lambda: None)
    monkeypatch.setattr(pc, "scan", lambda *args: data)
    monkeypatch.setattr(
        pc, "decode", lambda ref, n: ((i, np.zeros((8, 8, 3), dtype=np.uint8)) for i in range(n))
    )
    photo = tmp_path / "frame.png"
    Image.new("RGB", (8, 8)).save(photo)
    request = tmp_path / "VISION_REQUEST.json"
    freeze(request, dict(grid=pc.bind(photo), tail=pc.bind(photo), people_count=spec, prompt="full"))

    def ask(images, prompt, limit):
        if prompt == pc.PROMPT:
            assert len(images) == 1
            return '{"count":3}'
        assert len(images) == 2 and (tmp_path / "PEOPLE_COUNT.json").is_file()
        return "malformed"

    result = tmp_path / "VISION_RESULT.json"
    worker.run(request, result, ask)
    response = read(pc.bind(result))
    record = read(response["people_count"])
    assert response["request"] == record["request"] == pc.bind(request)
    assert record["verdict"]["status"] == "excess"
    assert response["raw"] == "malformed"


def test_production_shared_shot_preserves_count_when_other_response_is_bad(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from scripts import h3_people_count_worker as worker

    run = tmp_path / "story"
    folder = run / "A01"
    folder.mkdir(parents=True)
    frame = folder / "still.png"
    Image.new("RGB", (8, 8)).save(frame)
    photo = pc.bind(frame)
    spec, scan = fixture(3, 2)
    shot = dict(
        id="test",
        shared_segment=True,
        camera="detail",
        camera_beats=[],
        end_state={},
        continuity_roles=["C01", "C02"],
        visible_roles=["C01", "C02"],
        audio={"mode": "room_tone"},
        cues=[],
    )
    plan = {"config": {"service_url": "http://127.0.0.1:1"}}
    result = dict(prompt_id="captured", files={"last": photo, "video": spec["video"]})
    receipt = freeze(folder / "RESULT.json", result)
    refs = {"guide": photo, "result": receipt}
    contacts = freeze(folder / "contacts.json", {"frame_artifacts": [photo]})
    host = SimpleNamespace(
        SCHEMA="shot/v1",
        FPS=24,
        checked=pc.checked_path,
        native_inputs=lambda *a: (result, plan, {"dialogue": []}, 12, 12, 500, refs),
        speech_review=lambda *a: ("mute", None, None, []),
        visual_contacts=lambda *a: contacts,
        frame_checks=lambda *a: dict(
            anchor_echo_candidate=False,
            native_tail_chroma_growth_candidate=False,
            retained_end_chroma_growth_candidate=False,
        ),
        scan_film=lambda *a: [],
        review_grid=lambda *a: photo,
        speech_visual_check=lambda shot: "silent_action_correct",
        visual_prompt=lambda *a: "general review",
        parse_visual=lambda raw, *args: json.loads(raw),
    )
    monkeypatch.setattr(
        quality.urllib.request, "urlopen", lambda *a, **kw: nullcontext(SimpleNamespace(read=lambda: b""))
    )
    monkeypatch.setattr(pc, "Detector", lambda: None)
    monkeypatch.setattr(pc, "scan", lambda *args: scan)
    monkeypatch.setattr(
        pc, "decode", lambda ref, n: ((i, np.zeros((8, 8, 3), dtype=np.uint8)) for i in range(n))
    )
    calls = []

    def process(cmd, directory, label, **kw):
        calls.append(label)
        assert Path(cmd[-3]).resolve() == Path(worker.__file__).resolve()
        worker.run(
            Path(cmd[-2]), Path(cmd[-1]), lambda images, *args: '{"count":3}' if len(images) == 1 else "bad"
        )
        freeze(directory / "VISION_PROCESS.json", dict(natural_exit=True, returncode=0))

    host.evidence = SimpleNamespace(bind=pc.bind, read=read, freeze=freeze, need=need, process=process)
    ctrl = SimpleNamespace(
        native=SimpleNamespace(
            _gpu=lambda plan: nullcontext(), _queue=lambda cfg: dict(queue_running=[], queue_pending=[])
        )
    )
    result1 = quality.review_shot(run, shot, folder, None, ctrl, host=host)
    assert "no_valid_visual_model_assessment" in result1["reasons"]
    assert "unexpected_people_count" in result1["reasons"]
    assert result1["status"] == "review_required" and result1["people_count"]["status"] == "excess"
    assert result1["tail_review"] is None
    assert quality.review_shot(run, shot, folder, None, ctrl, host=host) == result1
    assert calls == ["VISION"]
