"""
storage.py — Tools for saving and retrieving research reports from Google Cloud Storage.

The bucket name is loaded from the REPORTS_BUCKET environment variable,
which is set from config.yaml during deployment.
"""

import os
import datetime
import json
import re
import subprocess
import tempfile
import time
from typing import Optional

from google.cloud import storage as gcs


def _get_bucket() -> str:
    """Get Cloud Storage bucket name from environment."""
    bucket = os.environ.get("REPORTS_BUCKET")
    if not bucket:
        raise EnvironmentError(
            "REPORTS_BUCKET not set. This should be configured in config.yaml "
            "and set as an environment variable in Cloud Run."
        )
    return bucket


def save_report(
    content: str,
    report_type: str,
    identifier: str,
    file_format: str = "md",
    file_suffix: str = "",
) -> dict:
    """
    Save a research report to Cloud Storage.

    Args:
        content: Report content as a string (Markdown)
        report_type: "equity" or "macro"
        identifier: Ticker symbol or macro topic slug (e.g., "AAPL", "us-interest-rates")
        file_format: File extension — "md" for Markdown (default)
        file_suffix: Optional suffix for the filename (e.g., "synthesis" for {timestamp}_synthesis.md)

    Returns:
        Dictionary with the storage path and public URL for the report.
    """
    try:
        client = gcs.Client()
        bucket = client.bucket(_get_bucket())

        timestamp = datetime.datetime.utcnow().strftime("%Y%m%d_%H%M%S")
        suffix_part = f"_{file_suffix}" if file_suffix else ""
        blob_name = f"{report_type}/{identifier}/{timestamp}{suffix_part}.{file_format}"

        blob = bucket.blob(blob_name)
        blob.upload_from_string(content, content_type="text/markdown")

        return {
            "saved": True,
            "bucket": _get_bucket(),
            "path": blob_name,
            "gcs_uri": f"gs://{_get_bucket()}/{blob_name}",
            "timestamp": timestamp,
            "size_bytes": len(content.encode("utf-8")),
        }
    except Exception as e:
        print(f"ERROR: save_report failed for {report_type}/{identifier}: {e}")
        return {
            "saved": False,
            "error": str(e),
            "report_type": report_type,
            "identifier": identifier,
        }


def load_report(blob_name: str) -> str:
    """
    Load a previously saved report from Cloud Storage.

    Args:
        blob_name: Full path within the bucket (e.g., "equity/AAPL/20260301_120000.md")

    Returns:
        Report content as a string, or error message on failure.
    """
    try:
        client = gcs.Client()
        bucket = client.bucket(_get_bucket())
        blob = bucket.blob(blob_name)
        return blob.download_as_text()
    except Exception as e:
        print(f"ERROR: load_report failed for {blob_name}: {e}")
        return f"[ERROR: Failed to load report '{blob_name}': {e}]"


def list_reports(
    report_type: Optional[str] = None,
    identifier: Optional[str] = None,
    limit: int = 20,
) -> list:
    """
    List saved reports in Cloud Storage.

    Args:
        report_type: Filter by "equity" or "macro". If None, lists all.
        identifier: Filter by ticker/topic (e.g., "AAPL"). If None, lists all.
        limit: Maximum number of results to return.

    Returns:
        List of report metadata dictionaries, newest first.
    """
    try:
        client = gcs.Client()
        bucket = client.bucket(_get_bucket())

        # Build prefix for filtering
        if report_type and identifier:
            prefix = f"{report_type}/{identifier}/"
        elif report_type:
            prefix = f"{report_type}/"
        else:
            prefix = ""

        blobs = list(bucket.list_blobs(prefix=prefix, max_results=limit))
        blobs.sort(key=lambda b: b.time_created, reverse=True)

        return [
            {
                "path": blob.name,
                "gcs_uri": f"gs://{_get_bucket()}/{blob.name}",
                "created": blob.time_created.isoformat() if blob.time_created else None,
                "size_bytes": blob.size,
            }
            for blob in blobs
        ]
    except Exception as e:
        print(f"ERROR: list_reports failed: {e}")
        return []


def save_latex_report(
    md_content: str,
    report_type: str,
    identifier: str,
    timestamp: str,
) -> dict:
    """
    Convert a Markdown report to a LaTeX .tex file using pandoc and save it to GCS.

    The .tex file is saved alongside the .md file with the same timestamp:
        {report_type}/{identifier}/{timestamp}.tex

    Args:
        md_content: Report content as Markdown string (with YAML front matter)
        report_type: "equity" or "macro"
        identifier: Ticker symbol or macro topic slug
        timestamp: Timestamp string from the original save_report() call

    Returns:
        Dictionary with storage path and status.
    """
    try:
        # Write markdown to a temp file, run pandoc, read .tex output.
        # Retry up to 3 times — pandoc YAML parse failures are occasionally
        # transient (HsYAML parser can fail on first attempt then succeed on retry).
        _PANDOC_MAX_RETRIES = 3
        tex_content = None
        last_pandoc_error = None

        # ── Pre-process body: replace '---' HR separators to prevent YAML parse errors ──
        # Pandoc parses any `---` block that follows a blank line as a YAML metadata
        # block — not just the front matter.  When the body contains '\n\n---\n'
        # (blank-line-preceded ---), pandoc tries to parse the following content as
        # YAML.  Markdown like `**Rating:** Buy` is then seen as a YAML alias
        # (`*` must be followed by alphanumeric) → "YAML parse exception at line 3".
        #
        # Fix: find where the canonical YAML front matter ends and replace all
        # '\n\n---\n' separators in the BODY with '\n\n- - -\n'.  The '- - -' form
        # is a valid Markdown horizontal rule (CommonMark spec) that pandoc converts
        # to \begin{center}\rule{...}\end{center} in LaTeX output but does NOT
        # trigger YAML metadata parsing.  Using '\n\n---\n' (single trailing newline)
        # rather than '\n\n---\n\n' catches both '\n\n---\n\n' (blank line after)
        # and '\n\n---\n## Heading' (no blank line after, e.g. the meta-block
        # separator that precedes the Executive Summary).
        _pandoc_md = md_content
        _yaml_fm_end = _pandoc_md.find('\n---\n', 4)  # find closing --- of front matter
        if _yaml_fm_end != -1:
            _body_split = _yaml_fm_end + 5  # skip past '\n---\n'
            _pandoc_md = (
                _pandoc_md[:_body_split]
                + _pandoc_md[_body_split:].replace('\n\n---\n', '\n\n- - -\n')
            )

        for _pandoc_attempt in range(1, _PANDOC_MAX_RETRIES + 1):
            with tempfile.TemporaryDirectory() as tmpdir:
                md_path = os.path.join(tmpdir, "report.md")
                tex_path = os.path.join(tmpdir, "report.tex")

                with open(md_path, "w", encoding="utf-8") as f:
                    f.write(_pandoc_md)

                result = subprocess.run(
                    # See save_pdf_report: disable whitespace/grid table detection so
                    # aligned prose isn't mis-parsed as a table; keep pipe_tables.
                    [
                        "pandoc", md_path,
                        "--from=markdown-simple_tables-multiline_tables-grid_tables",
                        "--standalone", "-o", tex_path,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=120,
                )

                if result.returncode == 0:
                    with open(tex_path, "r", encoding="utf-8") as f:
                        tex_content = f.read()
                    if _pandoc_attempt > 1:
                        print(
                            f"[save_latex_report] pandoc succeeded on attempt "
                            f"{_pandoc_attempt}/{_PANDOC_MAX_RETRIES} for "
                            f"{report_type}/{identifier}"
                        )
                    break
                else:
                    last_pandoc_error = result.stderr.strip()
                    # Log diagnostics against the pre-processed content sent to pandoc
                    _yaml_end = _pandoc_md.find('\n---\n', 4)
                    _body_start = repr(_pandoc_md[_yaml_end + 5: _yaml_end + 505]) if _yaml_end != -1 else repr(_pandoc_md[300:600])
                    print(
                        f"[save_latex_report] pandoc attempt {_pandoc_attempt}/"
                        f"{_PANDOC_MAX_RETRIES} failed for {report_type}/{identifier}.\n"
                        f"  stderr: {last_pandoc_error}\n"
                        f"  total_chars: {len(_pandoc_md)}\n"
                        f"  yaml_header[:300]: {repr(_pandoc_md[:300])}\n"
                        f"  body_start[0:500]: {_body_start}"
                    )
                    if _pandoc_attempt < _PANDOC_MAX_RETRIES:
                        time.sleep(2)

        if tex_content is None:
            raise RuntimeError(f"pandoc failed after {_PANDOC_MAX_RETRIES} attempts: {last_pandoc_error}")

        # Upload .tex to GCS
        client = gcs.Client()
        bucket = client.bucket(_get_bucket())
        blob_name = f"{report_type}/{identifier}/{timestamp}.tex"
        blob = bucket.blob(blob_name)
        blob.upload_from_string(tex_content, content_type="application/x-tex")

        return {
            "saved": True,
            "bucket": _get_bucket(),
            "path": blob_name,
            "gcs_uri": f"gs://{_get_bucket()}/{blob_name}",
            "size_bytes": len(tex_content.encode("utf-8")),
        }

    except Exception as e:
        print(f"ERROR: save_latex_report failed for {report_type}/{identifier}: {e}")
        return {
            "saved": False,
            "error": str(e),
            "report_type": report_type,
            "identifier": identifier,
        }


_REPORT_CSS = """
/* ═══════════════════════════════════════════════════════
   AI Research Pipeline — Professional Research Report PDF
   ═══════════════════════════════════════════════════════ */

/* ── Page geometry ─────────────────────────────────────── */
@page {
    size: letter;
    margin: 1in 0.9in 1.15in 0.9in;
    @bottom-center {
        content: counter(page) " of " counter(pages);
        font-size: 8.5pt;
        color: #8a8a8a;
        font-family: "Liberation Sans", Arial, sans-serif;
    }
    @top-right {
        content: "AI Research Pipeline  ·  Confidential";
        font-size: 7.5pt;
        color: #b0b8c8;
        font-family: "Liberation Sans", Arial, sans-serif;
    }
}
/* First page: cover — suppress running header/footer */
@page :first {
    margin: 0;
    @top-right   { content: ""; }
    @bottom-center { content: ""; }
}
/* Second page: TOC — suppress running header */
@page :nth(2) {
    @top-right { content: ""; }
}

/* ── Cover page (pandoc header#title-block-header) ─────── */
header#title-block-header {
    background-color: #0b1d40;
    color: #ffffff;
    padding: 2in 1in 1.5in 1in;
    min-height: 11in;
    box-sizing: border-box;
    page-break-after: always;
    display: block;
}
header#title-block-header .title {
    font-family: "Liberation Sans", Arial, sans-serif;
    font-size: 26pt;
    font-weight: 700;
    color: #ffffff;
    border: none;
    margin: 0 0 16pt 0;
    padding: 0;
    line-height: 1.25;
    letter-spacing: -0.3pt;
}
header#title-block-header .subtitle {
    font-family: "Liberation Sans", Arial, sans-serif;
    font-size: 13pt;
    color: #8db4d8;
    margin: 0 0 8pt 0;
}
header#title-block-header .date {
    font-family: "Liberation Sans", Arial, sans-serif;
    font-size: 11pt;
    color: #7a9fc0;
    margin-top: 10pt;
    display: block;
}
header#title-block-header::after {
    content: "Produced by AI Research Pipeline. For informational purposes only. Not investment advice.";
    display: block;
    margin-top: 4in;
    font-family: "Liberation Sans", Arial, sans-serif;
    font-size: 8pt;
    color: #5c7ea0;
    font-style: italic;
    border-top: 1px solid #1e3f70;
    padding-top: 10pt;
}

/* ── Table of contents (pandoc nav#TOC) ────────────────── */
nav#TOC {
    page-break-after: always;
    margin: 40pt 0 0 0;
    padding: 0;
}
nav#TOC::before {
    content: "Table of Contents";
    font-family: "Liberation Sans", Arial, sans-serif;
    font-size: 15pt;
    font-weight: 700;
    color: #0b1d40;
    border-bottom: 2px solid #0b1d40;
    display: block;
    margin-bottom: 14pt;
    padding-bottom: 6pt;
}
nav#TOC ul {
    list-style: none;
    padding: 0;
    margin: 0;
}
nav#TOC > ul > li {
    margin: 5pt 0;
    font-size: 10pt;
    font-family: "Liberation Sans", Arial, sans-serif;
    font-weight: 600;
    color: #0b1d40;
}
nav#TOC > ul > li > ul {
    margin: 3pt 0 2pt 0;
    padding-left: 16pt;
}
nav#TOC > ul > li > ul > li {
    margin: 2pt 0;
    font-size: 9.5pt;
    font-weight: 400;
    color: #3a4a6a;
}
nav#TOC a {
    color: inherit;
    text-decoration: none;
}

/* ── Body text ─────────────────────────────────────────── */
body {
    font-family: "Liberation Serif", "Times New Roman", Georgia, serif;
    font-size: 10.5pt;
    line-height: 1.72;
    color: #1c1c1c;
}

/* ── Headings ──────────────────────────────────────────── */
h1 {
    font-family: "Liberation Sans", Arial, sans-serif;
    font-size: 17pt;
    font-weight: 700;
    color: #0b1d40;
    border-bottom: 2.5px solid #0b1d40;
    padding-bottom: 6pt;
    margin-top: 30pt;
    margin-bottom: 10pt;
    page-break-after: avoid;
    orphans: 4;
}
h2 {
    font-family: "Liberation Sans", Arial, sans-serif;
    font-size: 12.5pt;
    font-weight: 700;
    color: #0b1d40;
    border-bottom: 1px solid #c2ccdf;
    padding-bottom: 3pt;
    margin-top: 22pt;
    margin-bottom: 7pt;
    page-break-after: avoid;
    orphans: 3;
}
h3 {
    font-family: "Liberation Sans", Arial, sans-serif;
    font-size: 10.5pt;
    font-weight: 600;
    color: #1b3a72;
    margin-top: 16pt;
    margin-bottom: 4pt;
    page-break-after: avoid;
}
h4 {
    font-family: "Liberation Sans", Arial, sans-serif;
    font-size: 9.5pt;
    font-weight: 600;
    color: #2a4d8c;
    text-transform: uppercase;
    letter-spacing: 0.5pt;
    margin-top: 12pt;
    margin-bottom: 3pt;
    page-break-after: avoid;
}
h5, h6 {
    font-family: "Liberation Sans", Arial, sans-serif;
    font-size: 9pt;
    font-weight: 600;
    color: #3a5a90;
    margin-top: 10pt;
    margin-bottom: 2pt;
    page-break-after: avoid;
}

/* ── Paragraphs & lists ────────────────────────────────── */
p { margin: 0 0 7pt 0; orphans: 3; widows: 3; }
ul, ol { margin: 0 0 8pt 0; padding-left: 18pt; }
li { margin-bottom: 3pt; }
li > ul, li > ol { margin-top: 2pt; margin-bottom: 0; }

/* ── Tables ────────────────────────────────────────────── */
table {
    width: 100%;
    border-collapse: collapse;
    margin: 12pt 0 18pt 0;
    font-size: 9.5pt;
    font-family: "Liberation Sans", Arial, sans-serif;
    page-break-inside: avoid;
}
thead tr {
    background-color: #0b1d40;
    color: #ffffff;
}
th {
    padding: 5pt 9pt;
    text-align: left;
    font-weight: 600;
    letter-spacing: 0.2pt;
    border: none;
}
td {
    padding: 4pt 9pt;
    border-bottom: 1px solid #dde4ef;
    vertical-align: top;
}
tr:nth-child(even) td { background-color: #f3f6fb; }
tbody tr:last-child td { border-bottom: 1.5px solid #b0bcd8; }
tfoot tr td {
    background-color: #e6eaf5;
    font-weight: 600;
    border-top: 1.5px solid #0b1d40;
}

/* ── Code & preformatted ───────────────────────────────── */
code {
    font-family: "Liberation Mono", "Courier New", monospace;
    font-size: 8.8pt;
    background: #eef0f8;
    padding: 1pt 4pt;
    border-radius: 2pt;
    color: #243260;
}
pre {
    background: #eef0f8;
    padding: 9pt 12pt;
    border-left: 3.5pt solid #0b1d40;
    font-size: 8.5pt;
    page-break-inside: avoid;
    margin: 10pt 0 12pt 0;
    white-space: pre-wrap;
    overflow-wrap: break-word;
    border-radius: 0 3pt 3pt 0;
}
pre > code { background: none; padding: 0; border-radius: 0; color: inherit; }

/* ── Blockquotes — callout / highlight boxes ───────────── */
blockquote {
    background-color: #f0f4fb;
    border-left: 4pt solid #1a3d7c;
    margin: 10pt 0 12pt 0;
    padding: 8pt 14pt;
    color: #1a1a1a;
    font-style: normal;
    border-radius: 0 3pt 3pt 0;
    page-break-inside: avoid;
}
blockquote p { margin: 0 0 5pt 0; font-size: 10.5pt; }
blockquote p:last-child { margin: 0; }
blockquote strong { color: #0b1d40; }

/* ── Horizontal rules ──────────────────────────────────── */
hr {
    border: none;
    border-top: 1px solid #c2ccdf;
    margin: 18pt 0;
}

/* ── Links ─────────────────────────────────────────────── */
a { color: #1a4fa0; text-decoration: none; }

/* ── Inline emphasis ───────────────────────────────────── */
strong { font-weight: 700; }
em { font-style: italic; color: #2a2a2a; }

/* ── Run metadata line (italic small text at top of body) ─ */
body > p:first-of-type > em {
    font-size: 8.5pt;
    color: #888;
    font-family: "Liberation Sans", Arial, sans-serif;
    font-style: normal;
}
"""


# LaTeX command → Unicode glyph map for the HTML/WeasyPrint PDF path.
# WeasyPrint executes no JavaScript, so pandoc's default math output (MathJax/KaTeX
# spans) never renders — raw TeX source like "$2.93\times$" or "R^2" leaks into the
# PDF verbatim. Agents are also instructed (in the prompts) to avoid LaTeX, but this
# is the deterministic safety net. NOTE: only apply on the HTML path — the .tex /
# xelatex path renders real LaTeX math correctly and must NOT be sanitized.
_LATEX_TOKEN_MAP = {
    r"\times": "×", r"\cdot": "·", r"\div": "÷", r"\pm": "±", r"\mp": "∓",
    r"\geq": "≥", r"\ge": "≥", r"\leq": "≤", r"\le": "≤", r"\neq": "≠",
    r"\approx": "≈", r"\sim": "~", r"\propto": "∝", r"\infty": "∞",
    r"\rightarrow": "→", r"\to": "→", r"\leftarrow": "←", r"\Rightarrow": "⇒",
    r"\alpha": "α", r"\beta": "β", r"\gamma": "γ", r"\delta": "δ", r"\Delta": "Δ",
    r"\epsilon": "ε", r"\theta": "θ", r"\lambda": "λ", r"\mu": "μ", r"\rho": "ρ",
    r"\sigma": "σ", r"\Sigma": "Σ", r"\tau": "τ", r"\phi": "φ", r"\omega": "ω",
    r"\%": "%", r"\$": "$", r"\&": "&", r"\#": "#", r"\_": "_",
    r"\,": " ", r"\;": " ", r"\:": " ", r"\!": "", r"\quad": "  ", r"\qquad": "    ",
    r"\left": "", r"\right": "",
}
_SUPERSCRIPT_MAP = {"0": "⁰", "1": "¹", "2": "²", "3": "³", "4": "⁴",
                    "5": "⁵", "6": "⁶", "7": "⁷", "8": "⁸", "9": "⁹", "n": "ⁿ"}


def _sanitize_latex_for_html(md: str) -> str:
    """Convert LaTeX math/markup the LLM may emit into plain Unicode so it renders
    in the (JS-free) WeasyPrint PDF instead of leaking as raw source."""
    def _conv(fragment: str) -> str:
        # Superscripts: ^2, ^{2}, ^{th} → ², etc. (single-char or short braces).
        fragment = re.sub(r"\^\{([0-9n]+)\}",
                          lambda m: "".join(_SUPERSCRIPT_MAP.get(c, c) for c in m.group(1)),
                          fragment)
        fragment = re.sub(r"\^([0-9n])", lambda m: _SUPERSCRIPT_MAP.get(m.group(1), m.group(1)),
                          fragment)
        for tok, glyph in _LATEX_TOKEN_MAP.items():
            fragment = fragment.replace(tok, glyph)
        return fragment

    # 0) Protect escaped dollars (\$ = literal "$", common inside math like
    #    "$\$104.50 = 32.4\%$"). Leaving them in would confuse the $...$ matcher
    #    below, since its interior class excludes "$". Restored at the end.
    _DLR = "\x00DLR\x00"
    md = md.replace(r"\$", _DLR)
    # 1) Inline math spans: $...$ whose interior contains a LaTeX command (\) or a
    #    superscript (^). This avoids matching ordinary currency like "$104.50".
    md = re.sub(r"\$([^$\n]*?(?:\\|\^)[^$\n]*?)\$", lambda m: _conv(m.group(1)), md)
    # 2) Any remaining bare LaTeX tokens outside math (e.g. table cells written as
    #    "4.49\% + (1.35 \times 4.60\%)" with no surrounding $).
    md = _conv(md)
    # 3) Drop stray empty-bold artifacts (e.g. "[PASS]****").
    md = re.sub(r"\*{4,}", "", md)
    return md.replace(_DLR, "$")


def save_pdf_report(
    md_content: str,
    report_type: str,
    identifier: str,
    timestamp: str,
) -> dict:
    """
    Convert a Markdown report to PDF using pandoc (md → HTML) + weasyprint (HTML → PDF)
    and save it to GCS alongside the .md file.

    The PDF uses a professional research-report stylesheet embedded via _REPORT_CSS.
    The LaTeX-specific header-includes in the YAML front matter are silently ignored
    by pandoc when targeting HTML output.
    """
    try:
        from weasyprint import HTML as _WeasyHTML
    except ImportError:
        return {"saved": False, "error": "weasyprint not installed"}

    try:
        # Reuse the same --- HR fix as save_latex_report to avoid YAML parse errors.
        # Use '\n\n---\n' (single trailing newline) to catch both '\n\n---\n\n' and
        # '\n\n---\n## Heading' (e.g. the meta-block separator before Executive Summary).
        _pandoc_md = md_content
        _yaml_fm_end = _pandoc_md.find('\n---\n', 4)
        if _yaml_fm_end != -1:
            _body_split = _yaml_fm_end + 5
            _pandoc_md = (
                _pandoc_md[:_body_split]
                + _pandoc_md[_body_split:].replace('\n\n---\n', '\n\n- - -\n')
            )

        # Convert any LaTeX math/markup to Unicode — WeasyPrint can't render math.
        _pandoc_md = _sanitize_latex_for_html(_pandoc_md)

        with tempfile.TemporaryDirectory() as tmpdir:
            md_path = os.path.join(tmpdir, "report.md")
            css_path = os.path.join(tmpdir, "report.css")
            html_path = os.path.join(tmpdir, "report.html")
            pdf_path = os.path.join(tmpdir, "report.pdf")

            with open(md_path, "w", encoding="utf-8") as f:
                f.write(_pandoc_md)
            with open(css_path, "w", encoding="utf-8") as f:
                f.write(_REPORT_CSS)

            result = subprocess.run(
                [
                    "pandoc", md_path,
                    # Disable whitespace/grid table detection. pandoc's default reader
                    # mis-parses aligned prose (e.g. the Executive Summary's short
                    # consecutive lines) as a multiline_table, slicing text at fixed
                    # character columns. pipe_tables (explicit | + |---|) stay enabled,
                    # so the genuine cost/breakdown tables still render.
                    "--from=markdown-simple_tables-multiline_tables-grid_tables",
                    "--standalone", "--embed-resources",
                    f"--css={css_path}",
                    "--to=html5",
                    "--toc",
                    "--toc-depth=2",
                    "--number-sections",
                    "-o", html_path,
                ],
                capture_output=True, text=True, timeout=120,
            )
            if result.returncode != 0:
                raise RuntimeError(f"pandoc HTML conversion failed: {result.stderr.strip()}")

            _WeasyHTML(filename=html_path).write_pdf(pdf_path)

            with open(pdf_path, "rb") as f:
                pdf_bytes = f.read()

        client = gcs.Client()
        bucket = client.bucket(_get_bucket())
        blob_name = f"{report_type}/{identifier}/{timestamp}.pdf"
        blob = bucket.blob(blob_name)
        blob.upload_from_string(pdf_bytes, content_type="application/pdf")

        return {
            "saved": True,
            "bucket": _get_bucket(),
            "path": blob_name,
            "gcs_uri": f"gs://{_get_bucket()}/{blob_name}",
            "size_bytes": len(pdf_bytes),
        }

    except Exception as e:
        print(f"ERROR: save_pdf_report failed for {report_type}/{identifier}: {e}")
        return {"saved": False, "error": str(e)}


def save_run_metadata(metadata: dict, run_id: str) -> dict:
    """
    Save run metadata (agent outputs, timing, review results) as JSON.
    Useful for debugging and audit trails.

    Args:
        metadata: Dictionary of run metadata
        run_id: Unique run identifier (timestamp-based)

    Returns:
        Dictionary with storage path.
    """
    try:
        client = gcs.Client()
        bucket = client.bucket(_get_bucket())
        blob_name = f"metadata/{run_id}.json"
        blob = bucket.blob(blob_name)
        blob.upload_from_string(
            json.dumps(metadata, indent=2, default=str),
            content_type="application/json",
        )
        return {
            "saved": True,
            "path": blob_name,
            "gcs_uri": f"gs://{_get_bucket()}/{blob_name}",
        }
    except Exception as e:
        print(f"ERROR: save_run_metadata failed for {run_id}: {e}")
        return {"saved": False, "error": str(e)}
