"""Deep breakdown (stage 3): reading the drama as a whole, after the shots, cast and lines are settled.

perceive.py and refine.py see shots, subtitles, cast, who says each line. The passes below read the episode as a whole.

- scenes       visual style and continuous scenes
- screen_text  on-screen text outside the dialogue subtitles
- staging      camera angles, sightlines and effects for shots without batched analysis
- motion       held frames, still / pushed / partly moving pictures (local)
- beats        dramatic beats, per-shot roles and emotions, information gaps

Risks and lint (code only) are checks.py; pipeline.py loads / saves the story and writes the review pages.
"""

from __future__ import annotations

import logging
from pathlib import Path

from ..media import contact_sheets
from ..vlm import VLM
from . import beats, motion, scenes, screen_text, staging

LOG = logging.getLogger(__name__)


def run(story: dict, work: Path, vlm: VLM, workers: int = 6) -> None:
    """All deep passes over a perceived story, in place. A pass that fails is logged and the rest go on
    (lint reports what is missing); the scenes and beats calls are the spine and raise."""
    # the whole episode at a glance for scenes and beats: 24 shots a picture, half the pictures of the cast's sheets
    # (those tell faces apart); made again every run, so they always follow the shots
    sheets = contact_sheets(story["shots"], work, per_sheet=24, name="glance", fit=True)
    LOG.info("深度拆解：画风 + 分场 …")
    scenes.scenes(story, vlm, sheets)
    LOG.info("深度拆解：画面里的文字（招牌/屏幕/花字/水印）…")
    try:
        LOG.info("画面文字 %d 处", screen_text.screen_text(story, work, vlm, workers))
    except Exception as exc:  # e.g. OCR not installed: the breakdown goes on, lint says the step is missing
        LOG.warning("画面文字识别失败：%s", exc)
    for label, fn in (("机位角度和视线", lambda: staging.staging(story, work, vlm, workers)),
                      ("定格", lambda: motion.freezes(story, work)),
                      ("画面动法（静图推拉/局部动/全动画）", lambda: motion.motions(story, work))):
        LOG.info("深度拆解：%s …", label)
        try:
            LOG.info("%s：%s", label, fn())
        except Exception as exc:  # the breakdown goes on with less to go by
            LOG.warning("%s失败：%s", label, exc)
    LOG.info("深度拆解：戏剧节拍和逐镜看点 …")
    beats.beats(story, work, vlm, sheets)
