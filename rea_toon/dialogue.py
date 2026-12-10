"""Extract and render the dialogue script without building a shot analysis."""

from __future__ import annotations

import json
import logging
import re
from collections import Counter
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory

from . import lang, layout, media, subtitles
from .prompts import DIALOGUE_CAST_PROMPT, DIALOGUE_LINES_PROMPT, DIALOGUE_REVIEW_PROMPT
from .series import _label as episode_member
from .story import load, name_in
from .vlm import Pool, VLM, for_work

LOG = logging.getLogger(__name__)
_ = lang.part("script")

SCHEMA = "rea_toon.dialogue.v1"
CAST_SAMPLES = 24
PRIOR_CAST = 12
TEXT_BATCH = 100
REVIEW_BATCH = 6
REVIEW_LIMIT = 24
NARRATOR = subtitles.NARRATOR


def _read(path: Path) -> dict | list | None:
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    return None


def _save(path: Path, data: dict | list) -> None:
    layout.put_atomic(path, json.dumps(data, ensure_ascii=False, indent=2))


def _stamp(path: Path) -> list[int] | None:
    if not path.is_file():
        return None
    stat = path.stat()
    return [stat.st_size, stat.st_mtime_ns]


def _objects(answer, field: str) -> list[dict]:
    rows = answer.get(field) if isinstance(answer, dict) else None
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def _number(value) -> int | None:
    if type(value) is int or isinstance(value, str) and re.fullmatch(r"[0-9]{1,9}", value):
        return int(value)
    return None


def _label(value, size: int = 80) -> str:
    return " ".join(value.split())[:size] if isinstance(value, str) else ""


def _subtitle_rows(track: list[dict]) -> list[dict]:
    """Keep a subtitle at each occurrence, even when the same words recur later."""
    unique = {(x["start"], x["end"], x["text"]): x for x in track if x.get("text", "").strip() and not x.get("card")}
    return [{**x, "i": i, "speaker": None, "sure": False}
            for i, x in enumerate(sorted(unique.values(), key=lambda row: row["start"]), 1)]


def _frame(work: Path, row: dict, fraction: float) -> Path:
    start, end = row["start"], row["end"]
    # OCR can carry a subtitle through its final sampling interval.
    stop = max((start + end) / 2, end - 0.2)
    ms = round(1000 * (start + (stop - start) * fraction))
    source = layout.source(work)
    stamp = source.stat().st_mtime_ns
    path = layout.analysis(work, "dialogue_frames", f"{stamp}_{ms}.jpg")
    if not path.is_file():
        path.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=path.parent) as tmp:
            part = media.frame_at(source, ms / 1000, Path(tmp) / "frame.jpg")
            part.replace(path)
    return path


def _sample_cast(work: Path, rows: list[dict], known: dict[str, dict], vlm: VLM) -> tuple[dict, dict]:
    count = min(CAST_SAMPLES, len(rows))
    samples = [rows[i * (len(rows) - 1) // max(1, count - 1)] for i in range(count)]
    frames = {x["i"]: _frame(work, x, 0.5) for x in samples}
    tiles = [{"index": i, "frames": {"mid": layout.rel(p, work)}} for i, p in frames.items()]
    sheets = media.contact_sheets(tiles, work, name="dialogue_cast", fit=True)
    reference = [(i, c) for i, c in enumerate(known.values(), 1) if c.get("frame") and Path(c["frame"]).is_file()]
    refs = [{"index": i, "frames": {"mid": c["frame"]}} for i, c in reference]
    sheets += media.contact_sheets(refs, work, name="dialogue_prior", fit=True)
    reference_numbers = {c["id"]: i for i, c in reference}
    prior = "\n".join(f"{c['id']}|{c['name']}|{c['role']}|{c.get('appearance', '')}|{reference_numbers.get(c['id'], '-')}"
                      for c in known.values())
    prompt = DIALOGUE_CAST_PROMPT.format(known=prior or "（无）", samples="\n".join(_row(x) for x in samples))
    answer = vlm.ask_json(prompt, sheets, max_tokens=2400, prose=True)
    return answer, frames


def _characters(answer, frames: dict[int, Path], prefix: str, known: dict[str, dict]) -> dict[str, dict]:
    cast = {}
    for row in _objects(answer, "characters"):
        cid = _label(row.get("id"), 90)
        if cid in {"title", NARRATOR}:
            continue
        if cid not in known and not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", cid):
            continue
        frame = frames.get(_number(row.get("frame")))
        if cid in known:
            c = {**known[cid], "sample": _number(row.get("frame")) if frame else None}
        else:
            name, role = _label(row.get("name")), _label(row.get("role"))
            if not name and not role:
                continue
            c = {"id": f"{prefix}{cid}", "name": name or role, "role": role,
                 "sample": _number(row.get("frame")) if frame else None}
        if frame:
            c["frame"] = str(frame)
        if appearance := _label(row.get("appearance")):
            c["appearance"] = appearance
        cast.setdefault(cid, c)
    return cast


def _row(line: dict) -> str:
    return f"{line['i']}|{line['start']:.2f}–{line['end']:.2f}s|{_label(line['text'], 1000)}"


def _cast_text(cast: dict[str, dict]) -> str:
    return "\n".join(f"{cid}|{c['name']}|{c['role']}|{c.get('appearance', '')}|{c.get('sample') or '-'}"
                     for cid, c in cast.items()) or "（无）"


def _answers(answer, allowed: set[int]) -> dict[int, dict]:
    found, duplicates = {}, set()
    for item in _objects(answer, "lines"):
        i = _number(item.get("i"))
        if i in allowed:
            if i in found:
                duplicates.add(i)
            found[i] = item
    return {i: item for i, item in found.items() if i not in duplicates}


def _annotate(line: dict, item: dict, cast: dict[str, dict], *, revise: bool = False) -> None:
    speaker = item.get("speaker")
    if isinstance(speaker, str) and (speaker in cast or speaker in (NARRATOR, "title")):
        line.update(speaker=cast[speaker]["id"] if speaker in cast else speaker, sure=item.get("sure") is True)
    if revise and isinstance(item.get("text"), str):
        text = item["text"].strip()
        original = line["text"]
        if text and text != original and subtitles.similar_text(original, text) >= 0.6:
            line.setdefault("ocr", original)
            line["text"] = text


def _extract(work: Path, track: list[dict], known: dict[str, dict], ep: int, workers: int) -> dict:
    rows = _subtitle_rows(track)
    if not rows:
        raise RuntimeError(f"{work.name} 没有可用字幕，无法从画面提取台词")
    vlm = for_work(work)
    answer, frames = _sample_cast(work, rows, known, vlm)
    prefix = f"ep{ep}:"
    cast = _characters(answer, frames, prefix, known)
    # Previous characters can still speak off screen or in an unsampled line.
    for cid, c in known.items():
        cast.setdefault(cid, {**c, "sample": None})

    def assign(batch: list[dict]) -> dict[int, dict]:
        prompt = DIALOGUE_LINES_PROMPT.format(cast=_cast_text(cast), rows="\n".join(_row(x) for x in batch))
        return _answers(vlm.ask_json(prompt, [], max_tokens=12000), {x["i"] for x in batch})

    with Pool(workers) as pool:
        batches = [rows[i:i + TEXT_BATCH] for i in range(0, len(rows), TEXT_BATCH)]
        for result in pool.map(assign, batches):
            for i, item in result.items():
                _annotate(rows[i - 1], item, cast, revise=True)

    uncertain = [x for x in rows if not x["sure"]]
    uncertain.sort(key=lambda x: (x["speaker"] is not None, x["i"]))
    todo = uncertain[:REVIEW_LIMIT]
    candidates = {c["id"]: c for c in cast.values()}

    def review(batch: list[dict]) -> tuple[dict, dict]:
        tiles, refs = [], {}
        for line in batch:
            i = line["i"]
            fractions = (0.25, 0.8) if line["end"] - line["start"] >= 0.4 else (0.5,)
            images = [_frame(work, line, fraction) for fraction in fractions]
            refs[i] = images[0]
            tiles += [{"index": i, "frames": {"mid": layout.rel(p, work)}} for p in images]
        first = batch[0]["i"]
        sheets = media.contact_sheets(tiles, work, name=f"dialogue_review_{first:04d}", fit=True)
        lines = []
        for line in batch:
            i = line["i"]
            before = _label(rows[i - 2]["text"], 100) if i > 1 else ""
            after = _label(rows[i]["text"], 100) if i < len(rows) else ""
            lines.append(f"{_row(line)}|{line['speaker'] or '?'}|{before}|{after}")
        prompt = DIALOGUE_REVIEW_PROMPT.format(cast=_cast_text(candidates), rows="\n".join(lines))
        response = vlm.ask_json(prompt, sheets, max_tokens=1600, prose=True)
        extra = _characters(response, refs, f"{prefix}line{first}:", candidates)
        return {**extra, **candidates}, _answers(response, set(refs))

    if todo:
        with Pool(workers) as pool:
            batches = [todo[i:i + REVIEW_BATCH] for i in range(0, len(todo), REVIEW_BATCH)]
            for choices, result in pool.map(review, batches):
                for i, item in result.items():
                    if item.get("sure") is True:
                        _annotate(rows[i - 1], item, choices)
                cast.update({c["id"]: c for c in choices.values()})
    lines = [x for x in rows if x["speaker"] != "title" or not x["sure"]]
    if not lines:
        raise RuntimeError(f"{work.name} 的字幕只有标题或人名卡，没有可用台词")
    return {"characters": {c["id"]: c for c in cast.values()}, "lines": lines}


def _legacy(work: Path, ep: int, mapped: dict[str, dict]) -> dict | None:
    """Read attributed lines from an existing analysis without touching its source or lock."""
    if not layout.story(work).is_file():
        return None
    story = load(work)
    all_lines = subtitles.unique_lines(story, cards=True)
    lines = [x for x in all_lines if not x.get("card") and x.get("speaker") != "title" and x.get("text", "").strip()]
    if not lines or not (story.get("refined") or all(x.get("speaker") for x in lines)):
        return None
    said = "\n".join(x["text"] for x in lines)
    cards = "\n".join(x["text"] for x in all_lines if x.get("card"))
    cast = {}
    for c in story.get("characters") or []:
        old = c["id"]
        resolved = mapped.get(episode_member(ep, old))
        if not resolved:
            role = c.get("role") or ""
            resolved = {"id": f"ep{ep}:{old}", "name": name_in(c, said, cards) or role or old, "role": role}
        cast[old] = resolved
    for i, line in enumerate(lines, 1):
        cid = line.get("speaker")
        speaker = NARRATOR if cid == NARRATOR else cast.get(cid, {}).get("id")
        lines[i - 1] = {**line, "i": i, "speaker": speaker, "sure": bool(speaker) and not line.get("unsure")}
    return {"characters": {c["id"]: c for c in cast.values()}, "lines": lines}


def _episode(work: Path, ep: int, known: dict[str, dict] | None, mapped: dict[str, dict], use_vlm: bool, workers: int) -> dict:
    old = _legacy(work, ep, mapped)
    if old is not None:
        return old
    path = layout.analysis(work, "dialogue.json")
    source, subs = layout.source(work), layout.data(work, "subtitles.json")
    cached = _read(path)
    saved_inputs = (cached.get("inputs") or {}) if isinstance(cached, dict) else {}
    # Opening a specific episode can use the context its series already supplied.
    if known is None:
        known = saved_inputs.get("prior") or {}
    inputs = {"ep": ep, "lang": lang.of(work), "source": _stamp(source), "subtitles": _stamp(subs), "prior": known}
    if isinstance(cached, dict) and cached.get("schema") == SCHEMA and cached.get("lines"):
        if saved_inputs == inputs or (not use_vlm and saved_inputs.get("ep") == ep):
            return cached
    if not use_vlm:
        raise RuntimeError(f"{work.name} 没有已提取的说话人和台词，请先运行 analyze 或 series")
    if not source.is_file():
        raise RuntimeError(f"{work.name} 缺少原片，请用 --source 导入本地视频")
    track = _read(subs)
    if track is None:
        track = subtitles.extract(source)
        _save(subs, track)
        subtitles.to_srt(track, layout.data(work, "subtitles.srt"))
        inputs["subtitles"] = _stamp(subs)
    result = _extract(work, track, known, ep, workers)
    _save(path, {"schema": SCHEMA, "inputs": inputs, **result})
    return result


def _md(value: str) -> str:
    # The source is dialogue, not Markdown syntax.
    text = escape(" ".join(value.split()), quote=False)
    return re.sub(r"([\\\x60*_\[\]~|])", r"\\\1", text)


def _render(root: Path, title: str, episodes: list[tuple[int, dict]], is_series: bool) -> Path:
    cast = {}
    for episode_no, data in episodes:
        cast.update({cid: c for cid, c in data["characters"].items() if cid not in cast})
    spoken = dict.fromkeys(x["speaker"] for _, ep in episodes for x in ep["lines"] if x["sure"])
    names = {cid: c["name"] for cid, c in cast.items() if cid in spoken}
    if NARRATOR in spoken:
        names[NARRATOR] = _("旁白")
    counts = Counter(names.values())
    for cid, name in names.items():
        if counts[name] > 1 and cid != NARRATOR:
            names[cid] = f"{name} ({cid})"
    output = [f"# {_md(title)}", "", f"## {_('人物')}", ""]
    output += [f"- {_md(names[cid])}" + (f" — {_md(cast[cid]['role'])}"
               if cid in cast and cast[cid]["role"] not in ("", cast[cid]["name"]) else "")
               for cid in spoken if cid in names]
    if not names:
        output.append(_("暂无已确认的说话人"))
    output.append("")
    for ep, data in episodes:
        heading = _("第 {ep} 集").format(ep=ep) if is_series else _("台词")
        output += [f"## {heading}", ""]
        for line in data["lines"]:
            who = names.get(line["speaker"]) if line["sure"] else None
            if not who:
                who = _("说话人待确认（{time:.2f}s）").format(time=line["start"])
            output += [f"**{_md(who)}** ｜ {_md(line['text'])}", ""]
    return layout.put_atomic(layout.script_entry(root), "\n".join(output))


def write(root: Path, *, use_vlm: bool = True, workers: int = 6) -> Path:
    """Write one Markdown script for a single episode or the whole series."""
    if not layout.series(root).is_file():
        from .series import load as load_series
        parent = layout.series_of(root)
        ep = layout.episode_no(root) if parent else 1
        mapped = _series_cast(load_series(parent)) if parent else {}
        data = _episode(root, ep, None, mapped, use_vlm, workers)
        source = _read(layout.data(root, "source.json")) or {}
        return _render(root, source.get("title") or root.name, [(ep, data)], False)

    from . import series
    ser = series.load(root)
    mapped = _series_cast(ser)
    episodes, recent = [], {}
    for entry in series._chain(ser):
        ep, work = entry["ep"], root / entry["dir"]
        LOG.info("提取第 %d 集台词", ep)
        try:
            if use_vlm and not layout.story(work).is_file() and not layout.analysis(work, "dialogue.json").is_file():
                series._imported(root, ser, entry)
            data = _episode(work, ep, recent, mapped, use_vlm, workers)
        except (RuntimeError, ValueError, OSError) as exc:
            raise RuntimeError(f"第 {ep} 集的剧本未完成：{exc}") from exc
        episodes.append((ep, data))
        for cid in dict.fromkeys(x["speaker"] for x in data["lines"] if x["sure"]):
            if cid in data["characters"]:
                recent.pop(cid, None)
                recent[cid] = data["characters"][cid]
        recent = dict(list(recent.items())[-PRIOR_CAST:])
    if not episodes:
        raise RuntimeError(f"{root.name} 没有可提取台词的集")
    return _render(root, ser.get("title") or root.name, episodes, True)


def _series_cast(ser: dict) -> dict[str, dict]:
    return {member: {"id": f"series:{c['id']}", "name": c.get("name") or c.get("role") or c["id"],
                     "role": c.get("role") or ""}
            for c in ser.get("characters") or [] for member in c.get("members") or []}
