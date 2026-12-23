"""Assemble and check lecture fragments, then typeset trusted TeX locally.

The structural checks and restricted TeX options are not a sandbox.
"""

import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic


_TEMPLATE = r"""\documentclass[11pt,a4paper]{article}
\usepackage[margin=24mm]{geometry}
\usepackage{iftex}
\ifPDFTeX
  \usepackage{CJKutf8}
\else
  \usepackage[UTF8,scheme=plain]{ctex}
\fi
\usepackage{amsmath,amssymb,bm,pifont}
\usepackage{tikz}
\usetikzlibrary{arrows,arrows.meta,calc,positioning,shapes.geometric}
\usepackage{tcolorbox}
\tcbuselibrary{breakable}
\definecolor{ink}{HTML}{193751}
\definecolor{jade}{HTML}{006C67}
\definecolor{clay}{HTML}{9C422B}
\usepackage[colorlinks,linkcolor=jade,urlcolor=jade]{hyperref}
\setlength{\parindent}{0pt}
\setlength{\parskip}{0.4em}
\setlength{\emergencystretch}{2em}
\numberwithin{equation}{section}

\tcbset{lecture/.style={breakable,sharp corners,boxrule=0pt,leftrule=2pt,
  colframe=#1,colback=#1!4,colbacktitle=#1!10,coltitle=#1,fonttitle=\bfseries}}
\newtcolorbox{note}[1][]{lecture=clay,title={提示},#1}
\newtcolorbox{keyresult}[1]{lecture=jade,title={#1}}
\newtcolorbox[auto counter,number within=section]{definition}[2]{%
  lecture=ink,title={定义~\thetcbcounter\quad #1},label={#2}}
\newtcolorbox[auto counter,number within=section]{example}[2]{%
  lecture=ink,title={例~\thetcbcounter\quad #1},label={#2}}
\newcommand{\ts}[1]{\text{\footnotesize\color{black!55}\texttt{[#1]}}}
\newcommand{\ednote}[1]{\ifmmode\text{\small\color{jade}（注：#1）}%
  \else{\small\color{jade}（注：#1）}\fi}
\newcommand{\uncertain}[1]{\textcolor{clay}{\ifmmode
  \text{\bfseries [不确定：}#1\text{\bfseries ]}\else\textbf{[不确定：#1]}\fi}}

\begin{document}
\ifPDFTeX\begin{CJK*}{UTF8}{gbsn}\fi
{\color{jade}\small\sffamily LECTURE NOTES\par}
{\color{ink}\LARGE\bfseries <<TITLE>>\par}
{\color{jade}\hrule height 1pt}
\renewcommand{\contentsname}{目录}
\tableofcontents
\bigskip
<<BODY>>
\ifPDFTeX\end{CJK*}\fi
\end{document}
"""

_ESCAPE = str.maketrans({
    **{ch: "\\" + ch for ch in "#$%&_{}"},
    "\\": r"\textbackslash{}", "~": r"\textasciitilde{}", "^": r"\textasciicircum{}",
    "<": r"\textless{}", ">": r"\textgreater{}",
})


def assemble(title: str, parts: list[tuple[int, str, str]], *, template: Path | None = None) -> str:
    """Interpolate plain title text and ordered TeX fragments exactly once."""
    source = _TEMPLATE if template is None else template.read_text(encoding="utf-8")
    if "<<TITLE>>" not in source or source.count("<<BODY>>") != 1:
        raise ValueError("template requires <<TITLE>> and exactly one <<BODY>>")
    # Blank lines inserted at a boundary would break a continued align environment.
    body = "\n".join(
        (f"% segment {index} {' '.join(span.splitlines())}\n" + text).rstrip()
        for index, span, text in parts
    )
    values = {"TITLE": " ".join(title.splitlines()).translate(_ESCAPE), "BODY": body}
    return re.sub(r"<<(TITLE|BODY)>>", lambda m: values[m[1]], source)


_TOKEN = re.compile(r"\\(?:[A-Za-z]+|.)|[{}]")
_OPEN = re.compile(r"\s*\{")
_LISTS = {"enumerate", "itemize", "description", "list", "trivlist"}
_REFS = {"ref", "eqref", "pageref", "autoref", "nameref"}
_FORBIDDEN = set("""
    documentclass documentstyle document enddocument usepackage RequirePackage LoadClass
    makeatletter ExplSyntaxOn endinput bye stop input include includeonly includegraphics import subimport
    InputIfFileExists IfFileExists openin openout closein closeout read readline write
    special immediate directlua latelua ShellEscape pdfobj pdffiledump pdfximage
    pdffilesize pdfmdfivesum pdffilemoddate catcode csname newread newwrite scantokens
    verbatiminput lstinputlisting graphicspath bibliographystyle bibliography addbibresource
""".split())


def _argument(text: str, pos: int) -> tuple[str | None, int]:
    """Read one braced argument; titles may contain nested math or escaped braces."""
    start = _OPEN.match(text, pos)
    if not start:
        return None, pos
    depth = 1
    for token in _TOKEN.finditer(text, start.end()):
        if token[0] == "{":
            depth += 1
        elif token[0] == "}":
            depth -= 1
            if depth == 0:
                return text[start.end():token.start()].strip(), token.end()
    return None, pos


def validate(parts: list[tuple[int, str, str]], *, complete: bool = True) -> list[str]:
    """Check a document or its prefix without expanding TeX commands."""
    errors = []
    labels: dict[str, int] = {}
    refs: dict[str, int] = {}
    envs: list[tuple[str, int]] = []
    braces: list[int] = []
    for index, _, body in parts:
        # Consume escaped symbols in pairs: \% is literal, but \\% starts a comment.
        text = re.sub(r"\\.|%[^\r\n]*", lambda m: m[0] if m[0][0] == "\\" else "", body)
        where = f"segment {index}: "
        if "^^" in text:
            errors.append(where + "unsafe TeX character escape (^^)")
        for token in _TOKEN.finditer(text):
            cmd = token[0][1:]
            if token[0] == "{":
                braces.append(index)
            elif token[0] == "}":
                if braces:
                    braces.pop()
                else:
                    errors.append(where + "unmatched closing brace")
            elif cmd in _FORBIDDEN:
                errors.append(where + f"forbidden command \\{cmd}")
            elif cmd == "item" and not any(name in _LISTS for name, _ in envs):
                errors.append(where + r"orphan \item outside a list")
            elif cmd in _REFS or cmd in ("begin", "end", "label"):
                pos = token.end()
                if cmd in _REFS and text.startswith("*", pos):
                    pos += 1
                name, pos = _argument(text, pos)
                if not name:
                    errors.append(where + f"missing argument for \\{cmd}")
                    continue
                if cmd in _REFS:
                    refs.setdefault(name, index)
                    continue
                if cmd == "end":
                    if not envs or envs[-1][0] != name:
                        expected = f", expected {envs[-1][0]}" if envs else ""
                        errors.append(where + f"unexpected \\end{{{name}}}{expected}")
                    else:
                        envs.pop()
                    continue
                if cmd == "begin":
                    if name in {"document", "filecontents", "filecontents*", "CJK", "CJK*"}:
                        errors.append(where + f"forbidden environment {name}")
                    envs.append((name, index))
                    if name not in ("example", "definition"):
                        continue
                    _, pos = _argument(text, pos)
                    label, _ = _argument(text, pos)
                    if label is None:
                        errors.append(where + f"{name} requires {{title}}{{label}}")
                    if not label:
                        continue
                    name = label
                if name in labels:
                    errors.append(where + f"duplicate label {name} (first in segment {labels[name]})")
                else:
                    labels[name] = index
    if complete:
        errors.extend(f"segment {i}: unclosed environment {name}" for name, i in envs)
        errors.extend(f"segment {i}: unclosed brace" for i in braces)
        errors.extend(f"segment {i}: missing reference {key}" for key, i in refs.items() if key not in labels)
    return errors


def engine() -> str | None:
    """Find a local Chinese-capable LaTeX engine, preferring pdfLaTeX."""
    lookup = shutil.which("kpsewhich")
    for name, packages in (("pdflatex", ("CJKutf8.sty", "c70gbsn.fd")), ("xelatex", ("ctex.sty",))):
        exe = shutil.which(name)
        if not exe:
            continue
        if lookup:
            try:
                probe = subprocess.run([lookup, f"-progname={name}", *packages],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            except subprocess.TimeoutExpired:
                continue
            if probe.returncode:
                continue
        return exe
    return None


def compile_pdf(tex: str, dest: Path, *, timeout: int = 120) -> None:
    """Typeset twice in a private directory and publish only the finished PDF."""
    exe = engine()
    if not exe:
        raise RuntimeError("install pdflatex with CJKutf8 or xelatex with ctex")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=dest.parent) as tmp:
        work = Path(tmp)
        (work / "notes.tex").write_text(tex, encoding="utf-8")
        pdf = work / "notes.pdf"
        cmd = [exe, "-no-shell-escape", "-no-parse-first-line", "-halt-on-error",
               "-interaction=nonstopmode", "-file-line-error", "-output-directory=.", "notes.tex"]
        env = os.environ | {"openin_any": "p", "openout_any": "p", "shell_escape": "f"}
        deadline = monotonic() + timeout
        for number in (1, 2):
            with (work / "console.log").open("w+b") as log:
                try:
                    proc = subprocess.run(cmd, cwd=work, env=env, stdin=subprocess.DEVNULL,
                                          stdout=log, stderr=subprocess.STDOUT, timeout=deadline - monotonic())
                except subprocess.TimeoutExpired as exc:
                    raise RuntimeError(f"LaTeX pass {number} timed out after {timeout}s") from exc
                if proc.returncode or not pdf.is_file() or not pdf.stat().st_size:
                    log.seek(max(0, log.tell() - 1200))
                    detail = log.read().decode("utf-8", errors="replace").strip()
                    raise RuntimeError(f"LaTeX pass {number} failed: {detail or 'no PDF produced'}")
            if number == 1:
                pdf.unlink()
        pdf.replace(dest)
