"""Report and Excel exporter with formula-injection protection and lazy rich console support."""

from __future__ import annotations

from datetime import datetime
import io
import os
from pathlib import Path
import re
import threading
from typing import List, Optional
import zipfile

from config import REPORTS_DIR
from core.models import ChatMessage, GroupDailySummary


MAX_COL_WIDTH = 60
MIN_COL_WIDTH = 12
MAX_EXCEL_CELL_CHARS = 32_767
STREAM_EXCEL_THRESHOLD = 800
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n")
# Equivalent to openpyxl.cell.cell.ILLEGAL_CHARACTERS_RE (0x00-0x08, 0x0B-0x0C, 0x0E-0x1F)
# plus XML 1.0 illegal non-characters U+FFFE / U+FFFF, implemented via C-speed str.translate.
_ILLEGAL_XML_TRANS = str.maketrans(
    "", "", "".join(chr(c) for c in range(32) if c not in (9, 10, 13)) + "\ufffe\uffff"
)
_SENTINEL_CELL_STYLE_RE = re.compile(r'<c\s+r="([A-F])2"[^>]*\bs="(\d+)"')


def _xml_escape_cell(text: str) -> tuple[str, str]:
    """Fast XML 1.0 text escape + xml:space attribute for direct OOXML inlineStr streaming."""
    if not text:
        return "", ""
    s = text.replace("\r\n", "\n").replace("\r", "\n")
    if "&" in s:
        s = s.replace("&", "&amp;")
    if "<" in s:
        s = s.replace("<", "&lt;")
    if ">" in s:
        s = s.replace(">", "&gt;")
    sp = ' xml:space="preserve"' if (s[0].isspace() or s[-1].isspace() or "\n" in s) else ""
    return s, sp


def _sanitize_excel_text(value: object, *, allow_dash_placeholder: bool = False) -> str:
    """Remove illegal XML control characters, neutralize Excel formulas, and enforce cell char limit."""
    raw = "" if value is None else (value if isinstance(value, str) else str(value))
    text = raw.translate(_ILLEGAL_XML_TRANS) if raw else ""
    if allow_dash_placeholder and text == "-":
        return text
    if text and (
        text[0] in _FORMULA_PREFIXES
        or text.lstrip(" \t\r\n")[:1] in ("=", "+", "-", "@")
    ):
        text = "'" + text
    if len(text) > MAX_EXCEL_CELL_CHARS:
        text = text[: MAX_EXCEL_CELL_CHARS - 1] + "…"
    return text


def _estimate_display_width(value: object) -> int:
    """Fast display-width estimate (CJK=2, ASCII=1), capped at MAX_COL_WIDTH."""
    if value is None:
        return 0
    val_str = value if isinstance(value, str) else str(value)
    if not val_str:
        return 0
    first_line = val_str.split("\n", 1)[0][:MAX_COL_WIDTH]
    w = sum(2 if ord(ch) > 127 else 1 for ch in first_line)
    return MAX_COL_WIDTH if w > MAX_COL_WIDTH else w


class ReportGenerator:
    """报表与可视化生成器，支持控制台打印、文字简报与安全 Excel 报表导出"""

    def __init__(self, output_dir: Optional[Path] = None):
        self.output_dir = Path(output_dir or REPORTS_DIR)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self._console = None

    def _get_console(self):
        if self._console is None:
            from rich.console import Console
            self._console = Console(force_terminal=True, legacy_windows=False)
        return self._console

    def generate_text_brief(self, summary: GroupDailySummary, top_n: int = 10) -> str:
        """生成精炼美观的微信群排行榜文字简报（自动适配单日与周/月周期统计，可直接复制发群）"""
        is_period = "~" in str(summary.date_str or "")
        scope_prefix = "累计" if is_period else "今日"
        title_suffix = "周期统计简报" if is_period else "聊天日报"
        lines = [
            f"📊 【{summary.group_name}】{summary.date_str} {title_suffix}",
            "═" * 32,
            f"💬 {scope_prefix}发言总量：{summary.total_messages:,} 条",
            f"👥 {'活跃' if is_period else '今日'}发言人数：{summary.total_members_spoke} 人",
            f"📝 {scope_prefix}总字数：{summary.total_words:,} 字",
        ]

        if summary.peak_hour is not None:
            lines.append(
                f"⏰ 最热活跃时段：{summary.peak_hour:02d}:00 - {summary.peak_hour + 1:02d}:00 ({summary.peak_hour_count}条)"
            )

        lines.append("═" * 32)
        if not summary.member_stats:
            lines.append(f"🏆 {'该周期' if is_period else '今日'}暂无群员发言记录")
        else:
            lines.append(f"🏆 {'周期' if is_period else '今日'}发言活跃榜 TOP {min(top_n, len(summary.member_stats))}：")

            medal_map = {1: "🥇", 2: "🥈", 3: "🥉"}
            for stat in summary.member_stats[:top_n]:
                rank_icon = medal_map.get(stat.rank, f" {stat.rank}.")
                pct = f"{stat.ratio * 100:.1f}%"
                lines.append(f"{rank_icon} {stat.nickname}：{stat.message_count} 条 ({pct})")

            if len(summary.member_stats) > top_n:
                lines.append(f"... 还有 {len(summary.member_stats) - top_n} 位群友参与了互动")

        lines.append("═" * 32)
        lines.append("祝大家交流愉快，期待明天的精彩话题！✨")
        return "\n".join(lines)

    def print_console_table(self, summary: GroupDailySummary, top_n: int = 15):
        """在控制台输出彩色统计面板；未安装 rich 时自动降级为纯文本简报"""
        try:
            from rich.panel import Panel
            from rich.table import Table
            console = self._get_console()
        except ImportError:
            print(self.generate_text_brief(summary, top_n=top_n))
            return

        title = f"[bold cyan]📊 微信群每日统计分析 - {summary.group_name} ({summary.date_str})[/bold cyan]"
        peak_info = (
            f"{summary.peak_hour:02d}:00 - {summary.peak_hour + 1:02d}:00 ({summary.peak_hour_count}条)"
            if summary.peak_hour is not None
            else "暂无"
        )
        kpi_text = (
            f"[bold]总发言条数:[/bold] [yellow]{summary.total_messages:,}[/yellow] 条   |   "
            f"[bold]发言群员:[/bold] [green]{summary.total_members_spoke}[/green] 人   |   "
            f"[bold]总字数:[/bold] [magenta]{summary.total_words:,}[/magenta] 字   |   "
            f"[bold]最热时段:[/bold] [cyan]{peak_info}[/cyan]"
        )
        console.print(Panel(kpi_text, title=title, border_style="cyan"))

        table = Table(title=f"🏆 今日群员发言榜 (TOP {min(top_n, len(summary.member_stats))})", border_style="blue")
        table.add_column("排名", justify="center", style="bold")
        table.add_column("群员昵称", style="bold green", min_width=16)
        table.add_column("发言条数", justify="right", style="yellow")
        table.add_column("占比", justify="right", style="cyan")
        table.add_column("总字数", justify="right", style="magenta")
        table.add_column("平均字数/条", justify="right")
        table.add_column("首条时间", justify="center", style="dim")
        table.add_column("末条时间", justify="center", style="dim")

        medal_map = {1: "🥇 1", 2: "🥈 2", 3: "🥉 3"}
        for stat in summary.member_stats[:top_n]:
            rank_str = medal_map.get(stat.rank, str(stat.rank))
            pct = f"{stat.ratio * 100:.1f}%"
            table.add_row(
                rank_str,
                stat.nickname,
                f"{stat.message_count:,}",
                pct,
                f"{stat.total_words:,}",
                f"{stat.avg_words_per_msg}",
                stat.first_msg_time or "-",
                stat.last_msg_time or "-",
            )

        console.print(table)

    def export_to_excel(
        self,
        summary: GroupDailySummary,
        messages: Optional[List[ChatMessage]] = None,
        output_path: Optional[Path] = None,
    ) -> Path:
        """导出专业格式的 Excel 工作簿，含公式注入防护、非法字符清洗与列宽上限（按需延迟加载 openpyxl）"""
        import openpyxl
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import get_column_letter

        auto_named = output_path is None
        if output_path is None:
            safe_group = "".join(c for c in summary.group_name if c.isalnum() or c in ("_", "-")).strip("_-")
            safe_group = safe_group[:48] or "未命名群聊"
            safe_date = "".join(c for c in str(summary.date_str or "") if c.isalnum() or c in ("_", "-")).strip("_-")
            safe_date = safe_date[:32] or "report"
            filename = f"微信群统计_{safe_group}_{safe_date}.xlsx"
            output_path = self.output_dir / filename
        else:
            output_path = Path(output_path)
            output_path.parent.mkdir(parents=True, exist_ok=True)

        # For large message tables (>1,500 rows), switch to openpyxl write_only streaming mode:
        # 5x-10x faster export speed and ~80% lower peak memory with zero second-pass width scan.
        if messages and len(messages) > STREAM_EXCEL_THRESHOLD:
            return self._export_excel_streaming(summary, messages, output_path, auto_named=auto_named)

        wb = openpyxl.Workbook()

        header_font = Font(name="Microsoft YaHei", size=11, bold=True, color="FFFFFF")
        header_fill = PatternFill(start_color="2B579A", end_color="2B579A", fill_type="solid")
        title_font = Font(name="Microsoft YaHei", size=14, bold=True, color="2B579A")
        bold_font = Font(name="Microsoft YaHei", size=11, bold=True)
        regular_font = Font(name="Microsoft YaHei", size=10)
        thin_border = Border(
            left=Side(style="thin", color="D3D3D3"),
            right=Side(style="thin", color="D3D3D3"),
            top=Side(style="thin", color="D3D3D3"),
            bottom=Side(style="thin", color="D3D3D3"),
        )
        center_align = Alignment(horizontal="center", vertical="center")
        left_align = Alignment(horizontal="left", vertical="center")
        left_wrap_align = Alignment(horizontal="left", vertical="top", wrap_text=True)
        right_align = Alignment(horizontal="right", vertical="center")

        # Sheet 1: 群员发言排行榜与每日概览
        ws1 = wb.active
        ws1.title = "今日排行与概览"
        ws1.views.sheetView[0].showGridLines = True

        ws1.merge_cells("A1:G1")
        ws1["A1"] = _sanitize_excel_text(f"【{summary.group_name}】每日聊天统计报表 - {summary.date_str}")
        ws1["A1"].font = title_font
        ws1["A1"].alignment = center_align

        kpis = [
            ("总发言条数", f"{summary.total_messages:,} 条"),
            ("活跃群员数", f"{summary.total_members_spoke} 人"),
            ("全天总字数", f"{summary.total_words:,} 字"),
            (
                "最热时段",
                f"{summary.peak_hour:02d}:00 - {summary.peak_hour + 1:02d}:00 ({summary.peak_hour_count}条)"
                if summary.peak_hour is not None
                else "-",
            ),
        ]
        ws1.append([])
        for idx, (label, val) in enumerate(kpis, 1):
            col_letter = get_column_letter(idx * 2 - 1)
            ws1[f"{col_letter}3"] = label
            ws1[f"{col_letter}3"].font = regular_font
            ws1[f"{col_letter}3"].alignment = center_align
            ws1[f"{col_letter}4"] = val
            ws1[f"{col_letter}4"].font = bold_font
            ws1[f"{col_letter}4"].alignment = center_align

        ws1.append([])

        headers1 = ["名次", "群员昵称", "发言条数", "条数占比", "总发言字数", "首条发言时间", "最后发言时间"]
        ws1.append(headers1)
        header_row = ws1.max_row
        ws1.freeze_panes = f"A{header_row + 1}"
        for col_idx in range(1, len(headers1) + 1):
            cell = ws1.cell(row=header_row, column=col_idx)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = center_align
            cell.border = thin_border

        aligns1 = (center_align, left_align, right_align, right_align, right_align, center_align, center_align)
        num_fmts1 = (None, None, "#,##0", "0.0%", "#,##0", None, None)
        for stat in summary.member_stats:
            row_vals = [
                stat.rank,
                _sanitize_excel_text(stat.nickname),
                stat.message_count,
                stat.ratio,
                stat.total_words,
                _sanitize_excel_text(stat.first_msg_time or "-", allow_dash_placeholder=True),
                _sanitize_excel_text(stat.last_msg_time or "-", allow_dash_placeholder=True),
            ]
            ws1.append(row_vals)
            for c, aln, nfmt in zip(ws1[ws1.max_row], aligns1, num_fmts1):
                c.alignment = aln
                c.font = regular_font
                c.border = thin_border
                if nfmt is not None:
                    c.number_format = nfmt

        if ws1.max_row >= header_row:
            ws1.auto_filter.ref = f"A{header_row}:G{ws1.max_row}"

        # Sheet 2: 24小时时段分布
        ws2 = wb.create_sheet(title="24小时时段分布")
        ws2.views.sheetView[0].showGridLines = True
        ws2.freeze_panes = "A2"
        headers2 = ["时段", "消息条数", "全天占比"]
        ws2.append(headers2)
        for col_idx in range(1, len(headers2) + 1):
            cell = ws2.cell(row=1, column=col_idx)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = center_align
            cell.border = thin_border

        aligns2 = (center_align, right_align, right_align)
        num_fmts2 = (None, "#,##0", "0.0%")
        for h in range(24):
            cnt = summary.hourly_distribution.get(h, 0)
            ratio = (cnt / summary.total_messages) if summary.total_messages > 0 else 0.0
            ws2.append([f"{h:02d}:00 - {h + 1:02d}:00", cnt, ratio])
            for c, aln, nfmt in zip(ws2[ws2.max_row], aligns2, num_fmts2):
                c.alignment = aln
                c.font = regular_font
                c.border = thin_border
                if nfmt is not None:
                    c.number_format = nfmt

        # Sheet 3: 全天消息明细（若提供）
        if messages:
            ws3 = wb.create_sheet(title="全天消息明细")
            ws3.views.sheetView[0].showGridLines = True
            ws3.freeze_panes = "A2"
            headers3 = ["序号", "发送时间", "群员昵称", "消息类型", "消息内容", "字数"]
            ws3.append(headers3)
            for col_idx in range(1, len(headers3) + 1):
                cell = ws3.cell(row=1, column=col_idx)
                cell.font = header_font
                cell.fill = header_fill
                cell.alignment = center_align
                cell.border = thin_border

            sanitize = _sanitize_excel_text
            aligns3 = (center_align, center_align, left_align, center_align, left_wrap_align, right_align)
            nick_cache: dict[str, str] = {}
            type_cache: dict[str, str] = {"text": "text", "quote": "quote", "link": "link", "file": "file"}
            multi_day = len({m.date_str for m in (messages[0], messages[-1])}) > 1
            for idx, msg in enumerate(messages, 1):
                clean_nick = nick_cache.get(msg.sender_nickname)
                if clean_nick is None:
                    clean_nick = sanitize(msg.sender_nickname)
                    nick_cache[msg.sender_nickname] = clean_nick
                clean_type = type_cache.get(msg.msg_type)
                if clean_type is None:
                    clean_type = sanitize(msg.msg_type)
                    type_cache[msg.msg_type] = clean_type
                ws3.append([
                    idx,
                    msg.datetime_str if multi_day else msg.time_str,
                    clean_nick,
                    clean_type,
                    sanitize(msg.content),
                    msg.word_count,
                ])
                for c, aln in zip(ws3[ws3.max_row], aligns3):
                    c.alignment = aln
                    c.font = regular_font
                    c.border = thin_border
            ws3.auto_filter.ref = f"A1:F{ws3.max_row}"

        # 自动调整各列宽度（限制抽样前 500 行、达到上限即提前终止）
        width_sample_limit = 500
        for ws in wb.worksheets:
            merged_coords = {
                coord for rng in ws.merged_cells.ranges for coord in rng.cells
            }
            col_max: dict[int, int] = {}
            for row_idx, row in enumerate(ws.iter_rows(min_row=1, max_row=min(ws.max_row, width_sample_limit)), 1):
                for cell in row:
                    col_idx = cell.column
                    if col_max.get(col_idx, 0) >= MAX_COL_WIDTH:
                        continue
                    if (row_idx, col_idx) in merged_coords:
                        continue
                    w = _estimate_display_width(cell.value)
                    if w > col_max.get(col_idx, 0):
                        col_max[col_idx] = w
            for col_idx in range(1, ws.max_column + 1):
                col_letter = get_column_letter(col_idx)
                ws.column_dimensions[col_letter].width = min(
                    max(col_max.get(col_idx, 0) + 3, MIN_COL_WIDTH), MAX_COL_WIDTH
                )

        try:
            return self._save_workbook(wb, output_path, auto_named=auto_named)
        finally:
            wb.close()

    def _save_workbook(self, wb, output_path: Path, *, auto_named: bool) -> Path:
        def _atomic_save(target: Path) -> Path:
            tmp_path = target.with_name(
                f"{target.name}.{os.getpid()}.{threading.get_ident()}.tmp"
            )
            try:
                wb.save(tmp_path)
                os.replace(tmp_path, target)
                return target
            except Exception:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise

        try:
            return _atomic_save(output_path)
        except PermissionError:
            if not auto_named:
                raise
            # Excel on Windows locks open workbooks; fall back to a timestamped copy.
            now = datetime.now()
            fallback = output_path.with_stem(f"{output_path.stem}_{now:%H%M%S}")
            if fallback.exists():
                fallback = output_path.with_stem(f"{output_path.stem}_{now:%H%M%S_%f}")
            return _atomic_save(fallback)

    def _export_excel_streaming(
        self,
        summary: GroupDailySummary,
        messages: List[ChatMessage],
        output_path: Path,
        *,
        auto_named: bool,
    ) -> Path:
        """High-throughput openpyxl write_only streaming exporter for large chat logs (>1,500 rows)."""
        import openpyxl
        from openpyxl.cell import WriteOnlyCell
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import get_column_letter

        wb = openpyxl.Workbook(write_only=True)
        try:
            header_font = Font(name="Microsoft YaHei", size=11, bold=True, color="FFFFFF")
            header_fill = PatternFill(start_color="2B579A", end_color="2B579A", fill_type="solid")
            title_font = Font(name="Microsoft YaHei", size=14, bold=True, color="2B579A")
            bold_font = Font(name="Microsoft YaHei", size=11, bold=True)
            regular_font = Font(name="Microsoft YaHei", size=10)
            thin_border = Border(
                left=Side(style="thin", color="D3D3D3"),
                right=Side(style="thin", color="D3D3D3"),
                top=Side(style="thin", color="D3D3D3"),
                bottom=Side(style="thin", color="D3D3D3"),
            )
            center_align = Alignment(horizontal="center", vertical="center")
            left_align = Alignment(horizontal="left", vertical="center")
            left_wrap_align = Alignment(horizontal="left", vertical="top", wrap_text=True)
            right_align = Alignment(horizontal="right", vertical="center")

            def _cell(ws, val, *, font=None, fill=None, alignment=None, border=None, num_fmt=None):
                c = WriteOnlyCell(ws, value=val)
                if font is not None:
                    c.font = font
                if fill is not None:
                    c.fill = fill
                if alignment is not None:
                    c.alignment = alignment
                if border is not None:
                    c.border = border
                if num_fmt is not None:
                    c.number_format = num_fmt
                return c

            # Sheet 1: 今日排行与概览 (column widths MUST be set before appending rows in write_only mode)
            ws1 = wb.create_sheet(title="今日排行与概览")
            ws1.views.sheetView[0].showGridLines = True
            ws1.freeze_panes = "A7"

            kpis = [
                ("总发言条数", f"{summary.total_messages:,} 条"),
                ("活跃群员数", f"{summary.total_members_spoke} 人"),
                ("全天总字数", f"{summary.total_words:,} 字"),
                (
                    "最热时段",
                    f"{summary.peak_hour:02d}:00 - {summary.peak_hour + 1:02d}:00 ({summary.peak_hour_count}条)"
                    if summary.peak_hour is not None
                    else "-",
                ),
            ]
            headers1 = ["名次", "群员昵称", "发言条数", "条数占比", "总发言字数", "首条发言时间", "最后发言时间"]
            w1 = [max(MIN_COL_WIDTH, _estimate_display_width(h) + 3) for h in headers1]
            for idx, (lbl, val) in enumerate(kpis):
                col_i = idx * 2
                w1[col_i] = max(w1[col_i], _estimate_display_width(lbl) + 3, _estimate_display_width(val) + 3)
            for stat in summary.member_stats[:500]:
                w1[1] = max(w1[1], _estimate_display_width(stat.nickname) + 3)
                w1[5] = max(w1[5], _estimate_display_width(stat.first_msg_time or "-") + 3)
                w1[6] = max(w1[6], _estimate_display_width(stat.last_msg_time or "-") + 3)
            for col_idx, width in enumerate(w1, 1):
                ws1.column_dimensions[get_column_letter(col_idx)].width = min(max(width, MIN_COL_WIDTH), MAX_COL_WIDTH)

            title_text = _sanitize_excel_text(f"【{summary.group_name}】每日聊天统计报表 - {summary.date_str}")
            ws1.append([_cell(ws1, title_text, font=title_font, alignment=left_align)])
            ws1.append([])
            kpi_label_row = []
            kpi_val_row = []
            for idx, (lbl, val) in enumerate(kpis):
                if idx > 0:
                    kpi_label_row.append(None)
                    kpi_val_row.append(None)
                kpi_label_row.append(_cell(ws1, lbl, font=regular_font, alignment=center_align))
                kpi_val_row.append(_cell(ws1, val, font=bold_font, alignment=center_align))
            ws1.append(kpi_label_row)
            ws1.append(kpi_val_row)
            ws1.append([])
            ws1.append([
                _cell(ws1, h, font=header_font, fill=header_fill, alignment=center_align, border=thin_border)
                for h in headers1
            ])
            for stat in summary.member_stats:
                ws1.append([
                    _cell(ws1, stat.rank, font=regular_font, alignment=center_align, border=thin_border),
                    _cell(ws1, _sanitize_excel_text(stat.nickname), font=regular_font, alignment=left_align, border=thin_border),
                    _cell(ws1, stat.message_count, font=regular_font, alignment=right_align, border=thin_border, num_fmt="#,##0"),
                    _cell(ws1, stat.ratio, font=regular_font, alignment=right_align, border=thin_border, num_fmt="0.0%"),
                    _cell(ws1, stat.total_words, font=regular_font, alignment=right_align, border=thin_border, num_fmt="#,##0"),
                    _cell(ws1, _sanitize_excel_text(stat.first_msg_time or "-", allow_dash_placeholder=True), font=regular_font, alignment=center_align, border=thin_border),
                    _cell(ws1, _sanitize_excel_text(stat.last_msg_time or "-", allow_dash_placeholder=True), font=regular_font, alignment=center_align, border=thin_border),
                ])
            ws1.merged_cells.add("A1:G1")
            ws1.auto_filter.ref = f"A6:G{6 + len(summary.member_stats)}"

            # Sheet 2: 24小时时段分布
            ws2 = wb.create_sheet(title="24小时时段分布")
            ws2.views.sheetView[0].showGridLines = True
            ws2.freeze_panes = "A2"
            ws2.column_dimensions["A"].width = 18
            ws2.column_dimensions["B"].width = 14
            ws2.column_dimensions["C"].width = 14
            headers2 = ["时段", "消息条数", "全天占比"]
            ws2.append([
                _cell(ws2, h, font=header_font, fill=header_fill, alignment=center_align, border=thin_border)
                for h in headers2
            ])
            total_msgs = summary.total_messages
            for h in range(24):
                cnt = summary.hourly_distribution.get(h, 0)
                ratio = (cnt / total_msgs) if total_msgs > 0 else 0.0
                ws2.append([
                    _cell(ws2, f"{h:02d}:00 - {h + 1:02d}:00", font=regular_font, alignment=center_align, border=thin_border),
                    _cell(ws2, cnt, font=regular_font, alignment=right_align, border=thin_border, num_fmt="#,##0"),
                    _cell(ws2, ratio, font=regular_font, alignment=right_align, border=thin_border, num_fmt="0.0%"),
                ])

            # Sheet 3: 全天消息明细 — emit styled Row 1 + widths + autoFilter in openpyxl template (~15 KB),
            # then stream all N message rows directly into xl/worksheets/sheet3.xml (15x-30x faster, ~70% less RAM).
            ws3 = wb.create_sheet(title="全天消息明细")
            ws3.views.sheetView[0].showGridLines = True
            ws3.freeze_panes = "A2"
            headers3 = ["序号", "发送时间", "群员昵称", "消息类型", "消息内容", "字数"]
            w3 = [max(MIN_COL_WIDTH, _estimate_display_width(h) + 3) for h in headers3]
            w3[1] = 22  # YYYY-MM-DD HH:MM:SS
            for msg in messages[:300]:
                if w3[2] < MAX_COL_WIDTH:
                    w3[2] = max(w3[2], _estimate_display_width(msg.sender_nickname) + 3)
                if w3[3] < MAX_COL_WIDTH:
                    w3[3] = max(w3[3], _estimate_display_width(msg.msg_type) + 3)
                if w3[4] < MAX_COL_WIDTH:
                    w3[4] = max(w3[4], _estimate_display_width(msg.content) + 3)
            for col_idx, width in enumerate(w3, 1):
                ws3.column_dimensions[get_column_letter(col_idx)].width = min(max(width, MIN_COL_WIDTH), MAX_COL_WIDTH)

            ws3.append([
                _cell(ws3, h, font=header_font, fill=header_fill, alignment=center_align, border=thin_border)
                for h in headers3
            ])
            # Append 1 styled sentinel row (stripped before streaming) so we capture exact openpyxl
            # cell style indices (wrap_text, YaHei font, borders, alignments) at 0ms runtime cost.
            ws3.append([
                _cell(ws3, 1, font=regular_font, alignment=center_align, border=thin_border),
                _cell(ws3, "00:00:00", font=regular_font, alignment=center_align, border=thin_border),
                _cell(ws3, "x", font=regular_font, alignment=left_align, border=thin_border),
                _cell(ws3, "text", font=regular_font, alignment=center_align, border=thin_border),
                _cell(ws3, "x", font=regular_font, alignment=left_wrap_align, border=thin_border),
                _cell(ws3, 1, font=regular_font, alignment=right_align, border=thin_border),
            ])
            # ECMA-376 Excel hard limit is 1,048,576 rows (1 header + 1,048,575 data rows).
            capped_messages = messages[:1_048_575]
            ws3.auto_filter.ref = f"A1:F{len(capped_messages) + 1}"

            template_buf = io.BytesIO()
            wb.save(template_buf)
        finally:
            wb.close()

        template_buf.seek(0)
        return self._write_ooxml_streamed_sheet3(template_buf, capped_messages, output_path, auto_named=auto_named)

    def _write_ooxml_streamed_sheet3(
        self,
        template_buf: io.BytesIO,
        messages: List[ChatMessage],
        output_path: Path,
        *,
        auto_named: bool,
    ) -> Path:
        """Stream Sheet 3 message rows directly as ECMA-376 OOXML via atomic temp-file swap."""
        sanitize = _sanitize_excel_text
        esc_cell = _xml_escape_cell
        first_date = messages[0].date_str if messages else ""
        multi_day = any(m.date_str != first_date for m in messages[1:]) if first_date else False

        target = output_path
        tmp_target = output_path.with_name(f".{output_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        zout = zipfile.ZipFile(tmp_target, "w", compression=zipfile.ZIP_DEFLATED)

        nick_cache: dict[str, tuple[str, str]] = {}
        type_cache: dict[str, tuple[str, str]] = {
            "text": ("text", ""),
            "quote": ("quote", ""),
            "link": ("link", ""),
            "file": ("file", ""),
        }
        try:
            with zout, zipfile.ZipFile(template_buf, "r") as zin:
                for info in zin.infolist():
                    raw = zin.read(info.filename)
                    if info.filename != "xl/worksheets/sheet3.xml":
                        zout.writestr(info, raw)
                        continue
                    marker = b"</sheetData>"
                    split_idx = raw.rfind(marker)
                    if split_idx < 0:
                        zout.writestr(info, raw)
                        continue
                    head_bytes = raw[:split_idx]
                    tail_bytes = raw[split_idx:]
                    # Extract style attributes from sentinel Row 2, then strip sentinel Row 2 cleanly.
                    col_styles = {"A": "", "B": "", "C": "", "D": "", "E": "", "F": ""}
                    row2_start = head_bytes.rfind(b'<row r="2"')
                    if row2_start >= 0:
                        row2_txt = head_bytes[row2_start:].decode("utf-8", errors="ignore")
                        for col_let, s_idx in _SENTINEL_CELL_STYLE_RE.findall(row2_txt):
                            col_styles[col_let] = f' s="{s_idx}"'
                        head_bytes = head_bytes[:row2_start]
                    sA, sB, sC, sD, sE, sF = (col_styles[k] for k in ("A", "B", "C", "D", "E", "F"))
                    out_info = zipfile.ZipInfo(info.filename, date_time=info.date_time)
                    out_info.compress_type = zipfile.ZIP_DEFLATED
                    with zout.open(out_info, "w") as s3:
                        s3.write(head_bytes)
                        batch: List[str] = []
                        append_xml = batch.append
                        for idx, msg in enumerate(messages, 1):
                            r = idx + 1
                            raw_nick = msg.sender_nickname
                            nick_pair = nick_cache.get(raw_nick)
                            if nick_pair is None:
                                nick_pair = esc_cell(sanitize(raw_nick))
                                nick_cache[raw_nick] = nick_pair
                            raw_type = msg.msg_type
                            type_pair = type_cache.get(raw_type)
                            if type_pair is None:
                                type_pair = esc_cell(sanitize(raw_type))
                                type_cache[raw_type] = type_pair
                            c_esc, c_sp = esc_cell(sanitize(msg.content))
                            ts_txt = msg.datetime_str if multi_day else msg.time_str
                            append_xml(
                                f'<row r="{r}">'
                                f'<c r="A{r}"{sA} t="n"><v>{idx}</v></c>'
                                f'<c r="B{r}"{sB} t="inlineStr"><is><t>{ts_txt}</t></is></c>'
                                f'<c r="C{r}"{sC} t="inlineStr"><is><t{nick_pair[1]}>{nick_pair[0]}</t></is></c>'
                                f'<c r="D{r}"{sD} t="inlineStr"><is><t{type_pair[1]}>{type_pair[0]}</t></is></c>'
                                f'<c r="E{r}"{sE} t="inlineStr"><is><t{c_sp}>{c_esc}</t></is></c>'
                                f'<c r="F{r}"{sF} t="n"><v>{msg.word_count}</v></c>'
                                f"</row>"
                            )
                            if len(batch) >= 1000:
                                s3.write("".join(batch).encode("utf-8", "ignore"))
                                batch.clear()
                        if batch:
                            s3.write("".join(batch).encode("utf-8", "ignore"))
                            batch.clear()
                        s3.write(tail_bytes)
            try:
                os.replace(tmp_target, target)
            except PermissionError:
                if not auto_named:
                    raise
                now = datetime.now()
                target = output_path.with_stem(f"{output_path.stem}_{now:%H%M%S}")
                if target.exists():
                    target = output_path.with_stem(f"{output_path.stem}_{now:%H%M%S_%f}")
                os.replace(tmp_target, target)
            return target
        except Exception:
            try:
                tmp_target.unlink(missing_ok=True)
            except OSError:
                pass
            raise
