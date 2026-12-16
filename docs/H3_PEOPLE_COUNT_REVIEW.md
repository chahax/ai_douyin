# 本地 H3 人数检测

当前接入点是法律短剧分段生产的 `story_quality.review_shot`。对带有 `shared_segment` 的新镜头生效。已落盘的历史质检不会被再次派发或覆盖。旧入口不自动获得这项能力。

## 检查范围

- 按本镜保留的原生视频帧扫描，首图、参考图、拼图和其他镜头不参与计数。每个区间的起始帧计入，结束帧不计入。成片时间由分镜起始帧加本地帧号后除以帧率得到。
- 使用 CPU 上的 YOLOv10m 获取人体框，YuNet 获取人脸框。按实拍切镜和分镜时间界限分段，选择每秒的中间帧与检测峰值帧，短画面补充邻帧。
- 本地 Qwen3-VL-4B-Instruct 每次只收一张原帧和同一份数人提示。每次重新构造请求，不含人物姓名、目标人数、剧本、综合审核文本或前次回答。模型只加载一次，与综合审核复用权重。
- 读取结果后再比较人数。场景总人数来自 continuity_roles 与本段计划可见角色的并集。分镜可见人数来自对应 camera_beats 的 boundary.visible。画面超出单人近景计划且未超场景总人数时只标 framing_over，留给构图和人物边界检查。近景中缺少其他人的脸不直接判定为人物消失。
- 不能凭一个人体框确认一个人。脸和覆盖它的身体不重复计数。被裁掉的人物可通过额外人体框与盲数共同识别。镜中倒影、屏幕和单独出现的手仍可能造成误差。

## 回执与处理

|结果|含义|
|---|---|
|excess|人脸与独立人体框有持续证据，或多帧盲数与检测结果相互支持。写入 unexpected_people_count。|
|disagreement|存在疑似增人信号，证据冲突，需要复核。|
|indeterminate|缺少可靠人脸证据，保留不确定性。手部特写可归入此类。|
|unverified|检测或回答不完整，不能当作已通过。|
|no_excess_observed|可判读部分未触发增人告警。仍应查看各分段的不确定记录。|

独立回执在本镜的 quality/PEOPLE_COUNT.json。原始综合回答和人数回执引用保存在 quality/VISION_RESULT.json。QUALITY.json 的 people_count 包含区间、帧号、盲数和检测证据。镜头整体触发超员、分歧或不可核验时，标记复核并清空未经确认的尾帧文字状态。原视频和实际尾帧保留。该节点不派发重拍、不修改音频、不发布。

## 本机配置与验证

使用项目虚拟环境。人体模型可用 H3_PERSON_ONNX 指定，人脸模型可用 H3_FACE_ONNX 指定。Qwen 权重读取项目内 .local_models/video_analysis/Qwen3-VL-4B-Instruct。实际审核仍走原 GPU 互斥与单次进程回执。

仓库中独立维护的入口为 `src.content_factory.h3_shot_review.review_shot`。本机分段生产宿主负责视频读取、对白和已有审核回执，通过 `host` 参数传入。宿主可在原来的同名入口中调用 `h3_shot_review.review_shot(run_root, shot, folder, guide, controller, host=sys.modules[__name__])`。旧镜头仍用宿主的视觉审核函数。模型、生产数据和本机宿主不随此模块分发。

使用 Python 3.11 及以上版本。实际推理另需适配本机 CUDA 的 PyTorch、`requirements-h3-review.txt` 中的依赖以及本地模型文件。独立回归可运行 `python -m pytest -q tests/test_visual_people_count.py`，测试使用合成输入，不需要生成服务或实际模型。真实复测请另建目录保留回执，避免改写已交付镜头。

## 独立调用人数节点

已有本地视频、模型和镜头计划时，以下示例可脱离生产宿主执行。传入的保留帧数、帧率和角色标识须与该镜头一致。调用方负责取得 GPU 使用权并保存检查结果。

```python
from scripts.h3_people_count_worker import LocalVision
from src.content_factory import visual_people_count as people

def check_people(video_path, shot, retained_frames, fps):
    source = people.bind(video_path)
    spec = people.request_for(shot, source, retained_frames, fps)
    scan = people.scan(people.Detector(), source, retained_frames)
    answers = people.blind_review(spec, scan, LocalVision())
    return people.evaluate(spec, scan, answers)
```

镜头计划至少给出 `visible_roles`。若近景只包含部分人物，还应给出该场景的 `continuity_roles`。可选的 `camera_beats` 使用镜头内相对秒数 `start`、`end` 和角色列表 `boundary.visible`。
