"""Attachment thumbnails rendered out of process (LEX-3062, rich notifications S6).

Each render runs ``python -I -m volundr.thumbnail_render`` in a new session (its own
process group) with a minimal environment: no secrets, no proxy settings, no display
or bus. ``HOME`` is a directory under ``work_dir`` that only the renderer uses (font
caches live there), and every render gets a fresh directory under ``work_dir`` for its
Chromium profile and output, removed afterwards. The render's deadline is hard: when
it passes, the whole process group (the program, Chromium, pdftoppm) is killed and
the render settles ``failed`` (``timed_out``).

Chromium and pdftoppm are found once, at construction. A path set in configuration
that does not exist is fatal; when none is set and none is installed, the kinds that
need it settle ``failed`` with the remedy (``unavailable``) and ``/health`` says so.
"""

from __future__ import annotations

import asyncio
import glob
import json
import logging
import os
import shutil
import signal
import sys
import tempfile
from pathlib import Path
from typing import Any

from niuu.domain.notifications import AttachmentKind
from volundr.domain.notification_ports import AttachmentThumbnailRenderer
from volundr.domain.notifications import RenderedThumbnail, ThumbnailOutcome, ThumbnailRenderError

logger = logging.getLogger(__name__)

RENDER_MODULE = "volundr.thumbnail_render"
#: The same program inside a compiled ``niuu`` binary, which has no ``-m``.
FROZEN_SUBCOMMAND = ("platform", "thumbnail-render")

#: Where Chromium is looked for when ``chromium_path`` is not set, best first.
#: Playwright's headless shell starts fastest and is a plain binary; the snap
#: ``chromium-browser`` cannot read hidden directories under ``$HOME``.
CHROMIUM_CANDIDATES = (
    "~/.cache/ms-playwright/chromium_headless_shell-*/chrome-headless-shell-*/chrome-headless-shell",
    "~/.cache/ms-playwright/chromium-*/chrome-linux*/chrome",
    "/usr/bin/chromium",
    "/usr/lib/chromium/chromium",
    "/usr/bin/google-chrome",
)

#: The Markdown rendered once at start so the first real render does not pay for
#: building the renderer's font caches.
WARM_UP_MARKDOWN = "# Forge\n\nThumbnail renderer warm-up.\n"


def find_chromium(configured: str) -> str:
    """The Chromium to use: ``configured`` (which must exist), else the newest found."""
    if configured:
        path = Path(configured).expanduser()
        if not path.is_file() or not os.access(path, os.X_OK):
            raise ValueError(
                f"notifications.attachments.thumbnails.chromium_path={configured!r} is not "
                "an executable file; fix it, or leave it empty to look for one"
            )
        return str(path)
    for pattern in CHROMIUM_CANDIDATES:
        matches = sorted(glob.glob(os.path.expanduser(pattern)), reverse=True)
        for match in matches:
            if os.access(match, os.X_OK):
                return match
    return ""


def find_pdftoppm(configured: str) -> str:
    """The pdftoppm to use: ``configured`` (which must exist), else the one on PATH."""
    if configured:
        path = Path(configured).expanduser()
        if not path.is_file() or not os.access(path, os.X_OK):
            raise ValueError(
                f"notifications.attachments.thumbnails.pdftoppm_path={configured!r} is not "
                "an executable file; fix it, or leave it empty to use the one on PATH"
            )
        return str(path)
    return shutil.which("pdftoppm") or ""


def render_command(python_executable: str = "") -> list[str]:
    """How to start the render program: ``python -I -m volundr.thumbnail_render``, or the
    compiled binary's hidden subcommand. ``-I`` keeps the environment and the working
    directory out of the program's imports."""
    if not python_executable and (getattr(sys, "frozen", False) or "__compiled__" in globals()):
        return [sys.executable, *FROZEN_SUBCOMMAND]
    return [python_executable or sys.executable, "-I", "-m", RENDER_MODULE]


class SubprocessThumbnailRenderer(AttachmentThumbnailRenderer):
    """Renders each thumbnail in a killable child process (see the module docstring)."""

    def __init__(
        self,
        *,
        work_dir: str,
        timeout_seconds: float,
        warm_up_timeout_seconds: float,
        max_edge: int,
        max_bytes: int,
        viewport_width: int,
        viewport_height: int,
        jpeg_quality: int,
        min_jpeg_quality: int,
        jpeg_quality_step: int,
        chromium_path: str = "",
        chromium_sandbox: bool = True,
        pdftoppm_path: str = "",
        python_executable: str = "",
    ) -> None:
        if timeout_seconds <= 0 or warm_up_timeout_seconds <= 0:
            raise ValueError("timeout_seconds and warm_up_timeout_seconds must be positive")
        if not 1 <= min_jpeg_quality <= jpeg_quality <= 95 or jpeg_quality_step < 1:
            raise ValueError("need 1 <= min_jpeg_quality <= jpeg_quality <= 95 and a step >= 1")
        self._work_dir = Path(work_dir).expanduser()
        self._work_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._home = self._work_dir / "home"
        self._home.mkdir(exist_ok=True, mode=0o700)
        self._timeout = timeout_seconds
        self._warm_up_timeout = warm_up_timeout_seconds
        self._command = render_command(python_executable)
        self._chromium = find_chromium(chromium_path)
        self._pdftoppm = find_pdftoppm(pdftoppm_path)
        self._chromium_sandbox = chromium_sandbox
        self._settings = {
            "max_edge": max_edge,
            "max_bytes": max_bytes,
            "jpeg_quality": jpeg_quality,
            "min_jpeg_quality": min_jpeg_quality,
            "jpeg_quality_step": jpeg_quality_step,
            "viewport_width": viewport_width,
            "viewport_height": viewport_height,
        }
        self.warmed_up: bool | None = None
        if not self._chromium:
            logger.error(
                "No Chromium found for HTML and Markdown attachment thumbnails; they will "
                "settle failed until one is installed (Playwright's chromium-headless-shell) "
                "or notifications.attachments.thumbnails.chromium_path is set"
            )
        if not self._pdftoppm:
            logger.error(
                "No pdftoppm found for PDF attachment thumbnails; they will settle failed "
                "until poppler-utils is installed or "
                "notifications.attachments.thumbnails.pdftoppm_path is set"
            )

    def describe(self) -> dict[str, object]:
        return {
            "chromium": self._chromium or None,
            "chromium_sandbox": self._chromium_sandbox,
            "pdftoppm": self._pdftoppm or None,
            "timeout_seconds": self._timeout,
            "warmed_up": self.warmed_up,
        }

    async def warm_up(self) -> None:
        """Render one small Markdown page so the font caches exist before real work.

        A failure is logged at error and shown on ``/health`` (``warmed_up: false``);
        renders still run, and the first may then exceed its deadline.
        """
        if not self._chromium:
            return
        sample = self._work_dir / "warm-up.md"
        sample.write_text(WARM_UP_MARKDOWN, encoding="utf-8")
        try:
            await self._run(AttachmentKind.MARKDOWN, sample, self._warm_up_timeout)
        except ThumbnailRenderError as exc:
            self.warmed_up = False
            logger.error("Thumbnail renderer warm-up failed: %s", exc)
            return
        self.warmed_up = True
        logger.info("Thumbnail renderer warmed up (Chromium %s)", self._chromium)

    async def render(self, kind: AttachmentKind, source: Path) -> RenderedThumbnail:
        return await self._run(kind, source, self._timeout)

    async def _run(self, kind: AttachmentKind, source: Path, timeout: float) -> RenderedThumbnail:
        render_dir = Path(tempfile.mkdtemp(prefix="render-", dir=self._work_dir))
        try:
            return await self._run_in(kind, source, timeout, render_dir)
        finally:
            shutil.rmtree(render_dir)

    async def _run_in(
        self, kind: AttachmentKind, source: Path, timeout: float, render_dir: Path
    ) -> RenderedThumbnail:
        request = {
            "kind": kind.value,
            "input": str(source),
            "work_dir": str(render_dir),
            "chromium": self._chromium,
            "chromium_sandbox": self._chromium_sandbox,
            "pdftoppm": self._pdftoppm,
            **self._settings,
        }
        process = await asyncio.create_subprocess_exec(
            *self._command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=render_dir,
            env=self._environment(),
            start_new_session=True,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(json.dumps(request).encode()), timeout=timeout
            )
        except TimeoutError:
            raise ThumbnailRenderError(
                f"rendering the {kind.value} thumbnail took longer than "
                f"notifications.attachments.thumbnails.render_timeout_seconds={timeout:g}",
                outcome=ThumbnailOutcome.FAILED,
                reason_code="timed_out",
            ) from None
        finally:
            await self._kill_group(process)
        return self._result(kind, process.returncode, stdout, stderr, render_dir)

    def _environment(self) -> dict[str, str]:
        """Only what the renderer needs: never the server's secrets or proxy settings."""
        return {
            "HOME": str(self._home),
            "PATH": os.defpath,
            "LANG": "C.UTF-8",
            "TMPDIR": str(self._work_dir),
        }

    @staticmethod
    async def _kill_group(process: asyncio.subprocess.Process) -> None:
        """Kill the render's process group (Chromium and pdftoppm included)."""
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        if process.returncode is None:
            await process.wait()

    def _result(
        self,
        kind: AttachmentKind,
        returncode: int | None,
        stdout: bytes,
        stderr: bytes,
        render_dir: Path,
    ) -> RenderedThumbnail:
        try:
            answer: dict[str, Any] = json.loads(stdout)
        except ValueError:
            tail = stderr.decode("utf-8", "replace").strip().splitlines()[-1:] or ["no output"]
            raise ThumbnailRenderError(
                f"the {kind.value} renderer crashed (exit {returncode}): {tail[0]}",
                outcome=ThumbnailOutcome.FAILED,
                reason_code="render_failed",
            ) from None
        if answer.get("blocked"):
            logger.info(
                "Thumbnail render of a %s attachment refused %d request(s): %s",
                kind.value,
                len(answer["blocked"]),
                ", ".join(answer["blocked"]),
            )
        if not answer.get("ok"):
            raise ThumbnailRenderError(
                str(answer.get("reason") or "no thumbnail"),
                outcome=ThumbnailOutcome(answer.get("outcome", ThumbnailOutcome.FAILED.value)),
                reason_code=str(answer.get("code") or "render_failed"),
            )
        content = (render_dir / "thumb").read_bytes()
        if len(content) > self._settings["max_bytes"]:
            raise ThumbnailRenderError(
                f"the renderer returned {len(content)} bytes, over "
                f"notifications.attachments.thumbnails.max_bytes={self._settings['max_bytes']}",
                outcome=ThumbnailOutcome.FAILED,
                reason_code="render_failed",
            )
        return RenderedThumbnail(
            mime=str(answer["mime"]),
            width=int(answer["width"]),
            height=int(answer["height"]),
            content=content,
        )
