# lw-epub

Build EPUB ebooks for reading offline on an e-reader from:

- [LessWrong](https://www.lesswrong.com) sequences and posts, via the LessWrong API
- Substack posts, via the Substack API, including publications on their own domain such as
  [Astral Codex Ten](https://www.astralcodexten.com)
- [Slate Star Codex](https://slatestarcodex.com) posts
- [Joe Carlsmith](https://joecarlsmith.com) essays
- WordPress sites — hpmor.com, alexanderwales.com, any `*.wordpress.com` blog, and any other
  WordPress site via the `wp:` prefix — through the WordPress REST API
- FanFiction.Net stories (all chapters) via the `ffnet:` prefix
- Any other web page via `html:URL`, and a whole linked series (e.g. a WordPress category
  archive with the REST API disabled) via `htmlcat:INDEX_URL` — append `#/path/` or
  `#re:/\d{4}/` to choose which links count as chapters
- A folder of already-saved chapter HTML files (e.g. Royal Road transcripts) via `dir:FOLDER`

It downloads the images in parallel and writes one EPUB per sequence or post with a cover, a
nested table of contents, a byline and a source link on every chapter. Footnote links jump within
the book.

An existing book is only rebuilt when its text actually changed: a rebuild that produces the same
chapters is skipped, one that differs prints a warning and keeps the existing file (use `--force`
to replace it, `--diff` to see what changed). Fetched "chapters" that turn out to have no readable
text (a site's landing or redirect page listed in its sitemap next to the real chapter, a
JavaScript-only shell) are skipped with a warning instead of ending up as empty chapters in the
book.

This is a rewrite of [bartbussmann/lesswrong_ebook_library](https://github.com/bartbussmann/lesswrong_ebook_library)
(MIT). That script started a headless Chrome for every post and scraped the page, which was slow
and broke when LessWrong changed its layout (authors came out as "Unknown"). This version uses the
API instead: no browser, no Selenium, and seconds rather than minutes per book.

## Usage

With Nix:

```sh
nix run github:float3/lw-epub -- https://www.lesswrong.com/s/NBDFAKt3GbFwnwzQF
```

With pip:

```sh
pip install "lw-epub[images] @ git+https://github.com/float3/lw-epub"
lw-epub https://www.lesswrong.com/s/NBDFAKt3GbFwnwzQF -o books/
lw-epub https://slatestarcodex.com/2014/12/12/beware-the-man-of-one-study/
lw-epub https://www.astralcodexten.com/p/the-psychopolitics-of-trauma
lw-epub https://joecarlsmith.com/2021/01/24/on-clinging
```

Options:

| Option | What it does |
|---|---|
| `URL ...` | LessWrong sequence (`/s/<id>`, or a bare id) or post (`/posts/<id>`); Substack post (`/p/<slug>` on any Substack domain, or `open.substack.com/pub/<name>/p/<slug>`); slatestarcodex.com or joecarlsmith.com post; WordPress post (hpmor.com, alexanderwales.com, `*.wordpress.com`); `ffnet:<fanfiction.net story URL>` for all chapters of a story |
| `wpseries:URL` | A whole numbered WordPress series as one book, e.g. `wpseries:https://alexanderwales.com/the-metropolitan-man-1/` (every `the-metropolitan-man-<n>` post) or `wpseries:https://www.hpmor.com/chapter/1/` (all 122 chapters) |
| `wpsite:URL` | A whole WordPress blog as one book, posts in date order, e.g. `wpsite:https://parahuman.wordpress.com/` (Worm) |
| `wp:URL` | A single post on any WordPress site, even one not in the built-in list |
| `html:URL` | Any other single web page (Ghost blogs, static sites, ...) |
| `htmlcat:URL` | Every page linked under the index URL's path prefix, as one book; `#/prefix/` or `#re:...` overrides the prefix |
| `--from-html FILE` | Also build every sequence linked from a saved HTML page, e.g. the [Library](https://www.lesswrong.com/library). Repeatable |
| `-o, --output DIR` | Where to write the books (default: current directory) |
| `-j, --jobs N` | Parallel downloads (default: 4). Keep it low; LessWrong rate-limits |
| `--delay SECONDS` | Pause before each request, to be gentler on the server |
| `-f, --force` | Replace an existing book when the new build's content differs. Without it the existing book is kept and only a warning is printed |
| `-d, --diff` | When an existing book differs from the new build, print a chapter-by-chapter text diff. Combine with `--force` to show the diff and replace |
| `-c, --combine TITLE` | Put everything given into one book with this title, one section per sequence. Posts from any site can be mixed |
| `-a, --author NAME` | Author shown on the book. Default: whoever wrote most of its posts, since sequences are often put together by a curator |
| `-t, --title-author` | Name files `Title - Author.epub` instead of by slug. Existing books are recognised by file name, so use the same setting for a folder every time |

For example, the 50 [Sequences Highlights](https://www.lesswrong.com/highlights) as one book:

```sh
lw-epub NBDFAKt3GbFwnwzQF gFvira6tHpLXnqCLH 6xgy8XYEisLk3tCjH \
        pwK9RsvCdpPgKmrf6 paoDwasxFpSpzwA2f aaTrp2g86Qo3hinXQ \
        --combine "Sequences Highlights" -j 2
```

Or a reading list from several sites:

```sh
lw-epub https://slatestarcodex.com/2014/12/12/beware-the-man-of-one-study/         https://joecarlsmith.com/2021/01/24/on-clinging         --combine "Meetup reading"
```

Paid Substack posts only include the free preview; the tool warns when that happens.

Rate limits (HTTP 429) and server errors are retried with backoff, honouring `Retry-After`.
Images that e-readers can't show (such as WebP) are converted to PNG when Pillow is installed.

## Development

```sh
nix develop        # Python with all dependencies
python lw_epub.py --help
```

## Content and copyright

The tool is MIT-licensed; the posts it downloads are not yours or ours. Each post belongs to its
author, under the terms of the site it came from. Use the books for your own reading, and don't redistribute them
without the authors' permission. That's also why this repo, unlike the original, contains no
generated books.

## Not ported from the original

- The "Best of LessWrong" monthly books.
- PDF output. Convert with Calibre (`ebook-convert book.epub book.pdf`) if you need it.

## License

MIT. See [LICENSE](LICENSE).
