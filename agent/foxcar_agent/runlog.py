"""Run directory for later distillation: one JSON per step plus the images.

Layout::

    <log_dir>/<YYYYmmdd-HHMMSS>_<hash>/
        meta.json              instruction, system prompt, tools, config (no API key)
        obs_000_raw.jpg        camera frame as received
        obs_000_annotated.jpg  what the model saw
        step_001.json          observation, response (incl. reasoning_content), tool calls,
                               validation, skill results, timings, usage, cost
        summary.json           outcome, totals
        conversation.json      full message list, images replaced by file names
"""

from __future__ import annotations

import copy
import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any


def redact_messages(messages: list[dict[str, Any]], image_files: dict[str, str]) -> list[dict[str, Any]]:
    """Deep copy with ``data:`` image URLs replaced by their file name (or a size note)."""
    out = copy.deepcopy(messages)
    for msg in out:
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict) or part.get("type") != "image_url":
                continue
            image = part.get("image_url") or {}
            url = image.get("url", "")
            if url.startswith("data:"):
                image["url"] = image_files.get(url) or f"<inline image, {len(url)} chars>"
    return out


class RunLogger:
    def __init__(self, root: Path, instruction: str, meta: dict[str, Any]) -> None:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        digest = hashlib.sha1(instruction.encode("utf-8")).hexdigest()[:6]
        base = Path(root) / f"{stamp}_{digest}"
        path = base
        n = 2
        while path.exists():
            path = base.with_name(f"{base.name}-{n}")
            n += 1
        path.mkdir(parents=True)
        self.dir = path
        self.write_json("meta.json", {"instruction": instruction, "started": datetime.now().astimezone().isoformat(), **meta})

    def write_json(self, name: str, data: Any) -> Path:
        target = self.dir / name
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        tmp.replace(target)
        return target

    def save_image(self, name: str, data: bytes) -> str:
        (self.dir / name).write_bytes(data)
        return name

    def write_step(self, step: int, record: dict[str, Any]) -> Path:
        return self.write_json(f"step_{step:03d}.json", record)
