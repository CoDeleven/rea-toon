"""Visual style and continuous scenes."""

from __future__ import annotations

from pathlib import Path

from ..prompts import SCENES_PROMPT
from ..story import cast_lines, shot_table
from ..vlm import VLM


def _fix_scenes(scenes: list[dict], n: int) -> list[dict]:
    """Scenes as given by the model, made into ordered, gap-free, non-overlapping ranges over shots 1..n."""
    out, nxt = [], 1
    for sc in sorted((s for s in scenes if isinstance(s.get("shots"), list) and len(s["shots"]) == 2),
                     key=lambda s: int(s["shots"][0])):
        a, b = max(int(sc["shots"][0]), nxt), min(int(sc["shots"][1]), n)
        if b < a:
            continue
        if a > nxt and out:  # a gap: the previous scene runs on
            out[-1]["shots"][1] = a - 1
        elif a > nxt:
            a = 1
        out.append({**sc, "shots": [a, b]})
        nxt = b + 1
    if not out:
        return [{"id": "S1", "shots": [1, n], "location": "", "time": "", "present": []}]
    out[-1]["shots"][1] = n
    for k, sc in enumerate(out, 1):
        sc["id"] = f"S{k}"
    return out


def scenes(story: dict, vlm: VLM, sheets: list[Path]) -> int:
    """Read the style and scene boundaries from the contact sheets."""
    r = vlm.ask_json(SCENES_PROMPT.format(summary=story.get("summary", ""), cast=cast_lines(story), table=shot_table(story)),
                     sheets, max_tokens=12000, timeout=400, prose=True)
    found = _fix_scenes(r.get("scenes") or [], len(story["shots"]))
    story["breakdown"] = {"version": 1, "style_bible": r.get("style_bible") or {}, "scenes": found}
    return len(found)
