"""Fail if any GitHub-hosted image or link in README.md no longer resolves.

Every project banner on the profile is served from *another* repository's
`main` branch, so renaming a repo, a branch or an asset breaks this page
silently: GitHub just draws an empty image. This script requests each
github.com / raw.githubusercontent.com URL in the README and lists every
one that does not answer with HTTP 200 after redirects.

Third-party badges (shields.io, Streamlit, Zenodo) are deliberately left
out: they rate-limit CI runners and their outages are not ours to fix.

Images this repository serves itself (``.../heinricitorgau/heinricitorgau/
main/assets/...``) are checked against the checked-out files, not fetched.
Fetching them would test ``main`` rather than the change under review: a
pull request that renamed or deleted a banner would pass because ``main``
still had it, and one that added a banner would fail until it was merged.
A local SVG must also parse as XML with an ``<svg>`` root: a truncated or
mis-edited banner is drawn as the same empty image as a missing one. Every
``href``/``url()`` reference in it must also name an ``id`` defined in the
same file. The banners draw each letter as ``<use href="#gN">``, so a glyph
definition lost in an edit drops letters without any error, and a reference
to another file is never fetched when GitHub serves the SVG as an image.

Usage: python .github/scripts/check_links.py [README.md]
"""
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

HOSTS = ("https://github.com/", "https://raw.githubusercontent.com/")
URL = re.compile(r"https://[^\s\"'<>()\]]+")
# This profile repository's own files on its default branch. GitHub treats
# owner and repository names case-insensitively, so the match does too.
SELF = re.compile(
    r"https://raw\.githubusercontent\.com/heinricitorgau/heinricitorgau/main/(.+)",
    re.IGNORECASE,
)


def github_urls(text):
    """Return the distinct GitHub URLs in ``text``, in order of appearance.

    >>> github_urls('<img src="https://raw.githubusercontent.com/a/b/main/x.svg"> '
    ...             '[t](https://github.com/a/b) https://img.shields.io/x '
    ...             '[t](https://github.com/a/b)')
    ['https://raw.githubusercontent.com/a/b/main/x.svg', 'https://github.com/a/b']
    """
    seen = []
    for url in URL.findall(text):
        if url.startswith(HOSTS) and url not in seen:
            seen.append(url)
    return seen


def local_path(url):
    """Repository-relative path ``url`` serves from this repo, else ``None``.

    >>> local_path("https://raw.githubusercontent.com/heinricitorgau/heinricitorgau/main/assets/banner.svg")
    'assets/banner.svg'
    >>> local_path("https://raw.githubusercontent.com/HeinricItorgau/Heinricitorgau/main/assets/x.svg")
    'assets/x.svg'
    >>> local_path("https://raw.githubusercontent.com/heinricitorgau/Hiv-Drc-Model/main/assets/banner.svg") is None
    True
    """
    match = SELF.fullmatch(url)
    return match.group(1) if match else None


def transient(code):
    """Whether a result from ``fetch`` is worth one more try.

    >>> [transient(c) for c in (200, 404, 429, 503, "unreachable (x)")]
    [False, False, True, True, True]
    """
    return not isinstance(code, int) or code == 429 or code >= 500


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "profile-link-check"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code
    # OSError, not just URLError: urllib wraps only failures while *sending*
    # the request. A server that hangs up before answering raises a bare
    # http.client.RemoteDisconnected (a ConnectionResetError), which used to
    # crash the whole run and skip every URL after it.
    except OSError as exc:
        return f"unreachable ({exc!r})"


def status(url, retry_after=5):
    """HTTP status of ``url``, retrying a dropped connection, 429 or 5xx once."""
    code = fetch(url)
    if transient(code):
        time.sleep(retry_after)
        code = fetch(url)
    return code


def svg_problem(path):
    """Why the SVG at ``path`` would render blank, or ``None`` if it parses.

    >>> import tempfile
    >>> with tempfile.TemporaryDirectory() as d:
    ...     files = {"ok.svg": '<svg xmlns="http://www.w3.org/2000/svg"/>',
    ...              "cut.svg": '<svg xmlns="http://www.w3.org/2000/svg"><rect',
    ...              "html.svg": '<html></html>'}
    ...     for name, text in files.items():
    ...         _ = (Path(d) / name).write_text(text)
    ...     [svg_problem(Path(d) / name) for name in files]  # doctest: +ELLIPSIS
    [None, 'not well-formed XML (...)', 'root is <html>, not <svg>']
    """
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError as exc:
        return f"not well-formed XML ({exc})"
    tag = root.tag.rpartition("}")[2]
    if tag != "svg":
        return f"root is <{tag}>, not <svg>"
    return reference_problem(root)


# url(#id) in a presentation attribute or a style; quotes are optional.
URL_REF = re.compile(r"""url\(\s*['"]?([^'")\s]+)""")


def reference_problem(root):
    r"""First ``href`` or ``url()`` in the tree that will not resolve, else ``None``.

    A reference must point at an ``id`` in the same document. An image-mode
    SVG cannot load anything else, so an external target is a problem too.

    >>> svg = ('<svg xmlns="http://www.w3.org/2000/svg" '
    ...        'xmlns:xlink="http://www.w3.org/1999/xlink">'
    ...        '<defs><path id="g0" d="M0 0"/></defs>{}</svg>')
    >>> for body in ('<use href="#g0"/>', '<use xlink:href="#g0"/>',
    ...              '<rect fill="url(#g0)"/>', '<use href="#g9"/>',
    ...              '<rect style="fill: url(\'#grad\')"/>',
    ...              '<image href="https://example.com/x.png"/>'):
    ...     print(reference_problem(ET.fromstring(svg.format(body))))
    None
    None
    None
    <use> refers to undefined #g9
    <rect> refers to undefined #grad
    <image> refers to https://example.com/x.png, which an SVG shown as an image cannot load
    """
    ids = {el.get("id") for el in root.iter() if el.get("id") is not None}
    for el in root.iter():
        name = el.tag.rpartition("}")[2]
        targets = []
        for attr, value in el.attrib.items():
            if attr.rpartition("}")[2] == "href":
                targets.append(value.strip())
            targets.extend(URL_REF.findall(value))
        for target in targets:
            if not target.startswith("#"):
                if target.startswith("data:"):
                    continue
                return (f"<{name}> refers to {target}, "
                        "which an SVG shown as an image cannot load")
            if target[1:] not in ids:
                return f"<{name}> refers to undefined {target}"
    return None


def check(url, root):
    """200 if ``url`` resolves; for this repo's own files, if the file exists.

    >>> import tempfile
    >>> with tempfile.TemporaryDirectory() as d:
    ...     _ = (Path(d) / "here.svg").write_text("<svg/>")
    ...     base = "https://raw.githubusercontent.com/heinricitorgau/heinricitorgau/main/"
    ...     _ = (Path(d) / "bad.svg").write_text("<svg")
    ...     [check(base + name, Path(d)) for name in ("here.svg", "gone.svg", "bad.svg")]  # doctest: +ELLIPSIS
    [200, 'missing from this checkout (gone.svg)', 'bad.svg: not well-formed XML (...)']
    """
    rel = local_path(url)
    if rel is None:
        return status(url)
    path = root / rel
    if not path.is_file():
        return f"missing from this checkout ({rel})"
    if path.suffix.lower() == ".svg" and (problem := svg_problem(path)):
        return f"{rel}: {problem}"
    return 200


def main(path="README.md"):
    readme = Path(path)
    root = readme.resolve().parent
    urls = github_urls(readme.read_text(encoding="utf-8"))
    broken = [(url, code) for url in urls if (code := check(url, root)) != 200]
    for url, code in broken:
        print(f"BROKEN {code}  {url}")
    print(f"{len(urls) - len(broken)}/{len(urls)} GitHub URLs in {path} resolve")
    return 1 if broken else 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
