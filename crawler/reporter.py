"""进度输出与运行报告。

控制台按页打印进度；结束时输出汇总，并落两份文件：
    logs/report-<run_id>.md     人看的汇总
    logs/failures-<run_id>.csv  失败链接清单（方便逐条复查）
"""

from __future__ import annotations

import csv
import time
from dataclasses import dataclass, field
from pathlib import Path

from .cleaner import human_size
from .logger import get_logger, now_iso


@dataclass
class RunStats:
    pages_ok: int = 0
    pages_failed: int = 0
    items_seen: int = 0
    items_new: int = 0
    items_existing: int = 0
    details_ok: int = 0
    details_updated: int = 0
    details_unchanged: int = 0
    details_invalid: int = 0
    details_skipped: int = 0
    details_failed: int = 0
    media_downloaded: int = 0
    media_bytes: int = 0
    started_at: float = field(default_factory=time.monotonic)

    def as_dict(self) -> dict:
        data = {k: v for k, v in self.__dict__.items() if k != "started_at"}
        data["elapsed_seconds"] = round(self.elapsed, 1)
        return data

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self.started_at

    @property
    def elapsed_text(self) -> str:
        total = int(self.elapsed)
        h, rem = divmod(total, 3600)
        m, s = divmod(rem, 60)
        return f"{h:02d}:{m:02d}:{s:02d}"


class Reporter:
    def __init__(self, run_id: str, mode: str, target: str, log_dir: Path,
                 log=None):
        self.run_id = run_id
        self.mode = mode
        self.target = target
        self.log_dir = Path(log_dir)
        self.log = log or get_logger("run")
        self.stats = RunStats()

    # ------------------------------------------------------------ 进度
    def page_done(self, category: str, page: int, items: int, new: int,
                  detail: dict, pages_done: int, elapsed: float) -> None:
        self.stats.pages_ok += 1
        self.stats.items_seen += items
        self.stats.items_new += new
        self.log.info(
            "[页 %d] %s p%-3d 条目 %-3d 新增 %-3d | 详情 成功 %d 失效 %d 跳过 %d 失败 %d | %.1fs",
            pages_done, category, page, items, new,
            detail.get("ok", 0), detail.get("invalid", 0), detail.get("skipped", 0),
            detail.get("failed", 0), elapsed)

    def page_failed(self, category: str, page: int, reason: str) -> None:
        self.stats.pages_failed += 1
        self.log.error("[页] %s p%d 失败：%s", category, page, reason)

    def detail_tick(self, done: int, total: int, category: str) -> None:
        if total and (done % 10 == 0 or done == total):
            self.log.debug("  %s 详情进度 %d/%d", category, done, total)

    # ------------------------------------------------------------ 汇总
    def build_summary(self, storage_stats: dict, per_category: list[dict],
                      failures: list, http_stats: dict, archive_summary: str,
                      abort_reason: str = "", db_path: str = "",
                      limit_note: str = "") -> str:
        s = self.stats
        lines = []
        lines.append("=" * 62)
        lines.append(" 采集完成" if not abort_reason else " 采集中止（进度已保存，可 --resume 继续）")
        lines.append("=" * 62)
        lines.append(f" 运行 ID : {self.run_id}")
        lines.append(f" 模式    : {self.mode}   目标: {self.target}")
        lines.append(f" 耗时    : {s.elapsed_text}")
        if abort_reason:
            lines.append(f" 中止原因: {abort_reason}")
        if limit_note:
            lines.append(f" 数量限制: {limit_note}")
        lines.append("-" * 62)
        lines.append(f" 列表页  : 成功 {s.pages_ok} / 失败 {s.pages_failed}")
        lines.append(f" 条目    : 发现 {s.items_seen} | 新增 {s.items_new} | 已存在 {s.items_existing}")
        lines.append(f" 详情    : 成功 {s.details_ok} | 更新 {s.details_updated} | "
                     f"未变 {s.details_unchanged}")
        lines.append(f"           失效 {s.details_invalid} | 跳过 {s.details_skipped} | "
                     f"失败 {s.details_failed}")
        lines.append(f" 媒体    : 下载 {s.media_downloaded} 个 / {human_size(s.media_bytes)}")
        lines.append(f" 网络    : 请求 {http_stats.get('requests', 0)} 次 | "
                     f"重试 {http_stats.get('retries', 0)} | 风控 {http_stats.get('bans', 0)}")
        lines.append("-" * 62)
        by_status = storage_stats.get("by_status", {})
        lines.append(f" 数据库  : 共 {storage_stats.get('total', 0)} 条  "
                     f"（已爬 {by_status.get('已爬', 0)} / 待补爬 {by_status.get('待补爬', 0)} / "
                     f"失效 {by_status.get('失效', 0)} / 已跳过 {by_status.get('已跳过', 0)}）")
        lines.append(f"           软删除 {storage_stats.get('deleted', 0)} 条 | "
                     f"媒体记录 {storage_stats.get('media_linked', 0)} 条 | "
                     f"未解决失败 {storage_stats.get('open_failures', 0)} 条")

        if per_category:
            lines.append("-" * 62)
            lines.append(" 分类分布：")
            for row in per_category:
                detail = " ".join(f"{k} {v}" for k, v in row.items()
                                  if k not in ("category", "total"))
                lines.append(f"   {row['category']:<12} 共 {row['total']:<4} {detail}")

        lines.append("-" * 62)
        lines.append(f" 归档    : {archive_summary}")
        if db_path:
            lines.append(f" 数据库  : {db_path}")
        lines.append(f" 报告    : {self.log_dir / f'report-{self.run_id}.md'}")

        if failures:
            lines.append("-" * 62)
            lines.append(f" 失败链接（最近 {min(len(failures), 10)} 条，完整清单见 CSV）：")
            for row in failures[:10]:
                lines.append(f"   - [{row['stage']}] {row['url']}")
                lines.append(f"     {row['error'][:120]}")
        lines.append("=" * 62)
        return "\n".join(lines)

    # ------------------------------------------------------------ 落盘
    def write_reports(self, summary: str, storage_stats: dict, per_category: list[dict],
                      failures: list, http_stats: dict) -> tuple[Path, Path]:
        self.log_dir.mkdir(parents=True, exist_ok=True)
        report_path = self.log_dir / f"report-{self.run_id}.md"
        csv_path = self.log_dir / f"failures-{self.run_id}.csv"

        md = [f"# 采集报告 {self.run_id}", "",
              f"- 生成时间：{now_iso()}",
              f"- 模式：`{self.mode}`　目标：`{self.target}`",
              f"- 耗时：{self.stats.elapsed_text}",
              f"- 列表页：成功 {self.stats.pages_ok} / 失败 {self.stats.pages_failed}",
              f"- 条目：发现 {self.stats.items_seen}，新增 {self.stats.items_new}",
              f"- 详情：成功 {self.stats.details_ok}，失效 {self.stats.details_invalid}，"
              f"跳过 {self.stats.details_skipped}，失败 {self.stats.details_failed}",
              f"- 媒体：{self.stats.media_downloaded} 个 / {human_size(self.stats.media_bytes)}",
              f"- 请求：{http_stats.get('requests', 0)} 次，重试 {http_stats.get('retries', 0)}，"
              f"风控 {http_stats.get('bans', 0)}", ""]

        md.append("## 数据库状态\n")
        md.append("| 状态 | 数量 |")
        md.append("| --- | --- |")
        for status, count in sorted(storage_stats.get("by_status", {}).items()):
            md.append(f"| {status} | {count} |")
        md.append(f"| 合计 | {storage_stats.get('total', 0)} |")
        md.append("")

        if per_category:
            md.append("## 分类分布\n")
            md.append("| 分类 | 总数 | 明细 |")
            md.append("| --- | --- | --- |")
            for row in per_category:
                detail = "，".join(f"{k} {v}" for k, v in row.items()
                                  if k not in ("category", "total"))
                md.append(f"| {row['category']} | {row['total']} | {detail} |")
            md.append("")

        if failures:
            md.append("## 失败链接\n")
            md.append("| 阶段 | URL | 状态码 | 错误 |")
            md.append("| --- | --- | --- | --- |")
            for row in failures[:200]:
                md.append(f"| {row['stage']} | {row['url']} | {row['status_code'] or ''} | "
                          f"{str(row['error']).replace('|', '/')[:120]} |")
            md.append("")

        md.append("## 控制台汇总\n")
        md.append("```")
        md.append(summary)
        md.append("```")
        report_path.write_text("\n".join(md), encoding="utf-8")

        with csv_path.open("w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(["url", "stage", "status_code", "error", "created_at"])
            for row in failures:
                writer.writerow([row["url"], row["stage"], row["status_code"] or "",
                                 row["error"], row["created_at"]])
        return report_path, csv_path
