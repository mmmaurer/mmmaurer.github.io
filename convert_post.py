#!/usr/bin/env python3
"""
Convert an Obsidian blog entry to an HTML page and register it in blog.html
and blog/tags.html.

Usage:
    python convert_post.py "/path/to/Obsidian Vault/Blog/Post.md"
    python convert_post.py "/path/to/Obsidian Vault/Blog/Post.md" --add-news

Images referenced with Obsidian's ![[file.jpg]] syntax are copied from
the vault's attachments folder into assets/img/blog/.

Headings get anchors and the post is given a table of contents ("side map")
built from them, which is shown as a sticky column next to the article.

With ``--add-news`` a news item "New blog post: <title>" is also added to
index.html, where the title links to the new post.
"""

import argparse
import html as html_lib
import json
import re
import shutil
import sys
from datetime import date, datetime
from pathlib import Path

import markdown as md_lib
import yaml

import add_news
from bump_assets import asset_token

# ── Configurable paths ─────────────────────────────────────────────────────────
WEBSITE_ROOT      = Path(__file__).resolve().parent
BLOG_DIR          = WEBSITE_ROOT / "blog"
ASSETS_BLOG_IMG   = WEBSITE_ROOT / "assets" / "img" / "blog"
BLOG_HTML         = WEBSITE_ROOT / "blog.html"
TAGS_HTML         = WEBSITE_ROOT / "blog" / "tags.html"
INDEX_HTML        = WEBSITE_ROOT / "index.html"

# Cache-busting token shared with the hand-written pages (see bump_assets.py):
# generated posts reference the same versioned URLs as everything else.
ASSET_VERSION     = asset_token()


# ── Parsing ────────────────────────────────────────────────────────────────────

def parse_frontmatter(text: str) -> tuple[dict, str]:
    """Split YAML frontmatter from body; returns ({}, full_text) if none found."""
    if not text.startswith("---"):
        return {}, text
    try:
        end = text.index("---", 3)
    except ValueError:
        return {}, text
    fm = yaml.safe_load(text[3:end]) or {}
    body = text[end + 3:].lstrip("\n")
    return fm, body


def handle_obsidian_images(body: str) -> tuple[str, list[str]]:
    """
    Replace Obsidian ![[file]] embeds with standard Markdown image syntax
    pointing at the website's blog image asset folder.
    Returns the modified body and a list of referenced filenames.
    """
    found: list[str] = []

    def _replace(m: re.Match) -> str:
        fname = m.group(1)
        found.append(fname)
        return f"![{fname}](../assets/img/blog/{fname})"

    return re.sub(r"!\[\[([^\]]+)\]\]", _replace, body), found


def first_paragraph_text(html: str) -> str:
    """Return the plain text of the first <p> block (used as excerpt)."""
    m = re.search(r"<p>(.*?)</p>", html, re.DOTALL)
    return re.sub(r"<[^>]+>", "", m.group(1)).strip() if m else ""


_ZOOM_ICON = (
    '<span class="zoom-btn" aria-hidden="true">'
    '<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg">'
    '<circle cx="10" cy="10" r="6"/>'
    '<line x1="14.5" y1="14.5" x2="20" y2="20"/>'
    '<line x1="10" y1="7" x2="10" y2="13"/>'
    '<line x1="7" y1="10" x2="13" y2="10"/>'
    '</svg>'
    '</span>'
)


def wrap_images(html: str) -> str:
    """Wrap each <img> with a clickable container and a zoom-in icon overlay."""
    def _lazy(tag: str) -> str:
        """Ask the browser to defer off-screen images without breaking the tag."""
        if "loading=" in tag:
            return tag
        if tag.endswith("/>"):
            return tag[:-2].rstrip() + ' loading="lazy" decoding="async" />'
        return tag[:-1].rstrip() + ' loading="lazy" decoding="async">'

    def _wrap(m: re.Match) -> str:
        return f'<span class="blog-img-wrap">{_lazy(m.group(0))}{_ZOOM_ICON}</span>'
    return re.sub(r"<img\b[^>]*>", _wrap, html)


# ── Table of contents ("side map") ─────────────────────────────────────────────

# Headings that become entries of the side map. The post body uses <h1> for its
# main sections (Markdown "#"), so h1 is part of the outline as well.
_HEADING_RE = re.compile(r"<h([1-4])([^>]*)>(.*?)</h\1>", re.DOTALL)
_ID_ATTR_RE = re.compile(r'\bid="([^"]*)"')
_TAG_RE = re.compile(r"<[^>]+>")

# A single heading is not worth a table of contents.
TOC_MIN_HEADINGS = 2


def heading_anchor(text: str) -> str:
    """Slugify heading text into a stable, URL-friendly anchor."""
    plain = html_lib.unescape(_TAG_RE.sub("", text))
    slug = re.sub(r"[^\w\s-]", "", plain).strip().lower()
    slug = re.sub(r"[\s_-]+", "-", slug).strip("-")
    return slug or "section"


def add_heading_anchors(html: str) -> tuple[str, list[dict]]:
    """
    Give every h1–h4 in the post an id (keeping existing ones) and collect
    the headings for the table of contents.
    """
    headings: list[dict] = []
    seen: dict[str, int] = {}

    def _replace(match: re.Match) -> str:
        level = int(match.group(1))
        attrs = match.group(2) or ""
        inner = match.group(3)

        existing = _ID_ATTR_RE.search(attrs)
        if existing:
            anchor = existing.group(1)
        else:
            base = heading_anchor(inner)
            count = seen.get(base, 0) + 1
            seen[base] = count
            anchor = base if count == 1 else f"{base}-{count}"
            attrs = f'{attrs} id="{anchor}"' if attrs else f' id="{anchor}"'

        headings.append({
            "level": level,
            "anchor": anchor,
            # Plain text: tags stripped, entities decoded (the renderer escapes).
            "text": html_lib.unescape(_TAG_RE.sub("", inner)).strip(),
        })
        return f"<h{level}{attrs}>{inner}</h{level}>"

    return _HEADING_RE.sub(_replace, html), headings


def _toc_tree(headings: list[dict]) -> list[dict]:
    """Nest headings according to their levels (h2 below the preceding h1, …)."""
    roots: list[dict] = []
    stack: list[tuple[int, list[dict]]] = []

    for heading in headings:
        node = {"anchor": heading["anchor"], "text": heading["text"], "children": []}
        while stack and heading["level"] <= stack[-1][0]:
            stack.pop()
        (stack[-1][1] if stack else roots).append(node)
        stack.append((heading["level"], node["children"]))

    return roots


def _render_toc_items(nodes: list[dict], depth: int = 0) -> list[str]:
    indent = "    " * depth
    lines = [f'{indent}<ol class="post-toc-list">']
    for node in nodes:
        anchor = html_lib.escape(node["anchor"], quote=True)
        label = html_lib.escape(node["text"])
        link = f'<a class="post-toc-link" href="#{anchor}">{label}</a>'
        if node["children"]:
            lines.append(f"{indent}    <li>")
            lines.append(f"{indent}        {link}")
            lines.extend(_render_toc_items(node["children"], depth + 2))
            lines.append(f"{indent}    </li>")
        else:
            lines.append(f"{indent}    <li>{link}</li>")
    lines.append(f"{indent}</ol>")
    return lines


def build_toc(html: str) -> tuple[str, str]:
    """
    Add anchors to the post's headings and build the side-map navigation.

    Returns the modified HTML and the table-of-contents markup (an empty
    string when the post has too few headings to warrant one).
    """
    html, headings = add_heading_anchors(html)
    if len(headings) < TOC_MIN_HEADINGS:
        return html, ""

    lines = [
        '<nav class="post-toc" aria-label="On this page">',
        '    <details class="post-toc-details" open>',
        '        <summary class="post-toc-title">On this page</summary>',
        *_render_toc_items(_toc_tree(headings), depth=2),
        '    </details>',
        '</nav>',
    ]
    return html, "\n".join(lines)


def _find_attachment(fname: str, src: Path) -> Path | None:
    """
    Locate an attachment by walking up from the source file's directory,
    checking for an 'attachments' subfolder at each level.
    Obsidian typically stores pasted images at the vault root's attachments/.
    """
    directory = src.parent
    while True:
        candidate = directory / "attachments" / fname
        if candidate.exists():
            return candidate
        parent = directory.parent
        if parent == directory:
            return None
        directory = parent


def parse_date(val) -> date:
    """Coerce a YAML date, datetime, or ISO date string to a date."""
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, str):
        return datetime.strptime(val, "%Y-%m-%d").date()
    return val


def format_date(val) -> str:
    """Format a date or ISO string to 'Month D, YYYY'."""
    return parse_date(val).strftime("%B %-d, %Y")


# ── HTML generation ────────────────────────────────────────────────────────────

# Nav markup and the theme/lightbox scripts are now shared via ../site.js:
#   - <nav class="sidebar" id="site-nav"></nav>  (rendered by site.js)
#   - <script src="../site.js" defer></script>   (theme, bibtex, news, lightbox)
#
# The theme is applied by an inline script before first paint (no flash), and
# the speculationrules block lets Chrome prerender pages on hover.

THEME_BOOT = """    <!-- Set the theme before the first paint to avoid a light flash. -->
    <script>
        (() => {
            try {
                const stored = localStorage.getItem('theme');
                const dark = window.matchMedia('(prefers-color-scheme: dark)').matches;
                document.documentElement.dataset.theme = stored || (dark ? 'dark' : 'light');
            } catch (_) { /* private mode: keep the default theme */ }
        })();
    </script>"""

SPECULATION_RULES = """    <!-- Chrome can prerender pages on hover, making navigation instant. -->
    <script type="speculationrules">
        {
            "prerender": [{
                "source": "document",
                "where": { "selector_matches": "a[href]:not([target]):not([download])" },
                "eagerness": "moderate"
            }]
        }
    </script>"""


def render_post_page(
    title: str,
    date_str: str,
    tags: list[str],
    content_html: str,
    toc_html: str = "",
) -> str:
    tag_links = "\n                            ".join(
        f'<a href="tags.html?tag={t}" class="blog-tag">{t}</a>' for t in tags
    )
    indented_content = "\n".join(
        "                    " + line if line.strip() else line
        for line in content_html.splitlines()
    )
    # The side map sits between the header and the body; CSS moves it into a
    # sticky second column on wide screens.
    toc_block = ""
    if toc_html:
        toc_block = "\n".join(
            "                " + line if line.strip() else line
            for line in toc_html.splitlines()
        ) + "\n\n"
    safe_title = html_lib.escape(title)
    description = html_lib.escape(f"Blog post: {title}")
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">

{THEME_BOOT}

    <title>{safe_title} — Maximilian Maurer</title>
    <meta name="description" content="{description}">
    <meta name="color-scheme" content="light dark">
    <meta name="theme-color" content="#ffffff">

    <link rel="icon" href="../assets/icons/favicon.svg" type="image/svg+xml">
    <link rel="icon" href="../assets/icons/favicon-32.png" type="image/png" sizes="32x32">
    <link rel="apple-touch-icon" href="../assets/icons/apple-touch-icon.png">
    <link rel="stylesheet" href="../styles.css?v={ASSET_VERSION}">

{SPECULATION_RULES}
</head>
<body>
    <a class="skip-link" href="#main">Skip to content</a>
    <div class="container">
        <nav class="sidebar" id="site-nav"></nav>

        <main class="content" id="main" tabindex="-1">
            <article class="section blog-post">
                <div class="blog-post-header">
                    <h1>{safe_title}</h1>
                    <div class="blog-post-meta">
                        <span class="blog-date">{date_str}</span>
                        <div class="blog-tags">
                            {tag_links}
                        </div>
                    </div>
                </div>

{toc_block}                <div class="blog-post-content">
{indented_content}
                </div>

                <div class="blog-post-footer">
                    <a href="../blog.html" class="back-to-blog">← Back to Blog</a>
                </div>
            </article>
        </main>
        <footer class="site-footer">
            <p>© 2026 Maximilian Maurer</p>
        </footer>
        <div class="lightbox" id="lightbox" role="dialog" aria-modal="true" aria-label="Image viewer" tabindex="-1">
            <img id="lightbox-img" src="" alt="">
        </div>
    </div>
    <script src="../site.js?v={ASSET_VERSION}" defer></script>
</body>
</html>
"""


# ── Registry updates ───────────────────────────────────────────────────────────

def update_blog_html(title: str, date_str: str, tags: list[str], excerpt: str, filename: str) -> None:
    """Prepend a new <article> entry to the blog-list in blog.html."""
    text = BLOG_HTML.read_text(encoding="utf-8")
    tag_links = "\n                                ".join(
        f'<a href="blog/tags.html?tag={t}" class="blog-tag">{t}</a>' for t in tags
    )
    safe_title = html_lib.escape(title)
    safe_excerpt = html_lib.escape(excerpt)
    new_entry = (
        f'                    <article class="blog-entry">\n'
        f'                        <h3><a href="blog/{filename}">{safe_title}</a></h3>\n'
        f'                        <div class="blog-meta">\n'
        f'                            <span class="blog-date">{date_str}</span>\n'
        f'                            <span class="blog-tags">\n'
        f'                                {tag_links}\n'
        f'                            </span>\n'
        f'                        </div>\n'
        f'                        <p class="blog-excerpt">{safe_excerpt}</p>\n'
        f'                        <a href="blog/{filename}" class="read-more">Read more</a>\n'
        f'                    </article>'
    )
    marker = '<div class="blog-list">'
    idx = text.index(marker) + len(marker)
    BLOG_HTML.write_text(text[:idx] + "\n" + new_entry + "\n" + text[idx:], encoding="utf-8")


def update_tags_html(title: str, date_str: str, tags: list[str], excerpt: str, filename: str) -> None:
    """Prepend a new entry to the POSTS array in blog/tags.html."""
    text = TAGS_HTML.read_text(encoding="utf-8")
    new_entry = (
        "            {\n"
        f"                title: {json.dumps(title)},\n"
        f"                url: {json.dumps(filename)},\n"
        f"                date: {json.dumps(date_str)},\n"
        f"                tags: {json.dumps(tags)},\n"
        f"                excerpt: {json.dumps(excerpt)},\n"
        "            },"
    )
    marker = "const POSTS = ["
    idx = text.index(marker) + len(marker)
    TAGS_HTML.write_text(text[:idx] + "\n" + new_entry + "\n" + text[idx:], encoding="utf-8")


# ── Entry point ────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Convert an Obsidian blog entry to an HTML page."
    )
    parser.add_argument("input", help="Path to the Obsidian Markdown file")
    parser.add_argument(
        "--add-news",
        action="store_true",
        help=(
            'also add the news item "New blog post: <title>" to index.html, '
            "linking to the new post"
        ),
    )
    args = parser.parse_args()

    src = Path(args.input).expanduser().resolve()
    if not src.exists():
        sys.exit(f"Error: file not found: {src}")

    # Read the news page up front so a broken index.html is reported before
    # any files are written.
    news_page = ""
    if args.add_news:
        if not INDEX_HTML.exists():
            sys.exit(f"Error: news page not found: {INDEX_HTML}")
        news_page = INDEX_HTML.read_text(encoding="utf-8")
        if add_news.NEWS_LIST_MARKER not in news_page:
            sys.exit(f"Error: no news list found in {INDEX_HTML}")

    raw = src.read_text(encoding="utf-8")
    fm, body = parse_frontmatter(raw)

    title    = fm.get("title", src.stem)
    date_val = fm.get("date", datetime.today().date())
    tags     = fm.get("tags") or []
    date_str = format_date(date_val)

    # Resolve Obsidian image embeds → standard Markdown + copy files
    body, image_files = handle_obsidian_images(body)
    if image_files:
        ASSETS_BLOG_IMG.mkdir(parents=True, exist_ok=True)
        for fname in image_files:
            src_img = _find_attachment(fname, src)
            if src_img is not None:
                shutil.copy2(src_img, ASSETS_BLOG_IMG / fname)
                print(f"  Copied: {fname}")
            else:
                print(f"  Warning: attachment not found: {fname}", file=sys.stderr)

    # Convert Markdown → HTML
    converter = md_lib.Markdown(extensions=["extra", "smarty"])
    content_html = converter.convert(body)
    content_html = wrap_images(content_html)
    # Anchor every heading and build the side map used to navigate the post.
    content_html, toc_html = build_toc(content_html)
    excerpt = first_paragraph_text(content_html)

    # Write post HTML
    timestamp    = datetime.now().strftime("%Y%m%d%H%M%S")
    post_filename = f"{timestamp}.html"
    out_path     = BLOG_DIR / post_filename
    out_path.write_text(
        render_post_page(title, date_str, tags, content_html, toc_html),
        encoding="utf-8",
    )
    print(f"  Created:  blog/{post_filename}")

    # Update registries
    update_blog_html(title, date_str, tags, excerpt, post_filename)
    print(f"  Updated:  blog.html")
    update_tags_html(title, date_str, tags, excerpt, post_filename)
    print(f"  Updated:  blog/tags.html")

    # Announce the post in the news section of index.html
    if args.add_news:
        post_url = f"blog/{post_filename}"
        news_text = f"New blog post: {title}"
        news_html = (
            f'New blog post: <a href="{post_url}">'
            f'{html_lib.escape(title, quote=False)}</a>'
        )
        try:
            result = add_news.upsert_news_item(
                news_page,
                message=news_text,
                date_str=parse_date(date_val).isoformat(),
                message_html=news_html,
                match_href=post_url,
            )
        except ValueError as error:
            sys.exit(f"Error: could not add the news item: {error}")
        INDEX_HTML.write_text(result.html, encoding="utf-8")
        print(
            f"  Updated:  index.html "
            f"(news item at position {result.position} of {result.total})"
        )

    print(f"\nDone — post live at blog/{post_filename}")


if __name__ == "__main__":
    main()
