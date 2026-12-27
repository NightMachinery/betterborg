"""`.tex FORMULA`: the formula as an image (admins)."""

import asyncio
from functools import partial
import os
from pathlib import Path
import shutil
import tempfile

from telethon import events
from uniborg import util

TIMEOUT_SECONDS = 60
DPI = 600
#: The page is as large as the formula. Packages that a host may lack are used
#: only where they are installed.
DOCUMENT = r"""\documentclass[12pt]{article}
\IfFileExists{mathalpha.sty}{\usepackage[bb=boondox]{mathalpha}}{}
\usepackage{amsmath,amssymb}
\IfFileExists{bbm.sty}{\usepackage{bbm}}{}
\newsavebox\formula
\begin{document}
\sbox\formula{\(\displaystyle
%s
\)}
\ifdim\wd\formula=0pt \errmessage{The formula shows nothing}\fi
\ifdim\wd\formula>1000pt \errmessage{The formula is too wide}\fi
\ifdim\dimexpr\ht\formula+\dp\formula>1000pt \errmessage{The formula is too tall}\fi
\pdfpagewidth=\dimexpr\wd\formula+8pt\relax
\pdfpageheight=\dimexpr\ht\formula+\dp\formula+8pt\relax
\hoffset=\dimexpr4pt-1in\relax
\voffset=\hoffset
\shipout\box\formula
\end{document}
"""


class TexError(Exception):
    """Carries what the user should read."""


async def _run(*command, cwd, env=None) -> int:
    process = await asyncio.create_subprocess_exec(
        *command,
        cwd=cwd,
        env=env,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        return await asyncio.wait_for(process.wait(), TIMEOUT_SECONDS)
    except TimeoutError:
        raise TexError(f"{command[0]} took over {TIMEOUT_SECONDS} s.") from None
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


def _errors(log: Path) -> str:
    lines = log.read_text(errors="replace").splitlines() if log.exists() else []
    found = [line for line in lines if line.startswith(("!", "l."))]
    return "\n".join(found[:6]) or "LaTeX failed without a message."


async def render(tex: str, target: Path) -> None:
    """Writes TEX, a formula, to the PNG file TARGET; raises TexError.

    The formula reaches LaTeX in a file, and no shell runs. LaTeX may start no
    program (`-no-shell-escape`), reads and writes only its own folder and its
    installation (`openin_any`, `openout_any`), and gets none of the bot's
    environment.
    """
    with tempfile.TemporaryDirectory(prefix="tex_") as folder:
        folder = Path(folder)
        (folder / "main.tex").write_text(DOCUMENT % tex)
        failed = await _run(
            "pdflatex",
            "-no-shell-escape",
            "-interaction=nonstopmode",
            "-halt-on-error",
            "main.tex",
            cwd=folder,
            env={
                "PATH": os.environ.get("PATH", os.defpath),
                "HOME": os.environ.get("HOME", str(folder)),
                "openin_any": "p",
                "openout_any": "p",
            },
        )
        if failed:
            raise TexError(_errors(folder / "main.log"))
        if await _run(
            *("pdftoppm", "-png", "-gray", "-singlefile", "-r", str(DPI)),
            *("main.pdf", "page"),
            cwd=folder,
        ):
            raise TexError("The page could not be turned into an image.")
        shutil.copyfile(folder / "page.png", target)


async def _render_into(tex, *, cwd, event):
    try:
        await render(tex, Path(cwd) / "formula.png")
    except TexError as error:
        await event.reply(str(error), parse_mode=None)


@borg.on(events.NewMessage(pattern=r"^\.tex\s+(.+)$"))
async def tex_handler(event):
    if not (await util.isAdmin(event) and event.message.forward is None):
        return
    await util.run_and_upload(
        event=event, to_await=partial(_render_into, event.pattern_match.group(1))
    )
