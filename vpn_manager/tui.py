"""Curses management TUI for the VPN controller.

Runs as the vpn-manager service account, so it can read and write the
controller database without exposing the admin surface over HTTP.  The
only dependency is the Python standard library.
"""
from __future__ import annotations

import argparse
import curses
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable

from .store import GIB, Store

NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
EXPORT_DIR = Path("/var/lib/vpn-manager/exports")

VIEWS = [
    ("overview", "概览"),
    ("nodes", "节点"),
    ("groups", "节点组"),
    ("subs", "订阅"),
    ("audit", "审计"),
    ("help", "帮助"),
]


# ---------------------------------------------------------------------------
# text helpers


def char_width(ch: str) -> int:
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def text_width(text: str) -> int:
    return sum(char_width(ch) for ch in text)


def truncate(text: str, width: int) -> str:
    if width <= 0:
        return ""
    out: list[str] = []
    used = 0
    for ch in str(text):
        w = char_width(ch)
        if used + w > width:
            break
        out.append(ch)
        used += w
    return "".join(out)


def pad(text: str, width: int) -> str:
    text = truncate(str(text), width)
    return text + " " * max(0, width - text_width(text))


def wrap_text(text: str, width: int) -> list[str]:
    if width <= 1:
        return [text]
    lines: list[str] = []
    for raw in str(text).splitlines() or [""]:
        current = ""
        for ch in raw:
            if text_width(current) + char_width(ch) > width:
                lines.append(current)
                current = ch
            else:
                current += ch
        lines.append(current)
    return lines or [""]


def fmt_bytes(value: int) -> str:
    value = int(value or 0)
    if value >= GIB:
        return f"{value / GIB:.2f} GiB"
    if value >= 1024**2:
        return f"{value / 1024**2:.1f} MiB"
    if value >= 1024:
        return f"{value / 1024:.1f} KiB"
    return f"{value} B"


def fmt_gib(value: int) -> str:
    return f"{int(value or 0) / GIB:.2f} GiB"


def fmt_time(ts, fmt: str = "%m-%d %H:%M") -> str:
    if not ts:
        return "-"
    try:
        return datetime.fromtimestamp(int(ts)).strftime(fmt)
    except (ValueError, OSError, OverflowError):
        return "-"


def fmt_ago(ts) -> str:
    if not ts:
        return "-"
    diff = int(time.time()) - int(ts)
    if diff < 0:
        return "刚刚"
    if diff < 60:
        return f"{diff}s 前"
    if diff < 3600:
        return f"{diff // 60}m 前"
    if diff < 86400:
        return f"{diff // 3600}h 前"
    return f"{diff // 86400}d 前"


def safe_name(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", value)[:80] or "export"


def validate_name(value: str):
    value = value.strip()
    if not NAME_RE.fullmatch(value):
        return "1–64 位英文、数字、下划线或连字符"
    return None


def validate_days(value: str):
    try:
        days = int(value.strip())
    except ValueError:
        return "请输入整数天数"
    if not 0 < days < 36500:
        return "天数需在 1–36499 之间"
    return None


def validate_gib(value: str):
    try:
        amount = Decimal(value.strip()) * GIB
        if not amount.is_finite() or not 0 < amount <= 2**60:
            raise ValueError
    except (ValueError, InvalidOperation):
        return "请输入有效的正数 GiB"
    return None


def validate_nodes(value: str):
    names = [item.strip() for item in value.split(",") if item.strip()]
    if not names:
        return "至少填写一个节点"
    for name in names:
        if not NAME_RE.fullmatch(name):
            return f"节点名无效：{name}"
    return None


def parse_gib(value: str) -> int:
    return int(Decimal(value.strip()) * GIB)


def service_state(name: str) -> str:
    try:
        result = subprocess.run(
            ["systemctl", "is-active", name],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        return result.stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


# ---------------------------------------------------------------------------
# palette and screen helpers


class Palette:
    def __init__(self, screen):
        self.enabled = False
        self.pairs: dict[str, int] = {}
        self.screen = screen
        if os.environ.get("NO_COLOR") or not curses.has_colors():
            return
        try:
            curses.start_color()
            try:
                curses.use_default_colors()
                background = -1
            except curses.error:
                background = curses.COLOR_BLACK
            specs = [
                ("title", curses.COLOR_CYAN, background, curses.A_BOLD),
                ("header", curses.COLOR_BLACK, curses.COLOR_CYAN, 0),
                ("selected", curses.COLOR_BLACK, curses.COLOR_CYAN, curses.A_BOLD),
                ("ok", curses.COLOR_GREEN, background, 0),
                ("warn", curses.COLOR_YELLOW, background, 0),
                ("error", curses.COLOR_RED, background, 0),
                ("border", curses.COLOR_CYAN, background, 0),
                ("accent", curses.COLOR_MAGENTA, background, curses.A_BOLD),
                ("header_ok", curses.COLOR_BLACK, curses.COLOR_GREEN, curses.A_BOLD),
                ("header_error", curses.COLOR_WHITE, curses.COLOR_RED, curses.A_BOLD),
            ]
            for index, (name, fg, bg, attr) in enumerate(specs, start=1):
                curses.init_pair(index, fg, bg)
                self.pairs[name] = curses.color_pair(index) | attr
            self.pairs["dim"] = curses.A_DIM
            self.pairs["normal"] = 0
            self.enabled = True
        except curses.error:
            self.enabled = False

    def get(self, name: str) -> int:
        if not self.enabled:
            if name == "selected":
                return curses.A_REVERSE
            if name in ("title", "accent", "header"):
                return curses.A_BOLD
            if name == "dim":
                return curses.A_DIM
            return 0
        return self.pairs.get(name, 0)


# ---------------------------------------------------------------------------
# modal dialogs


@dataclass
class Field:
    key: str
    label: str
    default: str = ""
    help: str = ""
    validator: Callable[[str], str | None] | None = None


class Modal:
    def draw(self, app: "App") -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def handle(self, key, app: "App") -> None:  # pragma: no cover - interface
        raise NotImplementedError


class ConfirmModal(Modal):
    def __init__(self, title: str, body: str, on_confirm: Callable[[], None]):
        self.title = title
        self.body = body
        self.on_confirm = on_confirm

    def draw(self, app: "App") -> None:
        width = min(app.width - 4, 72)
        lines = wrap_text(self.body, width - 6)
        height = min(app.height - 4, len(lines) + 7)
        x = max(1, (app.width - width) // 2)
        y = max(1, (app.height - height) // 2)
        app.draw_box(y, x, height, width, self.title, app.palette.get("warn"))
        for index, line in enumerate(lines[: height - 6]):
            app.put(y + 2 + index, x + 3, line)
        app.put(y + height - 3, x + 3, "y 确认    n / Esc 取消", app.palette.get("warn"))

    def handle(self, key, app: "App") -> None:
        if key in ("y", "Y"):
            app.modal = None
            try:
                self.on_confirm()
            except Exception as error:  # noqa: BLE001 - show any store error
                app.set_message(f"操作失败：{error}", "error")
        elif key in ("n", "N", "\x1b"):
            app.modal = None


class FormModal(Modal):
    def __init__(self, title: str, fields: list[Field], on_submit: Callable[[dict], None]):
        self.title = title
        self.fields = fields
        self.on_submit = on_submit
        self.values = {field.key: field.default for field in fields}
        self.cursors = {field.key: len(field.default) for field in fields}
        self.index = 0
        self.error = ""

    def draw(self, app: "App") -> None:
        width = min(app.width - 4, 78)
        height = min(app.height - 4, 2 + len(self.fields) * 2 + 5)
        x = max(1, (app.width - width) // 2)
        y = max(1, (app.height - height) // 2)
        app.draw_box(y, x, height, width, self.title, app.palette.get("accent"))
        inner = width - 6
        for index, field in enumerate(self.fields):
            row = y + 2 + index * 2
            active = index == self.index
            label = f"{field.label}：" if active else f"{field.label}："
            app.put(row, x + 3, pad(label, 16), app.palette.get("accent") if active else app.palette.get("dim"))
            value = self.values[field.key]
            cursor = self.cursors[field.key]
            shown, cursor_col = self._visible(value, cursor, inner - 17)
            line = shown
            if active:
                line = line[:cursor_col] + "│" + line[cursor_col:]
            app.put(row, x + 3 + 16, pad(line, inner - 17), app.palette.get("selected") if active else 0)
        help_line = self.fields[self.index].help if self.fields else ""
        if self.error:
            app.put(y + height - 4, x + 3, truncate(self.error, width - 6), app.palette.get("error"))
        elif help_line:
            app.put(y + height - 4, x + 3, truncate(help_line, width - 6), app.palette.get("dim"))
        app.put(y + height - 2, x + 3, "Tab / ↑↓ 切换    Enter 提交    Esc 取消", app.palette.get("dim"))

    @staticmethod
    def _visible(value: str, cursor: int, width: int) -> tuple[str, int]:
        if width <= 0:
            return "", 0
        if text_width(value) <= width:
            return value, cursor
        start = 0
        while start < cursor and text_width(value[start:cursor]) > width - 2:
            start += 1
        visible = value[start:]
        while text_width(visible) > width:
            visible = visible[:-1]
        return visible, max(0, cursor - start)

    def handle(self, key, app: "App") -> None:
        field = self.fields[self.index]
        value = self.values[field.key]
        cursor = self.cursors[field.key]
        if key == "\x1b":
            app.modal = None
            return
        if key in ("\t", curses.KEY_DOWN):
            self.index = (self.index + 1) % len(self.fields)
            self.error = ""
            return
        if key == curses.KEY_BTAB or key == curses.KEY_UP:
            self.index = (self.index - 1) % len(self.fields)
            self.error = ""
            return
        if key in ("\n", "\r", curses.KEY_ENTER):
            if self._validate():
                values = {k: v.strip() for k, v in self.values.items()}
                app.modal = None
                try:
                    self.on_submit(values)
                except Exception as error:  # noqa: BLE001
                    app.set_message(f"操作失败：{error}", "error")
            return
        if key in (curses.KEY_BACKSPACE, "\x7f", "\b"):
            if cursor > 0:
                self.values[field.key] = value[: cursor - 1] + value[cursor:]
                self.cursors[field.key] = cursor - 1
            return
        if key == curses.KEY_DC:
            if cursor < len(value):
                self.values[field.key] = value[:cursor] + value[cursor + 1 :]
            return
        if key == curses.KEY_LEFT:
            self.cursors[field.key] = max(0, cursor - 1)
            return
        if key == curses.KEY_RIGHT:
            self.cursors[field.key] = min(len(value), cursor + 1)
            return
        if key == curses.KEY_HOME:
            self.cursors[field.key] = 0
            return
        if key == curses.KEY_END:
            self.cursors[field.key] = len(value)
            return
        if key == "\x15":  # Ctrl-U
            self.values[field.key] = ""
            self.cursors[field.key] = 0
            return
        if isinstance(key, str) and len(key) == 1 and key.isprintable():
            self.values[field.key] = value[:cursor] + key + value[cursor:]
            self.cursors[field.key] = cursor + 1
            self.error = ""

    def _validate(self) -> bool:
        for field in self.fields:
            if field.validator:
                error = field.validator(self.values[field.key])
                if error:
                    self.error = f"{field.label}：{error}"
                    return False
        return True


class PickModal(Modal):
    """Filterable picker keyed by stable node identities, never display text."""
    def __init__(self, title, choices, on_submit, selected=(), multiple=True):
        self.title=title
        self.choices=choices  # [{id, label}]
        self.on_submit=on_submit
        self.multiple=multiple
        self.selected=set(selected)
        self.query=''
        self.index=0
        self.offset=0
        self.error=''

    def filtered(self):
        return [row for row in self.choices if self.query.casefold() in row['label'].casefold()]

    def draw(self, app):
        width=min(app.width-4,100)
        height=min(app.height-2,max(8,len(self.choices)+7))
        x=(app.width-width)//2; y=(app.height-height)//2
        app.draw_box(y,x,height,width,self.title,app.palette.get('accent'))
        app.put(y+1,x+2,truncate('搜索：'+self.query+'_',width-4),app.palette.get('accent'))
        choices=self.filtered()
        visible=max(1,height-6)
        self.index=max(0,min(self.index,max(0,len(choices)-1)))
        self.offset=max(0,min(self.offset,max(0,len(choices)-visible)))
        if self.index<self.offset:self.offset=self.index
        if self.index>=self.offset+visible:self.offset=self.index-visible+1
        for i,row in enumerate(choices[self.offset:self.offset+visible]):
            mark=('[x] ' if row['id'] in self.selected else '[ ] ') if self.multiple else '  '
            attr=app.palette.get('selected') if self.offset+i==self.index else 0
            app.put(y+2+i,x+2,pad(mark+row['label'],width-4),attr)
        if not choices:app.put(y+2,x+2,'没有匹配的节点',app.palette.get('warn'))
        status=self.error or (f'已选 {len(self.selected)} 项  Ctrl-A 全选匹配项 / Ctrl-N 清空匹配项' if self.multiple else '↑↓ 移动，输入文字筛选')
        app.put(y+height-3,x+2,truncate(status,width-4),app.palette.get('error' if self.error else 'dim'))
        hint='↑↓ 移动  空格勾选  Enter 保存  Esc 取消' if self.multiple else '↑↓ 移动  Enter 选择  Esc 取消'
        if width<60:hint='空格选  Enter存  Esc退' if self.multiple else 'Enter选  Esc退'
        app.put(y+height-2,x+2,truncate(hint,width-4),app.palette.get('dim'))

    def handle(self,key,app):
        if key=='\x1b':app.modal=None;return
        choices=self.filtered()
        if key in (curses.KEY_DOWN,curses.KEY_UP,curses.KEY_NPAGE,curses.KEY_PPAGE):
            step={curses.KEY_DOWN:1,curses.KEY_UP:-1,curses.KEY_NPAGE:8,curses.KEY_PPAGE:-8}[key]
            self.index=max(0,min(self.index+step,max(0,len(choices)-1)));return
        if key==' ' and self.multiple:
            if choices:
                identity=choices[self.index]['id']
                if identity in self.selected:self.selected.remove(identity)
                else:self.selected.add(identity)
            self.error='';return
        if key=='\x01' and self.multiple:
            self.selected.update(row['id'] for row in choices);self.error='';return
        if key=='\x0e' and self.multiple:
            self.selected.difference_update(row['id'] for row in choices);return
        if key in ('\n','\r',curses.KEY_ENTER):
            identities=sorted(self.selected) if self.multiple else ([choices[self.index]['id']] if choices else [])
            if not identities:self.error='请至少选择一项';return
            try:self.on_submit(identities)
            except (ValueError,sqlite3.Error,OSError) as error:
                self.error=str(error);return
            if app.modal is self:app.modal=None
            return
        if key in (curses.KEY_BACKSPACE,'\x7f','\b'):
            self.query=self.query[:-1]
        elif key=='\x15':self.query=''
        elif isinstance(key,str) and len(key)==1 and key.isprintable():self.query+=key
        else:return
        self.index=0;self.offset=0;self.error=''


class InfoModal(Modal):
    def __init__(
        self,
        title: str,
        lines: list[str],
        save_name: str | None = None,
        save_content: str | None = None,
    ):
        self.title = title
        self.lines = lines
        self.save_name = save_name
        self.save_content = save_content
        self.offset = 0

    def draw(self, app: "App") -> None:
        width = min(app.width - 4, 82)
        wrapped: list[str] = []
        for line in self.lines:
            wrapped.extend(wrap_text(line, width - 6))
        height = min(app.height - 4, max(7, len(wrapped) + 5))
        x = max(1, (app.width - width) // 2)
        y = max(1, (app.height - height) // 2)
        app.draw_box(y, x, height, width, self.title, app.palette.get("accent"))
        visible = height - 5
        self.offset = max(0, min(self.offset, max(0, len(wrapped) - visible)))
        for index, line in enumerate(wrapped[self.offset : self.offset + visible]):
            app.put(y + 2 + index, x + 3, line)
        hint = "Esc / Enter 关闭"
        if self.save_name:
            hint = "s 保存到文件    " + hint
        if len(wrapped) > visible:
            hint += f"    {self.offset + 1}-{min(len(wrapped), self.offset + visible)}/{len(wrapped)}"
        app.put(y + height - 2, x + 3, truncate(hint, width - 6), app.palette.get("dim"))

    def handle(self, key, app: "App") -> None:
        if key in ("\x1b", "\n", "\r", "q", "Q"):
            app.modal = None
            return
        if key in ("j", curses.KEY_DOWN):
            self.offset += 1
        elif key in ("k", curses.KEY_UP):
            self.offset = max(0, self.offset - 1)
        elif key == curses.KEY_NPAGE:
            self.offset += 10
        elif key == curses.KEY_PPAGE:
            self.offset = max(0, self.offset - 10)
        elif key in ("s", "S") and self.save_name:
            content = self.save_content if self.save_content is not None else "\n".join(self.lines)
            app.save_text(self.save_name, content)


# ---------------------------------------------------------------------------
# main application


class App:
    def __init__(self, screen, database: str):
        self.screen = screen
        self.database = str(database)
        self.store = Store(self.database)
        self.palette = Palette(screen)
        self.view = "overview"
        self.selected = {name: 0 for name, _ in VIEWS}
        self.offset = {name: 0 for name, _ in VIEWS}
        self.message = ""
        self.message_kind = "ok"
        self.message_until = 0.0
        self.modal: Modal | None = None
        self.running = True
        self.width = 80
        self.height = 24
        self.last_refresh = 0.0
        self.nodes: list[dict] = []
        self.subs: list[dict] = []
        self.groups: list[dict] = []
        self.audit: list[dict] = []
        self.public_url = ""
        self.controller_state = "unknown"
        self.unicode = self._detect_unicode()
        self.refresh(quiet=True)

    # -- data -------------------------------------------------------------

    @staticmethod
    def _detect_unicode() -> bool:
        encoding = getattr(sys.stdout, "encoding", None) or "ascii"
        try:
            "─│┌".encode(encoding)
            return True
        except (UnicodeEncodeError, LookupError):
            return False

    @property
    def glyphs(self) -> dict[str, str]:
        if self.unicode:
            return {
                "h": "─",
                "v": "│",
                "tl": "┌",
                "tr": "┐",
                "bl": "└",
                "br": "┘",
            }
        return {"h": "-", "v": "|", "tl": "+", "tr": "+", "bl": "+", "br": "+"}

    def refresh(self, quiet: bool = False) -> None:
        try:
            self.nodes = self.store.list_rows("nodes")
            self.subs = self.store.list_rows("subs")
            grouped: dict[str, list[str]] = {}
            for row in self.store.list_rows("groups"):
                grouped.setdefault(row["group_name"], [])
                if row["node"]: grouped[row["group_name"]].append(row["node"])
            self.groups = [
                {"name": name, "nodes": sorted(nodes)} for name, nodes in sorted(grouped.items())
            ]
            self.audit = self.store.list_rows("audit")
            self.public_url = self.setting("public_url")
            self.controller_state = service_state("vpn-controller")
            self.last_refresh = time.monotonic()
        except (sqlite3.Error, OSError, ValueError) as error:
            self.set_message(f"刷新失败：{error}", "error")
            if not quiet:
                raise

    def setting(self, key: str) -> str:
        with self.store.transaction(False) as connection:
            row = connection.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            return row["value"] if row else ""

    def set_message(self, text: str, kind: str = "ok", seconds: float = 8.0) -> None:
        self.message = text
        self.message_kind = kind
        self.message_until = time.monotonic() + seconds

    # -- drawing ----------------------------------------------------------

    def put(self, y: int, x: int, text: str, attr: int = 0) -> None:
        if y < 0 or y >= self.height or x < 0 or x >= self.width:
            return
        text = truncate(str(text), self.width - x)
        try:
            self.screen.addstr(y, x, text, attr)
        except curses.error:
            pass

    def fill_rect(self, y: int, x: int, height: int, width: int, char: str = " ", attr: int = 0) -> None:
        line = char * max(0, width)
        for row in range(max(0, height)):
            self.put(y + row, x, line, attr)

    def draw_box(self, y: int, x: int, height: int, width: int, title: str = "", attr: int = 0) -> None:
        if height < 2 or width < 2:
            return
        glyph = self.glyphs
        self.fill_rect(y, x, height, width, " ", 0)
        border = attr or self.palette.get("border")
        self.put(y, x, glyph["tl"] + glyph["h"] * (width - 2) + glyph["tr"], border)
        self.put(y + height - 1, x, glyph["bl"] + glyph["h"] * (width - 2) + glyph["br"], border)
        for row in range(1, height - 1):
            self.put(y + row, x, glyph["v"], border)
            self.put(y + row, x + width - 1, glyph["v"], border)
        if title:
            label = f" {title} "
            self.put(y, x + 2, truncate(label, max(0, width - 4)), self.palette.get("title"))

    def draw(self) -> None:
        self.height, self.width = self.screen.getmaxyx()
        self.screen.erase()
        if self.height < 10 or self.width < 40:
            message = f"终端太小：{self.width}x{self.height}，至少 40x10；按 q 退出"
            self.put(0, 0, truncate(message, self.width), self.palette.get("warn"))
            self.screen.refresh()
            return
        self.draw_header()
        self.draw_tabs()
        self.draw_content()
        self.draw_footer()
        if self.modal:
            self.modal.draw(self)
        self.screen.refresh()

    def draw_header(self) -> None:
        self.fill_rect(0, 0, 1, self.width, " ", self.palette.get("header"))
        left = " VPN Manager "
        state = self.controller_state
        state_attr = self.palette.get("header_ok") if state == "active" else self.palette.get("header_error")
        self.put(0, 0, left, self.palette.get("header"))
        host = socket.gethostname()
        right = f"{host}  控制器 {state} "
        right_x = max(0, self.width - text_width(right))
        self.put(0, right_x, right, self.palette.get("header"))
        state_x = right_x + text_width(f"{host}  控制器 ")
        self.put(0, state_x, state, state_attr)

    def draw_tabs(self) -> None:
        self.fill_rect(1, 0, 1, self.width, " ", 0)
        x = 1
        for index, (name, label) in enumerate(VIEWS):
            text = f" {index + 1} {label} "
            attr = self.palette.get("selected") if name == self.view else self.palette.get("dim")
            self.put(1, x, text, attr)
            x += text_width(text)
            if x >= self.width:
                break

    def draw_footer(self) -> None:
        self.fill_rect(self.height - 1, 0, 1, self.width, " ", 0)
        hints = {
            "overview": "r 刷新  b 备份  Tab 切换  ? 帮助  q 退出",
            "nodes": "c 新建  i 重发  x 撤销  r 刷新  b 备份  q 退出",
            "groups": "c 新建  e 编辑  r 刷新  b 备份  q 退出",
            "subs": "c 开通  s 暂停  d 删除停用  u 用量  r 续期  a 加量  l 换链  K 换凭据  R 刷新  q 退出",
            "audit": "↑↓ 滚动  r 刷新  b 备份  q 退出",
            "help": "Esc 返回  q 退出",
        }
        self.put(self.height - 1, 1, truncate(hints.get(self.view, "q 退出"), self.width - 2), self.palette.get("dim"))
        if self.message and time.monotonic() < self.message_until:
            attr = {
                "ok": self.palette.get("ok"),
                "warn": self.palette.get("warn"),
                "error": self.palette.get("error"),
            }.get(self.message_kind, 0)
            self.fill_rect(self.height - 2, 0, 1, self.width, " ", 0)
            self.put(self.height - 2, 1, truncate(self.message, self.width - 2), attr)

    def draw_content(self) -> None:
        title = dict(VIEWS).get(self.view, "")
        top = 2
        height = self.height - 4
        self.draw_box(top, 0, height, self.width, title)
        y = top + 1
        inner_height = height - 2
        inner_width = self.width - 2
        if self.view == "overview":
            self.draw_overview(y, 1, inner_height, inner_width)
        elif self.view == "nodes":
            self.draw_nodes(y, 1, inner_height, inner_width)
        elif self.view == "groups":
            self.draw_groups(y, 1, inner_height, inner_width)
        elif self.view == "subs":
            self.draw_subs(y, 1, inner_height, inner_width)
        elif self.view == "audit":
            self.draw_audit(y, 1, inner_height, inner_width)
        elif self.view == "help":
            self.draw_help(y, 1, inner_height, inner_width)

    # -- table rendering --------------------------------------------------

    def format_row(self, cells: list[str], widths: list[int], total: int) -> str:
        parts = []
        for cell, width in zip(cells, widths):
            parts.append(pad(str(cell), width))
        text = " ".join(parts)
        return pad(text, total)

    def draw_table(
        self,
        y: int,
        x: int,
        height: int,
        width: int,
        headers: list[str],
        rows: list[dict],
        selected: int,
        offset: int,
        widths: list[int],
        status_index: int | None = None,
        status_attr: Callable[[dict], int] | None = None,
    ) -> int:
        if height < 2:
            return offset
        self.put(y, x, self.format_row(headers, widths, width), self.palette.get("header"))
        visible = height - 1
        if rows:
            if selected < offset:
                offset = selected
            if selected >= offset + visible:
                offset = selected - visible + 1
            offset = max(0, min(offset, max(0, len(rows) - visible)))
        else:
            offset = 0
        for row_index in range(visible):
            index = offset + row_index
            if index >= len(rows):
                break
            row = rows[index]
            is_selected = index == selected
            attr = self.palette.get("selected") if is_selected else 0
            self.put(y + 1 + row_index, x, self.format_row(row["cells"], widths, width), attr)
            if not is_selected and status_index is not None and status_attr is not None:
                cell_x = x + sum(widths[:status_index]) + status_index
                cell = pad(str(row["cells"][status_index]), widths[status_index])
                self.put(y + 1 + row_index, cell_x, cell, status_attr(row))
        return offset

    # -- views ------------------------------------------------------------

    def draw_overview(self, y: int, x: int, height: int, width: int) -> None:
        enabled_nodes = sum(1 for node in self.nodes if node["enabled"])
        active_subs = sum(1 for sub in self.subs if sub["enabled"])
        used = sum(int(sub["used"] or 0) for sub in self.subs)
        summary = (
            f"节点 {enabled_nodes}/{len(self.nodes)} 启用    "
            f"订阅 {active_subs}/{len(self.subs)} 启用    已用 {fmt_bytes(used)}"
        )
        self.put(y, x + 1, truncate(summary, width - 2), self.palette.get("accent"))
        self.put(y + 1, x + 1, truncate(f"订阅地址：{self.public_url or '（未设置）'}", width - 2), self.palette.get("dim"))
        table_y = y + 3
        table_height = min(max(3, len(self.nodes) + 1), max(3, height - 9))
        rows = [self.node_row(node) for node in self.nodes]
        offset = self.draw_table(
            table_y,
            x,
            table_height,
            width,
            ["节点", "状态", "最后在线", "错误"],
            rows,
            min(self.selected["nodes"], max(0, len(rows) - 1)),
            self.offset["nodes"],
            self.node_widths(width),
            1,
            lambda row: row["status_attr"],
        )
        self.offset["nodes"] = offset
        audit_y = table_y + table_height + 1
        audit_height = height - (audit_y - y) - 1
        if audit_height >= 2:
            self.put(audit_y, x + 1, "最近操作", self.palette.get("title"))
            self.draw_table(
                audit_y + 1,
                x,
                audit_height - 1,
                width,
                ["时间", "操作", "详情"],
                [self.audit_row(row) for row in self.audit[:8]],
                0,
                0,
                self.audit_widths(width),
            )

    def draw_nodes(self, y: int, x: int, height: int, width: int) -> None:
        rows = [self.node_row(node) for node in self.nodes]
        self.offset["nodes"] = self.draw_table(
            y,
            x,
            height,
            width,
            ["节点", "状态", "最后在线", "错误"],
            rows,
            min(self.selected["nodes"], max(0, len(rows) - 1)),
            self.offset["nodes"],
            self.node_widths(width),
            1,
            lambda row: row["status_attr"],
        )
        if not rows:
            self.put(y + 2, x + 2, "还没有节点。按 c 新建节点。", self.palette.get("dim"))

    def draw_groups(self, y: int, x: int, height: int, width: int) -> None:
        rows = [
            {"cells": [group["name"], ", ".join(group["nodes"])]} for group in self.groups
        ]
        widths = [max(14, width // 4), width - max(14, width // 4) - 1]
        self.offset["groups"] = self.draw_table(
            y,
            x,
            height,
            width,
            ["节点组", "节点"],
            rows,
            min(self.selected["groups"], max(0, len(rows) - 1)),
            self.offset["groups"],
            widths,
        )
        if not rows:
            self.put(y + 2, x + 2, "还没有节点组。按 c 新建节点组。", self.palette.get("dim"))

    def draw_subs(self, y: int, x: int, height: int, width: int) -> None:
        rows = [self.sub_row(sub) for sub in self.subs]
        self.offset["subs"] = self.draw_table(
            y,
            x,
            height,
            width,
            ["订阅", "组", "状态", "到期", "已用/额度", "节点"],
            rows,
            min(self.selected["subs"], max(0, len(rows) - 1)),
            self.offset["subs"],
            self.sub_widths(width),
            2,
            lambda row: row["status_attr"],
        )
        if not rows:
            self.put(y + 2, x + 2, "还没有订阅。按 c 开通第一个客户。", self.palette.get("dim"))

    def draw_audit(self, y: int, x: int, height: int, width: int) -> None:
        rows = [self.audit_row(row) for row in self.audit]
        self.offset["audit"] = self.draw_table(
            y,
            x,
            height,
            width,
            ["时间", "操作", "详情"],
            rows,
            min(self.selected["audit"], max(0, len(rows) - 1)),
            self.offset["audit"],
            self.audit_widths(width),
        )

    def draw_help(self, y: int, x: int, height: int, width: int) -> None:
        lines = [
            "全局",
            "  ↑↓ / j k   移动        Enter   查看详情",
            "  Tab         切换视图    1-6     直接跳转",
            "  R           刷新        b       备份数据库",
            "  ?           本帮助      q       退出",
            "",
            "节点",
            "  c 新建    i 重发接入码    x 撤销    Enter 详情",
            "",
            "节点组",
            "  c 新建    e 勾选节点列表    Enter 详情（空格勾选、Ctrl-A全选）",
            "",
            "订阅",
            "  c 开通    u 用量    r 续期    a 加量",
            "  s 暂停/恢复    d 删除停用订阅    Enter 详情",
            "  l 换订阅链接    K 换节点凭据",
            "",
            "安全",
            "  订阅链接和节点接入码只显示一次；在弹窗里按 s 保存到",
            "  /var/lib/vpn-manager/exports/（目录 700，文件 600）。",
            "  不要在聊天、截图或 Git 里传播这些值。",
        ]
        row = 0
        for line in lines:
            for wrapped in wrap_text(line, width - 2):
                if row >= height:
                    return
                attr = self.palette.get("accent") if line and not line.startswith(" ") and line not in ("安全",) else 0
                self.put(y + row, x + 1, wrapped, attr)
                row += 1

    # -- row builders -----------------------------------------------------

    def node_row(self, node: dict) -> dict:
        last_seen = node.get("last_seen")
        if not node["enabled"]:
            status, attr = "停用", self.palette.get("dim")
        elif node.get("error"):
            status, attr = "错误", self.palette.get("error")
        elif last_seen and time.time() - int(last_seen) < 30:
            status, attr = "在线", self.palette.get("ok")
        else:
            status, attr = "离线", self.palette.get("warn")
        return {
            "cells": [node["name"], status, fmt_ago(last_seen), node.get("error") or "-"],
            "status_attr": attr,
            "raw": node,
        }

    def sub_row(self, sub: dict) -> dict:
        now = time.time()
        if not sub["enabled"]:
            status, attr = "停用", self.palette.get("dim")
        elif int(sub["expires"]) <= now:
            status, attr = "到期", self.palette.get("warn")
        elif int(sub["used"] or 0) >= int(sub["quota"] or 0):
            status, attr = "超额", self.palette.get("error")
        elif not sub["enabled_on_nodes"]:
            status, attr = "待同步", self.palette.get("warn")
        else:
            status, attr = "正常", self.palette.get("ok")
        usage = f"{int(sub['used'] or 0) / GIB:.2f}/{int(sub['quota'] or 0) / GIB:.2f} GiB"
        return {
            "cells": [
                sub["name"],
                sub["group_name"],
                status,
                fmt_time(sub["expires"]),
                usage,
                str(sub["enabled_on_nodes"]),
            ],
            "status_attr": attr,
            "raw": sub,
        }

    def audit_row(self, row: dict) -> dict:
        detail = row.get("detail") or ""
        try:
            parsed = json.loads(detail)
            detail = " ".join(f"{key}={value}" for key, value in parsed.items())
        except (ValueError, TypeError):
            pass
        return {"cells": [fmt_time(row["at"], "%m-%d %H:%M:%S"), row["action"], detail], "raw": row}

    def node_widths(self, width: int) -> list[int]:
        if width < 58:
            return [16, 6, max(0, width - 25), 0]
        return [18, 6, 10, max(0, width - 18 - 6 - 10 - 3)]

    def sub_widths(self, width: int) -> list[int]:
        if width < 70:
            return [12, 8, 6, 11, 16, max(0, width - 12 - 8 - 6 - 11 - 16 - 5)]
        return [16, 12, 6, 11, 18, max(0, width - 16 - 12 - 6 - 11 - 18 - 5)]

    def audit_widths(self, width: int) -> list[int]:
        return [12, 18, max(0, width - 12 - 18 - 2)]

    # -- input ------------------------------------------------------------

    def loop(self) -> None:
        self.screen.timeout(1000)
        while self.running:
            try:
                self.draw()
                key = self.screen.get_wch()
            except curses.error:
                key = -1
            if key in (-1, None):
                if self.modal is None and time.monotonic() - self.last_refresh > 5:
                    self.refresh(quiet=True)
                continue
            if self.modal is not None:
                self.modal.handle(key, self)
                continue
            self.handle_key(key)

    def handle_key(self, key) -> None:
        if key in ("q", "Q"):
            self.running = False
            return
        if key == "?":
            self.switch("help")
            return
        if key == curses.KEY_RESIZE:
            self.screen.clear()
            return
        if key == "\t":
            self.switch_next(1)
            return
        if key == curses.KEY_BTAB:
            self.switch_next(-1)
            return
        if key in ("1", "2", "3", "4", "5", "6"):
            self.switch(VIEWS[int(key) - 1][0])
            return
        if key == "R":
            self.refresh()
            self.set_message("已刷新")
            return
        if key in ("b", "B"):
            self.backup()
            return
        if key == "\x1b" and self.view == "help":
            self.switch("overview")
            return
        handler = getattr(self, f"key_{self.view}", None)
        if handler:
            handler(key)

    def switch(self, view: str) -> None:
        self.view = view
        self.message = ""

    def switch_next(self, delta: int) -> None:
        names = [name for name, _ in VIEWS]
        index = (names.index(self.view) + delta) % len(names)
        self.switch(names[index])

    def move(self, delta: int) -> None:
        rows = self.rows_for(self.view)
        if not rows:
            return
        self.selected[self.view] = max(0, min(len(rows) - 1, self.selected[self.view] + delta))

    def rows_for(self, view: str) -> list:
        return {
            "overview": self.nodes,
            "nodes": self.nodes,
            "groups": self.groups,
            "subs": self.subs,
            "audit": self.audit,
            "help": [],
        }.get(view, [])

    def selected_row(self, view: str | None = None):
        view = view or self.view
        rows = self.rows_for(view)
        if not rows:
            return None
        return rows[max(0, min(len(rows) - 1, self.selected[view]))]

    # -- view key handlers ------------------------------------------------

    def key_overview(self, key) -> None:
        if key in ("j", curses.KEY_DOWN):
            self.move(1)
        elif key in ("k", curses.KEY_UP):
            self.move(-1)
        elif key == "r":
            self.refresh()
            self.set_message("已刷新")
        elif key in ("\n", "\r", curses.KEY_ENTER):
            self.switch("nodes")

    def key_nodes(self, key) -> None:
        if key in ("j", curses.KEY_DOWN):
            self.move(1)
        elif key in ("k", curses.KEY_UP):
            self.move(-1)
        elif key == "g":
            self.selected["nodes"] = 0
        elif key == "G":
            self.selected["nodes"] = max(0, len(self.nodes) - 1)
        elif key == "r":
            self.refresh()
            self.set_message("已刷新")
        elif key in ("c", "C"):
            self.create_node()
        elif key in ("i", "I"):
            self.reissue_node()
        elif key in ("x", "X"):
            self.revoke_node()
        elif key in ("\n", "\r", curses.KEY_ENTER):
            self.node_detail()

    def key_groups(self, key) -> None:
        if key in ("j", curses.KEY_DOWN):
            self.move(1)
        elif key in ("k", curses.KEY_UP):
            self.move(-1)
        elif key == "r":
            self.refresh()
            self.set_message("已刷新")
        elif key in ("c", "C"):
            self.create_group()
        elif key in ("e", "E"):
            self.edit_group()
        elif key in ("\n", "\r", curses.KEY_ENTER):
            self.group_detail()

    def key_subs(self, key) -> None:
        if key in ("j", curses.KEY_DOWN):
            self.move(1)
        elif key in ("k", curses.KEY_UP):
            self.move(-1)
        elif key == "g":
            self.selected["subs"] = 0
        elif key == "G":
            self.selected["subs"] = max(0, len(self.subs) - 1)
        elif key in ("c", "C"):
            self.create_sub()
        elif key in ("u", "U"):
            self.sub_usage()
        elif key in ("r", "R"):
            self.renew_sub()
        elif key in ("a", "A"):
            self.add_quota()
        elif key in ("s", "S"):
            self.toggle_sub()
        elif key in ("d", "D"):
            self.delete_sub()
        elif key in ("l", "L"):
            self.rotate_link()
        elif key in ("k", "K"):
            self.rotate_credentials()
        elif key in ("\n", "\r", curses.KEY_ENTER):
            self.sub_detail()

    def key_audit(self, key) -> None:
        if key in ("j", curses.KEY_DOWN):
            self.move(1)
        elif key in ("k", curses.KEY_UP):
            self.move(-1)
        elif key == "r":
            self.refresh()
            self.set_message("已刷新")

    def key_help(self, key) -> None:
        if key == "\x1b":
            self.switch("overview")

    # -- actions ----------------------------------------------------------

    def create_node(self) -> None:
        def choose_protocol(values):
            def create(protocols):
                protocol=protocols[0]
                suffix='-'+protocol
                node_name=values['name'] if values['name'].endswith(suffix) else values['name']+suffix
                error=validate_name(node_name)
                if error:raise ValueError(error)
                code=self.store.create_node(node_name,protocol)
                self.refresh()
                self.show_secret('节点接入码',[
                    f'线路 {node_name} 已预登记，等待服务器接入。',
                    '协议：'+protocol,'接入码15分钟有效，只显示一次。','',code,'',
                    '按 s 保存接入码。在新服务器安装协议服务及 agent，',
                    '用此名称、接入码和控制器 HTTPS 地址注册。',
                    'VLESS 使用 install-manager.sh --node；',
                    'Hysteria 2 使用 install-hysteria2.sh。',
                    '详细命令见 README 的「添加其它服务器」。'],
                    f'enrollment-{node_name}.txt',code)
            self.modal=PickModal('选择节点协议',[
                {'id':'vless','label':'VLESS REALITY / TCP'},
                {'id':'hysteria2','label':'Hysteria 2 / QUIC UDP'}],create,multiple=False)
        self.modal=FormModal('新建协议节点',[
            Field('name','服务器简称','','例如 hk，会自动加 -vless 或 -hysteria2',validate_name)],choose_protocol)

    def reissue_node(self) -> None:
        node = self.selected_row("nodes")
        if not node:
            self.set_message("没有可操作的节点", "warn")
            return
        name = node["name"]

        def confirm() -> None:
            code = self.store.reissue_node(name)
            self.refresh()
            self.show_secret(
                "重发节点接入码",
                [f"节点 {name} 的新接入码：", "", code, "", "15 分钟内有效，只显示一次。"],
                f"enrollment-{name}.txt",
                code,
            )

        self.modal = ConfirmModal(
            "重发接入码",
            f"为节点 {name} 生成新的接入码？旧接入码立即失效，已登录的节点不受影响。",
            confirm,
        )

    def revoke_node(self) -> None:
        node = self.selected_row("nodes")
        if not node:
            self.set_message("没有可操作的节点", "warn")
            return
        name = node["name"]

        def confirm() -> None:
            self.store.revoke_node(name)
            self.refresh()
            self.set_message(f"节点 {name} 已撤销；离线节点在租约到期后拒绝新连接", "warn")

        self.modal = ConfirmModal(
            "撤销节点",
            f"撤销节点 {name}？\n该节点上的客户订阅会停止下发，节点同步后撤销新连接。",
            confirm,
        )

    def node_detail(self) -> None:
        node = self.selected_row("nodes")
        if not node:
            return
        metadata = {}
        try:
            with self.store.transaction(False) as connection:
                row = connection.execute(
                    "SELECT metadata FROM nodes WHERE name=?", (node["name"],)
                ).fetchone()
            if row:
                metadata = json.loads(row["metadata"] or "{}")
        except (ValueError, TypeError, sqlite3.Error):
            metadata = {}
        lines = [
            f"节点：{node['name']}",
            f"状态：{'启用' if node['enabled'] else '停用'}",
            f"协议：{metadata.get('protocol', 'vless')}",
            f"最后在线：{fmt_time(node.get('last_seen'), '%Y-%m-%d %H:%M:%S')}（{fmt_ago(node.get('last_seen'))}）",
            f"连接地址：{metadata.get('server', '-')}:{metadata.get('port', '-')}",
            f"SNI：{metadata.get('sni', '-')}",
        ]
        if metadata.get('protocol','vless')=='hysteria2':
            lines.append(f"证书指纹：{metadata.get('fingerprint') or '-'}")
        else:
            lines.extend([f"公钥：{metadata.get('public_key') or '-'}",
                          f"Short ID：{metadata.get('short_id') or '-'}"])
        lines.append(f"错误：{node.get('error') or '-'}")
        self.modal = InfoModal("节点详情", lines)

    def group_picker(self, name, selected=(), create=False):
        choices=[]
        for node in self.nodes:
            if node['enabled'] or node['name'] in selected:
                state=('停用' if not node['enabled'] else
                       '在线' if node.get('last_seen') and time.time()-node['last_seen']<30 else '待接入/离线')
                choices.append({'id':node['name'],'label':
                    f"{node['name']}  {node.get('protocol','vless')}  {node.get('server') or '-'}:{node.get('port') or '-'}  {state}"})
        if not choices:
            self.set_message('请先在节点页新建并接入节点','warn');return
        def save(identities):
            self.store.group_set(name,identities,create)
            self.refresh()
            self.set_message(f'节点组 {name} 已保存，共 {len(identities)} 条线路，等待同步')
        self.modal=PickModal(('新建' if create else '编辑')+'节点组 '+name,choices,save,selected)

    def create_group(self) -> None:
        if not any(n['enabled'] for n in self.nodes):
            self.set_message('请先创建可用节点','warn');return
        self.modal=FormModal('新建节点组',[
            Field('name','组名称','','输入名称后 Enter，下一步勾选节点',validate_name)],
            lambda values:self.group_picker(values['name'],create=True))

    def edit_group(self) -> None:
        group=self.selected_row('groups')
        if not group:
            self.set_message('没有可编辑的节点组','warn');return
        self.group_picker(group['name'],group['nodes'])

    def group_detail(self) -> None:
        group = self.selected_row("groups")
        if not group:
            return
        lines = [f"节点组：{group['name']}", "", "节点："]
        lines.extend(f"  - {node}" for node in group["nodes"])
        self.modal = InfoModal("节点组详情", lines)

    def create_sub(self) -> None:
        if not self.groups:
            self.set_message("请先创建节点组", "warn")
            return
        default_group = self.groups[0]["name"]

        def submit(values: dict) -> None:
            quota = parse_gib(values["quota"])
            link = self.store.create_subscription(
                values["name"], values["group"], int(values["days"]), quota
            )
            self.refresh()
            self.show_secret(
                "订阅已创建",
                [
                    f"客户：{values['name']}",
                    f"节点组：{values['group']}",
                    f"期限：{values['days']} 天",
                    f"额度：{values['quota']} GiB",
                    "",
                    "订阅链接（只显示一次）：",
                    link,
                    "",
                    "节点确认授权前，链接会返回 503；稍等几秒再导入。",
                ],
                f"sub-{values['name']}.txt",
                link,
            )

        self.modal = FormModal(
            "开通订阅",
            [
                Field("name", "订阅名称", "", "客户编号，例如 c001", validate_name),
                Field("group", "节点组", default_group, "已存在的节点组名称", validate_name),
                Field("days", "有效天数", "30", "1–36499", validate_days),
                Field("quota", "总额度 GiB", "100", "正数，例如 100 或 0.5", validate_gib),
            ],
            submit,
        )

    def sub_usage(self) -> None:
        sub = self.selected_row("subs")
        if not sub:
            return
        self.modal = InfoModal("订阅用量", self.sub_detail_lines(sub))

    def sub_detail(self) -> None:
        sub = self.selected_row("subs")
        if not sub:
            return
        lines = self.sub_detail_lines(sub)
        lines.extend(
            [
                "",
                "订阅链接只在创建或轮换时显示；数据库只保存摘要。",
                "需要新链接时按 l；需要撤销旧配置时按 k。",
            ]
        )
        self.modal = InfoModal("订阅详情", lines)

    def sub_detail_lines(self, sub: dict) -> list[str]:
        quota = int(sub["quota"] or 0)
        used = int(sub["used"] or 0)
        percent = (used / quota * 100) if quota else 0
        return [
            f"订阅：{sub['name']}",
            f"节点组：{sub['group_name']}",
            f"状态：{'启用' if sub['enabled'] else '停用'}",
            f"到期：{fmt_time(sub['expires'], '%Y-%m-%d %H:%M:%S')}",
            f"额度：{fmt_gib(quota)}",
            f"已用：{fmt_gib(used)}（{percent:.1f}%）",
            f"节点确认：{sub['enabled_on_nodes']}",
            f"Revision：{sub['revision']}",
        ]

    def renew_sub(self) -> None:
        sub = self.selected_row("subs")
        if not sub:
            return
        name = sub["name"]

        def submit(values: dict) -> None:
            self.store.change_subscription(name, "renew", int(values["days"]))
            self.refresh()
            self.set_message(f"订阅 {name} 已续期 {values['days']} 天")

        self.modal = FormModal(
            f"续期 {name}",
            [Field("days", "增加天数", "30", "从当前时间与原到期时间中较晚者起算", validate_days)],
            submit,
        )

    def add_quota(self) -> None:
        sub = self.selected_row("subs")
        if not sub:
            return
        name = sub["name"]

        def submit(values: dict) -> None:
            self.store.change_subscription(name, "add-quota", parse_gib(values["gib"]))
            self.refresh()
            self.set_message(f"订阅 {name} 已增加 {values['gib']} GiB")

        self.modal = FormModal(
            f"加量 {name}",
            [Field("gib", "增加 GiB", "100", "正数，保留历史用量", validate_gib)],
            submit,
        )

    def toggle_sub(self) -> None:
        sub = self.selected_row("subs")
        if not sub:
            return
        name = sub["name"]
        action = "suspend" if sub["enabled"] else "resume"

        def confirm() -> None:
            self.store.change_subscription(name, action)
            self.refresh()
            self.set_message(
                f"订阅 {name} 已{'暂停' if action == 'suspend' else '恢复'}，等待节点同步",
                "warn" if action == "suspend" else "ok",
            )

        verb = "暂停" if action == "suspend" else "恢复"
        self.modal = ConfirmModal(
            f"{verb}订阅",
            f"{verb}订阅 {name}？\n暂停主要阻止新连接；已建立的连接可能继续一段时间。"
            if action == "suspend"
            else f"恢复订阅 {name}？节点同步后重新下发授权。",
            confirm,
        )

    def delete_sub(self) -> None:
        sub = self.selected_row("subs")
        if not sub:
            return
        name = sub["name"]
        try:
            expected_version = self.store.prepare_subscription_deletion(name)
        except (OSError, sqlite3.Error, ValueError) as error:
            self.set_message(f"无法删除：{error}", "warn")
            return

        def confirm() -> None:
            self.store.delete_subscription(name, expected_version)
            self.refresh(quiet=True)
            self.selected["subs"] = min(self.selected["subs"], max(0, len(self.subs) - 1))
            self.set_message(f"订阅 {name} 已删除")

        self.modal = ConfirmModal(
            "删除停用订阅",
            f"永久删除订阅 {name}？\n订阅记录和用量明细将删除，旧链接不可恢复。",
            confirm,
        )

    def rotate_link(self) -> None:
        sub = self.selected_row("subs")
        if not sub:
            return
        name = sub["name"]

        def confirm() -> None:
            link = self.store.change_subscription(name, "rotate-link")
            self.refresh()
            self.show_secret(
                "新的订阅链接",
                [f"订阅 {name} 的新链接：", "", link or "", "", "旧链接立即失效；已下载的 YAML 仍可用。"],
                f"sub-{name}.txt",
                link or "",
            )

        self.modal = ConfirmModal(
            "轮换订阅链接",
            f"为订阅 {name} 生成新链接？旧链接立即无法下载，但已下载的节点凭据不受影响。",
            confirm,
        )

    def rotate_credentials(self) -> None:
        sub = self.selected_row("subs")
        if not sub:
            return
        name = sub["name"]

        def confirm() -> None:
            self.store.change_subscription(name, "rotate-credentials")
            self.refresh()
            self.set_message(f"订阅 {name} 的节点凭据已轮换，旧 YAML 将无法建立新连接", "warn")

        self.modal = ConfirmModal(
            "轮换节点凭据",
            f"轮换订阅 {name} 的节点 UUID？\n旧 YAML 里的凭据会失效，客户需要重新导入新链接。",
            confirm,
        )

    def backup(self) -> None:
        default = f"/var/lib/vpn-manager/backups/{datetime.now():%Y%m%d-%H%M%S}.sqlite3"

        def validate_path(value: str):
            value = value.strip()
            if not value:
                return "请输入备份路径"
            if not value.startswith("/"):
                return "请使用绝对路径"
            if Path(value).exists():
                return "文件已存在，请换一个名字"
            return None

        def submit(values: dict) -> None:
            path = values["path"]
            Path(path).parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.store.backup(path)
            self.modal = InfoModal(
                "备份完成",
                [f"已写入：{path}", "", "请把备份复制到离机位置并加密保存。"],
            )

        self.modal = FormModal(
            "备份管理数据库",
            [Field("path", "备份路径", default, "目标文件必须不存在", validate_path)],
            submit,
        )

    def show_secret(self, title: str, lines: list[str], save_name: str, save_content: str | None = None) -> None:
        self.modal = InfoModal(title, lines, save_name, save_content)

    def save_text(self, name: str, text: str) -> None:
        try:
            EXPORT_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
            path = EXPORT_DIR / safe_name(name)
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                stream.write(text.rstrip("\n") + "\n")
            os.chmod(path, 0o600)
            self.set_message(f"已保存到 {path}")
        except OSError as error:
            self.set_message(f"保存失败：{error}", "error")


# ---------------------------------------------------------------------------
# entry points


def selftest(database: str) -> int:
    store = Store(database)
    with store.transaction(False) as connection:
        settings = {row["key"]: row["value"] for row in connection.execute("SELECT key,value FROM settings")}
        counts = {
            table: connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in ("nodes", "groups", "group_nodes", "subscriptions", "members", "audit")
        }
    print(json.dumps({"settings": settings, "counts": counts}, ensure_ascii=False, indent=2))
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="vpn-tui", description="VPN manager terminal UI")
    parser.add_argument(
        "--database",
        default=os.environ.get("VPN_DATABASE", "/var/lib/vpn-manager/controller.sqlite3"),
    )
    parser.add_argument("--selftest", action="store_true")
    args = parser.parse_args(argv)
    if args.selftest:
        return selftest(args.database)
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("vpn-tui 需要交互式终端；请通过 ssh -t 运行。", file=sys.stderr)
        return 2
    os.environ.setdefault("ESCDELAY", "25")
    try:
        curses.wrapper(lambda screen: App(screen, args.database).loop())
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
