"""Manual-source status reporting.

Drive, local documents, ASR quarantine and STATUS.md are deliberately not
automated here; the handler only reports counts and concrete next steps.
"""

from __future__ import annotations

import re

from .base import SourceContext, SourceResult

STATUS_DATE_RE = re.compile(r"(?:核对|核對)日期\s*[：:]\s*(\d{4}-\d{2}-\d{2})")

GUIDANCE = (
    "Drive 讲义与 archive-transcripts 需人工确认新增文件后放入 snapshots/sources/drive/（保持 collection/ 只读）。",
    "本地杂项文档放入 snapshots/text/local/，并保留原始文件名以便生成稳定 work_id。",
    "ASR/OCR 缺口需人工转写或复核后放入 snapshots/transcripts/；quarantine 内文件不得视为原文。",
    "STATUS.md 由人工维护，本工具只读取核对日期，永不修改。",
)


class ManualSource:
    name = "manual"

    def __init__(self, context: SourceContext):
        self.context = context
        self.disk = context.disk

    def check(self) -> SourceResult:
        result = SourceResult(self.name, "check")
        result.details = self._counts()
        result.details["guidance"] = list(GUIDANCE)
        result.message = "手动来源仅报告状态；未自动下载或改写任何文件。"
        self.context.state.record_success(self.name, self.context.iso_now())
        return result

    def pull(self) -> SourceResult:
        result = SourceResult(self.name, "pull", status="manual_required")
        result.details = self._counts()
        result.details["guidance"] = list(GUIDANCE)
        result.message = "manual_required: " + " ".join(GUIDANCE)
        self.context.state.record_success(self.name, self.context.iso_now())
        return result

    def _counts(self) -> dict:
        drive_files = self.disk.list_relative_files(
            "sources/drive/text", "*.txt", recursive=True
        )
        drive_transcript_files = self.disk.list_relative_files(
            "sources/drive/archive-transcripts", "*"
        )
        drive_groups = {
            match.group(1)
            for relative in drive_transcript_files
            if (match := re.match(r"^(\d{5})-0[123]\.(?:srt|str|txt|md)$", relative.rsplit("/", 1)[-1], re.I))
        }
        local_files = self.disk.list_relative_files(
            "text/local", "*.txt", recursive=True
        )
        quarantine_files = self.disk.list_relative_files(
            "transcripts/quarantine", "*", recursive=True
        )
        status_path = self.context.source_dir / "STATUS.md"
        status_text = ""
        if status_path.is_file():
            status_text = status_path.read_text(encoding="utf-8", errors="replace")
        match = STATUS_DATE_RE.search(status_text)
        return {
            "drive_text_files": len(drive_files),
            "drive_transcript_groups": len(drive_groups),
            "local_text_files": len(local_files),
            "local_asr_dirs": len(self.disk.list_dirs("transcripts/local-asr")),
            "podcast_asr_dirs": len(self.disk.list_dirs("transcripts/podcast-asr")),
            "quarantine_files": len(quarantine_files),
            "status_checked_date": match.group(1) if match else None,
            "status_file": str(status_path),
        }
