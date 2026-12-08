"""The real thumbnail renderer (LEX-3062, rich notifications S6; design §4 and §12).

Out of process: each kind renders within the size bound, a render past its deadline
is killed with its whole process group and settles ``timed_out``, and an HTML
attachment with a remote image, a local-server image, a ``file://`` image and a
script renders without any network request, without reading the local file and
without running the script.

In process: the render program's encoding, kinds and DevTools client, so its code
is covered where the subprocess is not measured.

Chromium (Playwright's headless shell or a system one) and pdftoppm are needed for
the HTML/Markdown and PDF renders; those tests are skipped where they are missing.
"""

from __future__ import annotations

import http.server
import io
import json
import os
import random
import shutil
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from niuu.domain.notifications import AttachmentKind
from volundr import thumbnail_render
from volundr.adapters.outbound import subprocess_thumbnails
from volundr.adapters.outbound.subprocess_thumbnails import (
    SubprocessThumbnailRenderer,
    find_chromium,
    find_pdftoppm,
)
from volundr.domain.notifications import ThumbnailOutcome, ThumbnailRenderError
from volundr.thumbnail_markdown import markdown_document

CHROMIUM = find_chromium("")
PDFTOPPM = find_pdftoppm("")
needs_chromium = pytest.mark.skipif(not CHROMIUM, reason="no Chromium on this host")
needs_pdftoppm = pytest.mark.skipif(not PDFTOPPM, reason="no pdftoppm on this host")

MAX_BYTES = 512 * 1024
#: The renders below run on a shared test host; the 1 s production deadline is for an
#: idle Forge, so the tests allow more to stay deterministic under a parallel suite.
TEST_TIMEOUT = 20.0


def renderer(tmp_path: Path, **overrides) -> SubprocessThumbnailRenderer:
    values = {
        "work_dir": str(tmp_path / "thumbs"),
        "timeout_seconds": TEST_TIMEOUT,
        "warm_up_timeout_seconds": 30.0,
        "max_edge": 1024,
        "max_bytes": MAX_BYTES,
        "viewport_width": 1024,
        "viewport_height": 1366,
        "jpeg_quality": 85,
        "min_jpeg_quality": 40,
        "jpeg_quality_step": 10,
    }
    return SubprocessThumbnailRenderer(**{**values, **overrides})


def png(path: Path, size: tuple[int, int] = (3000, 2000), color=(30, 90, 200)) -> Path:
    image = Image.new("RGB", size, color)
    inset_x, inset_y = size[0] // 10, size[1] // 10
    ImageDraw.Draw(image).rectangle(
        [inset_x, inset_y, size[0] - inset_x, size[1] - inset_y], fill=color
    )
    image.save(path, format="PNG")
    return path


def two_page_pdf(path: Path) -> Path:
    first = Image.new("RGB", (612, 792), "white")
    ImageDraw.Draw(first).rectangle([40, 40, 572, 200], fill=(200, 30, 30))
    second = Image.new("RGB", (612, 792), (20, 160, 20))
    first.save(path, save_all=True, append_images=[second])
    return path


def decoded(content: bytes) -> Image.Image:
    image = Image.open(io.BytesIO(content))
    image.load()
    return image


def is_red(pixel: tuple[int, ...]) -> bool:
    r, g, b = pixel[:3]
    return r > 200 and g < 60 and b < 60


class Hits(http.server.BaseHTTPRequestHandler):
    log: list[str] = []

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        Hits.log.append(self.path)
        self.send_response(200)
        self.send_header("content-type", "image/png")
        self.end_headers()
        buffer = io.BytesIO()
        Image.new("RGB", (8, 8), (255, 0, 0)).save(buffer, format="PNG")
        self.wfile.write(buffer.getvalue())

    def log_message(self, *args) -> None:
        pass


@pytest.fixture
def local_server() -> Iterator[str]:
    Hits.log = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Hits)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


class TestEachKind:
    async def test_image_is_scaled_to_1024_and_fits(self, tmp_path):
        thumb = await renderer(tmp_path).render(AttachmentKind.IMAGE, png(tmp_path / "a.png"))
        assert (thumb.mime, thumb.width, thumb.height) == ("image/jpeg", 1024, 683)
        assert len(thumb.content) <= MAX_BYTES
        assert decoded(thumb.content).size == (1024, 683)

    async def test_a_small_transparent_image_stays_png_at_its_size(self, tmp_path):
        source = tmp_path / "icon.png"
        Image.new("RGBA", (64, 32), (0, 0, 0, 0)).save(source)
        thumb = await renderer(tmp_path).render(AttachmentKind.IMAGE, source)
        assert (thumb.mime, thumb.width, thumb.height) == ("image/png", 64, 32)

    @needs_pdftoppm
    async def test_pdf_page_one_at_1024(self, tmp_path):
        thumb = await renderer(tmp_path).render(
            AttachmentKind.PDF, two_page_pdf(tmp_path / "t.pdf")
        )
        assert max(thumb.width, thumb.height) == 1024
        assert len(thumb.content) <= MAX_BYTES
        image = decoded(thumb.content).convert("RGB")
        # Page 1 (white with a red band), not page 2 (green).
        assert is_red(image.getpixel((thumb.width // 2, 100)))
        assert image.getpixel((thumb.width // 2, thumb.height - 20))[1] > 200

    @needs_chromium
    async def test_html_is_a_screenshot_of_the_top(self, tmp_path):
        source = tmp_path / "page.html"
        source.write_text(
            "<!doctype html><body style='margin:0;background:#1040c0'>"
            "<div style='height:5000px'></div></body>"
        )
        thumb = await renderer(tmp_path).render(AttachmentKind.HTML, source)
        # 1024x1366 viewport scaled to 1024 on its long side.
        assert (thumb.width, thumb.height) == (768, 1024)
        assert len(thumb.content) <= MAX_BYTES
        r, g, b = decoded(thumb.content).convert("RGB").getpixel((300, 300))
        assert b > 150 and r < 60

    @needs_chromium
    async def test_markdown_renders_in_the_lexi_preview_style(self, tmp_path):
        source = tmp_path / "digest.md"
        source.write_text("# Afternoon digest\n\n- Pricing call moved to **Thu**\n")
        thumb = await renderer(tmp_path).render(AttachmentKind.MARKDOWN, source)
        assert (thumb.width, thumb.height) == (768, 1024)
        assert len(thumb.content) <= MAX_BYTES
        # The Lexi dark surface (#0A0E1A) in an empty corner.
        r, g, b = decoded(thumb.content).convert("RGB").getpixel((700, 1000))
        assert r < 30 and g < 30 and b < 45

    async def test_other_kinds_have_no_thumbnail(self, tmp_path):
        source = tmp_path / "words.txt"
        source.write_text("words")
        with pytest.raises(ThumbnailRenderError) as caught:
            await renderer(tmp_path).render(AttachmentKind.TEXT, source)
        assert (caught.value.outcome, caught.value.reason_code) == (
            ThumbnailOutcome.NONE,
            "unsupported",
        )

    async def test_a_thumbnail_that_cannot_fit_is_none_and_names_the_knob(self, tmp_path):
        noise = Image.frombytes("RGB", (1024, 1024), random.Random(7).randbytes(1024 * 1024 * 3))
        noise.save(tmp_path / "noise.png")
        with pytest.raises(ThumbnailRenderError) as caught:
            await renderer(tmp_path, max_bytes=4096).render(
                AttachmentKind.IMAGE, tmp_path / "noise.png"
            )
        assert caught.value.outcome is ThumbnailOutcome.NONE
        assert caught.value.reason_code == "too_large"
        assert "thumbnails.max_bytes=4096" in str(caught.value)

    async def test_an_undecodable_image_fails(self, tmp_path):
        source = tmp_path / "broken.png"
        source.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
        with pytest.raises(ThumbnailRenderError) as caught:
            await renderer(tmp_path).render(AttachmentKind.IMAGE, source)
        assert caught.value.outcome is ThumbnailOutcome.FAILED
        assert "could not be decoded" in str(caught.value)

    async def test_each_render_directory_is_removed(self, tmp_path):
        r = renderer(tmp_path)
        await r.render(AttachmentKind.IMAGE, png(tmp_path / "a.png"))
        assert sorted(p.name for p in (tmp_path / "thumbs").iterdir()) == ["home"]


class TestSecurity:
    @needs_chromium
    async def test_html_makes_no_request_runs_no_script_and_reads_no_file(
        self, tmp_path, local_server, caplog
    ):
        red = png(tmp_path / "red.png", size=(64, 64), color=(255, 0, 0))
        source = tmp_path / "attack.html"
        source.write_text(
            "<!doctype html><html><head>"
            f"<link rel='stylesheet' href='{local_server}/style.css'>"
            f"<meta http-equiv='refresh' content='0;url={local_server}/refresh'>"
            "</head><body style='margin:0;background:#ffffff'>"
            f"<img src='{local_server}/pixel.png' width='10' height='10'>"
            "<img src='https://example.com/remote.png' width='10' height='10'>"
            f"<img src='file://{red}' style='position:absolute;left:0;top:0;"
            "width:1024px;height:1366px'>"
            f"<iframe src='{local_server}/frame'></iframe>"
            "<script>document.body.style.background='#ff0000';"
            f"new Image().src='{local_server}/from-script';"
            f"fetch('{local_server}/fetch');</script>"
            "</body></html>"
        )
        with caplog.at_level("INFO", logger=subprocess_thumbnails.__name__):
            thumb = await renderer(tmp_path).render(AttachmentKind.HTML, source)
        time.sleep(0.2)  # anything that slipped out would have arrived by now
        assert Hits.log == []
        image = decoded(thumb.content).convert("RGB")
        # Neither the script (red background) nor the local file (red image) shows.
        for point in [(5, 5), (380, 500), (700, 1000)]:
            assert not is_red(image.getpixel(point)), point
        refused = " ".join(record.getMessage() for record in caplog.records)
        assert f"{local_server}/pixel.png" in refused
        assert "https://example.com/remote.png" in refused

    def test_the_renderer_gets_no_secrets_from_the_server_environment(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FORGE_EXAMPLE_TOKEN", "do-not-pass")
        monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
        env = renderer(tmp_path)._environment()
        assert set(env) == {"HOME", "PATH", "LANG", "TMPDIR"}
        assert env["HOME"] == str(tmp_path / "thumbs" / "home")

    def test_chromium_runs_headless_with_its_sandbox_and_no_network(self, tmp_path):
        request = thumbnail_render.RenderRequest.from_json(
            render_request(tmp_path, chromium="/opt/chrome", chromium_sandbox=True)
        )
        argv = thumbnail_render.chromium_argv(request, tmp_path / "profile")
        assert argv[0] == "/opt/chrome"
        assert "--no-sandbox" not in argv
        assert "--blink-settings=scriptEnabled=false" in argv
        assert "--host-resolver-rules=MAP * ~NOTFOUND" in argv
        assert f"--user-data-dir={tmp_path / 'profile'}" in argv
        unsandboxed = thumbnail_render.RenderRequest.from_json(
            render_request(tmp_path, chromium="/opt/chrome", chromium_sandbox=False)
        )
        assert "--no-sandbox" in thumbnail_render.chromium_argv(unsandboxed, tmp_path)


class TestDeadlineAndFailures:
    async def test_a_render_past_its_deadline_is_killed_with_its_process_group(self, tmp_path):
        pidfile = tmp_path / "grandchild.pid"
        slow = tmp_path / "slow-python"
        slow.write_text(f"#!/bin/sh\nsleep 60 &\necho $! > {pidfile}\nsleep 60\n")
        slow.chmod(0o755)
        r = renderer(tmp_path, timeout_seconds=0.5, python_executable=str(slow))
        started = time.monotonic()
        with pytest.raises(ThumbnailRenderError) as caught:
            await r.render(AttachmentKind.IMAGE, png(tmp_path / "a.png"))
        assert time.monotonic() - started < 5
        assert (caught.value.outcome, caught.value.reason_code) == (
            ThumbnailOutcome.FAILED,
            "timed_out",
        )
        assert "render_timeout_seconds=0.5" in str(caught.value)
        grandchild = int(pidfile.read_text())
        for _ in range(50):
            if not _alive(grandchild):
                break
            time.sleep(0.05)
        assert not _alive(grandchild)

    async def test_a_crashed_renderer_fails_with_its_last_words(self, tmp_path):
        crash = tmp_path / "crash-python"
        crash.write_text("#!/bin/sh\necho 'Segmentation fault' >&2\nexit 139\n")
        crash.chmod(0o755)
        with pytest.raises(ThumbnailRenderError) as caught:
            await renderer(tmp_path, python_executable=str(crash)).render(
                AttachmentKind.IMAGE, png(tmp_path / "a.png")
            )
        assert caught.value.reason_code == "render_failed"
        assert "exit 139" in str(caught.value) and "Segmentation fault" in str(caught.value)

    async def test_bytes_over_the_bound_from_the_renderer_are_refused(self, tmp_path):
        liar = tmp_path / "liar-python"
        liar.write_text(
            "#!/bin/sh\nhead -c 9000 /dev/zero > thumb\n"
            'echo \'{"ok": true, "mime": "image/jpeg", "width": 1, "height": 1}\'\n'
        )
        liar.chmod(0o755)
        with pytest.raises(ThumbnailRenderError, match="over"):
            await renderer(tmp_path, python_executable=str(liar), max_bytes=4096).render(
                AttachmentKind.IMAGE, png(tmp_path / "a.png")
            )

    async def test_no_chromium_installed_fails_html_with_the_remedy(self, tmp_path, monkeypatch):
        monkeypatch.setattr(subprocess_thumbnails, "CHROMIUM_CANDIDATES", ())
        r = renderer(tmp_path)
        assert r.describe()["chromium"] is None
        await r.warm_up()  # nothing to warm without Chromium
        assert r.describe()["warmed_up"] is None
        source = tmp_path / "p.html"
        source.write_text("<p>x</p>")
        with pytest.raises(ThumbnailRenderError) as caught:
            await r.render(AttachmentKind.HTML, source)
        assert caught.value.reason_code == "unavailable"
        assert "chromium_path" in str(caught.value)

    async def test_no_pdftoppm_installed_fails_pdf_with_the_remedy(self, tmp_path, monkeypatch):
        monkeypatch.setattr(subprocess_thumbnails.shutil, "which", lambda name: None)
        r = renderer(tmp_path)
        assert r.describe()["pdftoppm"] is None
        with pytest.raises(ThumbnailRenderError) as caught:
            await r.render(AttachmentKind.PDF, two_page_pdf(tmp_path / "t.pdf"))
        assert caught.value.reason_code == "unavailable"
        assert "pdftoppm_path" in str(caught.value)

    def test_a_configured_tool_that_does_not_exist_is_fatal(self, tmp_path):
        with pytest.raises(ValueError, match="chromium_path"):
            renderer(tmp_path, chromium_path=str(tmp_path / "no-chrome"))
        with pytest.raises(ValueError, match="pdftoppm_path"):
            renderer(tmp_path, pdftoppm_path=str(tmp_path / "no-pdftoppm"))

    def test_configured_tools_are_used(self, tmp_path):
        tool = tmp_path / "tool"
        tool.write_text("#!/bin/sh\n")
        tool.chmod(0o755)
        r = renderer(tmp_path, chromium_path=str(tool), pdftoppm_path=str(tool))
        assert r.describe()["chromium"] == str(tool)
        assert r.describe()["pdftoppm"] == str(tool)

    def test_bad_settings_are_refused(self, tmp_path):
        with pytest.raises(ValueError, match="positive"):
            renderer(tmp_path, timeout_seconds=0)
        with pytest.raises(ValueError, match="min_jpeg_quality"):
            renderer(tmp_path, min_jpeg_quality=90, jpeg_quality=80)

    async def test_a_failed_warm_up_is_reported(self, tmp_path):
        broken = tmp_path / "broken-chrome"
        broken.write_text("#!/bin/sh\nexit 1\n")
        broken.chmod(0o755)
        r = renderer(tmp_path, chromium_path=str(broken))
        await r.warm_up()
        assert r.describe()["warmed_up"] is False

    @needs_chromium
    async def test_warm_up_renders_once(self, tmp_path):
        r = renderer(tmp_path)
        await r.warm_up()
        assert r.describe()["warmed_up"] is True


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        with open(f"/proc/{pid}/stat") as stat:
            return stat.read().split()[2] != "Z"
    except FileNotFoundError:
        return False


# -- the render program, in process --------------------------------------------------


def render_request(tmp_path: Path, **overrides) -> dict:
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    return {
        "kind": "image",
        "input": str(tmp_path / "in"),
        "work_dir": str(work),
        "max_edge": 1024,
        "max_bytes": MAX_BYTES,
        "jpeg_quality": 85,
        "min_jpeg_quality": 40,
        "jpeg_quality_step": 10,
        "viewport_width": 1024,
        "viewport_height": 1366,
        "chromium": CHROMIUM,
        "chromium_sandbox": True,
        "pdftoppm": PDFTOPPM,
        **overrides,
    }


def run_main(tmp_path: Path, monkeypatch, **overrides) -> dict:
    request = render_request(tmp_path, **overrides)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(request)))
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    monkeypatch.setattr(thumbnail_render, "_BLOCKED", [])
    assert thumbnail_render.main() == 0
    return json.loads(out.getvalue())


class TestRenderProgram:
    def test_main_writes_the_thumbnail_and_its_shape(self, tmp_path, monkeypatch):
        png(tmp_path / "in")
        answer = run_main(tmp_path, monkeypatch)
        assert answer == {
            "ok": True,
            "mime": "image/jpeg",
            "width": 1024,
            "height": 683,
            "blocked": [],
        }
        assert decoded((tmp_path / "work" / "thumb").read_bytes()).size == (1024, 683)

    def test_main_answers_an_unsupported_kind(self, tmp_path, monkeypatch):
        answer = run_main(tmp_path, monkeypatch, kind="office")
        assert (answer["ok"], answer["outcome"], answer["code"]) == (False, "none", "unsupported")

    def test_a_large_transparent_image_falls_back_to_jpeg_on_white(self, tmp_path):
        noise = Image.frombytes("RGBA", (1024, 1024), random.Random(3).randbytes(1024 * 1024 * 4))
        request = thumbnail_render.RenderRequest.from_json(
            render_request(tmp_path, max_bytes=400 * 1024)
        )
        encoded = thumbnail_render.fit(noise, request)
        assert encoded.mime == "image/jpeg"
        assert len(encoded.content) <= 400 * 1024

    def test_exif_orientation_is_applied(self, tmp_path):
        image = Image.new("RGB", (200, 100), "white")
        exif = Image.Exif()
        exif[0x0112] = 6  # rotate 90°
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", exif=exif)
        (tmp_path / "in").write_bytes(buffer.getvalue())
        request = thumbnail_render.RenderRequest.from_json(render_request(tmp_path))
        encoded = thumbnail_render.render(request)
        assert (encoded.width, encoded.height) == (100, 200)

    def test_pdftoppm_failure_is_reported(self, tmp_path):
        failing = tmp_path / "pdftoppm"
        failing.write_text("#!/bin/sh\necho 'Syntax Error: broken xref' >&2\nexit 1\n")
        failing.chmod(0o755)
        request = thumbnail_render.RenderRequest.from_json(
            render_request(tmp_path, kind="pdf", pdftoppm=str(failing))
        )
        with pytest.raises(thumbnail_render.RenderError, match="broken xref"):
            thumbnail_render.render(request)

    def test_markdown_that_is_not_utf8_is_refused(self, tmp_path):
        (tmp_path / "in").write_bytes(b"\xff\xfe\x00bad")
        request = thumbnail_render.RenderRequest.from_json(
            render_request(tmp_path, kind="markdown")
        )
        with pytest.raises(thumbnail_render.RenderError, match="not UTF-8"):
            thumbnail_render.render(request)

    def test_markdown_document_escapes_raw_html(self):
        page = markdown_document("# Title\n\n<script>alert(1)</script>\n\n| a |\n|---|\n| 1 |\n")
        assert "<script>alert(1)</script>" not in page
        assert "&lt;script&gt;" in page
        assert "<table>" in page and "<h1>Title</h1>" in page
        assert "#0A0E1A" in page

    @needs_chromium
    def test_screenshot_in_process_reports_refused_requests(self, tmp_path, monkeypatch):
        (tmp_path / "in").write_text(
            "<body style='margin:0'><img src='https://example.com/x.png'></body>"
        )
        monkeypatch.setattr(thumbnail_render, "_BLOCKED", [])
        request = thumbnail_render.RenderRequest.from_json(render_request(tmp_path, kind="html"))
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        encoded = thumbnail_render.render(request)
        assert (encoded.width, encoded.height) == (768, 1024)
        assert thumbnail_render._BLOCKED == ["https://example.com/x.png"]


class TestDevToolsPipe:
    def _pipe(self, *messages: dict) -> thumbnail_render.DevToolsPipe:
        commands_read, commands_write = os.pipe()
        answers_read, answers_write = os.pipe()
        os.write(answers_write, b"".join(json.dumps(m).encode() + b"\0" for m in messages))
        os.close(answers_write)
        self._drain = commands_read
        return thumbnail_render.DevToolsPipe(commands_write, answers_read)

    def test_call_keeps_events_that_arrive_before_its_answer(self):
        pipe = self._pipe(
            {"method": "Page.frameStartedLoading", "params": {}},
            {"id": 99, "result": {}},
            {"id": 1, "result": {"ok": True}},
        )
        assert pipe.call("Target.getTargets") == {"ok": True}
        assert pipe.next_event() == {"method": "Page.frameStartedLoading", "params": {}}
        sent = os.read(self._drain, 4096).split(b"\0")[0]
        assert json.loads(sent) == {"id": 1, "method": "Target.getTargets", "params": {}}

    def test_an_error_answer_raises(self):
        pipe = self._pipe({"id": 1, "error": {"message": "no"}})
        with pytest.raises(thumbnail_render.RenderError, match="refused Page.navigate"):
            pipe.call("Page.navigate", {"url": "x"}, session="s")

    def test_an_error_for_an_unawaited_command_raises(self):
        pipe = self._pipe({"id": 5, "error": {"message": "no"}})
        with pytest.raises(thumbnail_render.RenderError, match="refused a command"):
            pipe.call("Page.enable")
        pipe = self._pipe({"id": 5, "error": {"message": "no"}})
        with pytest.raises(thumbnail_render.RenderError, match="refused a command"):
            pipe.next_event()

    def test_next_event_skips_answers(self):
        pipe = self._pipe({"id": 3, "result": {}}, {"method": "Page.loadEventFired"})
        assert pipe.next_event() == {"method": "Page.loadEventFired"}

    def test_a_closed_pipe_raises(self):
        pipe = self._pipe()
        with pytest.raises(thumbnail_render.RenderError, match="closed the DevTools pipe"):
            pipe.receive()


def test_find_chromium_prefers_a_found_candidate(tmp_path, monkeypatch):
    found = tmp_path / "chromium_headless_shell-9" / "chrome-headless-shell-linux" / "shell"
    found.parent.mkdir(parents=True)
    found.write_text("#!/bin/sh\n")
    found.chmod(0o755)
    monkeypatch.setattr(
        subprocess_thumbnails,
        "CHROMIUM_CANDIDATES",
        (str(tmp_path / "missing-*"), str(tmp_path / "chromium_headless_shell-*/*/shell")),
    )
    assert find_chromium("") == str(found)
    assert shutil.which("sh")  # the scripts above need a shell


def test_render_command_for_an_interpreter_and_a_compiled_binary(monkeypatch):
    import sys

    assert subprocess_thumbnails.render_command("/py") == [
        "/py",
        "-I",
        "-m",
        "volundr.thumbnail_render",
    ]
    assert subprocess_thumbnails.render_command()[0] == sys.executable
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert subprocess_thumbnails.render_command() == [
        sys.executable,
        "platform",
        "thumbnail-render",
    ]


def test_the_compiled_binary_subcommand_runs_the_render_program(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from cli.commands.platform import create_platform_commands
    from cli.config import CLISettings
    from cli.registry import PluginRegistry
    from cli.services.manager import ServiceManager

    registry = PluginRegistry()
    platform = create_platform_commands(registry, CLISettings(), ServiceManager(registry=registry))
    png(tmp_path / "in")
    request = json.dumps(render_request(tmp_path))
    monkeypatch.setattr(thumbnail_render, "_BLOCKED", [])
    result = CliRunner().invoke(platform, ["thumbnail-render"], input=request)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["ok"] is True
