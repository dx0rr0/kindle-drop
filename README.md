# Kindle Drop

Send a public article URL, an EPUB or a PDF from your computer to a Kindle running KOReader, over your home Wi-Fi. Use Make from the terminal or a small local web app. Articles and PDFs are packaged as EPUB directly, with no Calibre round trip; SSH/SFTP delivers them and the Kindle verifies their SHA-256 checksum; the connection and live device checks run while the reading is still being prepared.

```sh
make send https://example.org/article
make send books/*.epub
make send books/paper.pdf
make send BOOK=1 books/novel.epub
make send INPUT="books/A book with spaces.epub"
make open
```

This is an MVP for **already jailbroken Kindles**. It does not install a jailbreak, KOReader, KUAL or an OTA blocker. First-time setup uses USB for the diagnostic and public key; normal reading transfers are wireless.

## Prerequisites

| Computer | Kindle |
| --- | --- |
| Python 3.12+, GNU Make, Git to clone the repo | A working jailbreak and its current hotfix |
| Calibre is optional (only to open queued EPUBs in its library) | KOReader installed at `/mnt/us/koreader` |
| Edge or Chrome is optional (to keep charts that article pages draw) | |
| Dependencies installed by `make install` | KUAL able to execute extensions as root |
| Same trusted LAN as the Kindle for sending | Firmware 5.11+ with OTA binaries disabled using the recognized `.bck` rename method |
| A browser for `make open` | KOReader's SSH plugin, Dropbear and SFTP server; password bypass disabled |

The checker verifies the requirements it can observe. Successful root execution shows that KUAL/jailbreak access works at that moment; it cannot prove every jailbreak/hotfix detail or guarantee future firmware behavior. Other OTA protection methods currently stop at an inconclusive result. Read [the setup guide](docs/setup.md) for installation links, limitations and troubleshooting.

## First-time setup

Clone this repository and enter its directory. Then:

```sh
make install                # use PYTHON=python3 if needed
make doctor
make check MOUNT=D:/        # Windows example; choose your actual Kindle USB mount
```

Safely eject the Kindle. Keep Wi-Fi off. Run **KUAL → Kindle Drop → Check prerequisites (read-only)**. Reconnect USB:

```sh
make verify MOUNT=D:/
make key MOUNT=D:/
```

`make check` creates no SSH key. `make verify` checks a fresh challenge-bound report. `make key` repeats verification before generating an ECDSA key, backs up existing `authorized_keys`, and appends only the public key. The private key stays in the ignored local `.kindle-drop/` directory. Unknown or failed checks prevent key creation.

Safely eject USB. Connect the Kindle to your trusted Wi-Fi. In **KOReader → Tools → Network → SSH server**, disable **Login without password** and **Start SSH server automatically**, then start the server. Read its IP and port:

```sh
make pair HOST=192.168.1.25 SSH_PORT=2222
# Check that the IP is the one shown on your Kindle. Inspect the displayed fingerprint.
make pair HOST=192.168.1.25 SSH_PORT=2222 FINGERPRINT=SHA256:THE_DISPLAYED_FINGERPRINT
make test
```

The first pairing command only displays the server fingerprint. The second authenticates with your key, checks live prerequisites and saves the pairing. Initial fingerprint acceptance relies on a trusted local network; the device report does not independently authenticate the SSH host key. Later connections reject a changed fingerprint.

## Everyday use

Keep the computer and Kindle on the same trusted LAN, with KOReader's SSH server running and the Kindle awake:

```sh
make send https://example.org/article
make send INPUT="https://example.org/article?a=1&b=2"
make send books/*.epub
make send first.epub second.epub
make send BOOK=1 books/novel.epub
make open
```

Every reading is an article unless you say otherwise: it goes to the **`Artículos`** folder inside the destination, and a web article's cover gets an `ARTÍCULO` tab over its picture. Send it as a book with `kindle send -l` (or `make send BOOK=1`) to deliver it to the destination folder itself, with a plain cover. With the companion below, finished articles move to `Artículos/Leídos/<month>` on their own, so the folder only holds what is left to read.

Find delivered books in **`/mnt/us/documents/KindleDrop`** using KOReader's file browser. Existing identical files are reused; a different file with the same name is never overwritten. The destination is saved in your Kindle profile and retained when pairing again. To choose a different folder, use `make pair HOST=... DESTINATION="/mnt/us/documents/Books"` during fingerprint inspection and acceptance. The current destination is shown in the web app, and each new successful send records the exact path. In KOReader, use the file browser and navigate to that folder; leave and re-enter it to reload the file list. If it remains stale, restart KOReader. Search by title if sorting places new books further down. History only contains books already opened. Sending an EPUB does not open it automatically or add it to the Amazon library. `make send` uses the running web app when available, so both interfaces share one queue safely.

`make open` opens your browser and keeps the server in the terminal. Paste a URL, choose or drop EPUBs, use **Download EPUB** to review the generated book, then click **Send to Kindle** when ready. Downloads also work before pairing or when the Kindle is offline. The **×** to the left of each title deletes the queue entry and its local EPUB; copies already delivered to the Kindle are kept. A reading being sent cannot be removed until its transfer finishes. Press Ctrl+C to stop the server. Readings can be prepared before pairing, but sending requires completed setup.

For optional phone access, stop the server and run:

```sh
make open LAN=1
```

Open the private phone link printed in the terminal on a phone connected to the same trusted Wi-Fi. The PC must remain running. The app also exposes a private OPDS catalog URL for KOReader downloads. LAN access uses HTTP with a bearer token; treat those links like passwords and use it only on a trusted LAN. Default mode listens only on this computer.

## Global command

To send from any directory without Make, install the CLI as a user tool (requires [uv](https://docs.astral.sh/uv/)):

```sh
uv tool install --python 3.12 -e .
kindle send https://example.org/article
kindle send "A book.epub" other.epub
kindle send book.pdf
kindle send -l "A novel.epub"
kindle convert book.pdf
```

`kindle convert` only writes the EPUB next to each PDF (or to `-o file.epub` / `-o folder`), without connecting to the Kindle or adding it to the queue; existing EPUBs are kept unless `--force` is given. `kindle ping` checks, without touching the device, whether the Kindle is awake and its SSH server is running. `kindle test`, `kindle open` and the other commands also work. State is read from `KINDLE_DROP_DATA`, else `./.kindle-drop` when that directory exists, else a per-user directory (`%USERPROFILE%\.kindle-drop` on Windows, `~/.local/share/kindle-drop` elsewhere). To use an existing repo profile globally, move `.kindle-drop/` to that per-user directory; `make` falls back to it too.

## Articles

Article pages keep their structure (headings, lists, code, quotes, tables, captions) without site navigation or scripts, and their images are embedded for offline reading. The first suitable image of the article (or, without one, the page's preview card) becomes a portrait cover above the title and site name; articles without either get a typographic cover. Images use the same e-ink preparation as PDFs; screenshots stay lossless PNG unless that costs much more. SVG images (figures, diagrams, logos) are drawn by the installed browser, or by PyMuPDF without one; a picture the page stacks from same-size layers (a chart's frame and its data) becomes one image, and of a figure's wide and tall variants the tall one, which fits the page, is kept. Headings form the table of contents, the declared page language drives hyphenation, and site suffixes such as " | Wikipedia" are dropped from titles.

Charts that a page draws itself (scripted widgets, SVG charts, bar charts and timelines built from HTML and CSS) become images: an installed Edge, Chrome or Chromium renders them headless, offline (a policy allowing only inline content, no network, no local files), at a phone-like width that keeps their labels legible, in gray on white paper, cut at blank rows into page-sized pieces, with their "Figure N" caption as text. Without such a browser, the article shows each chart's caption and a link to the original page. Formulas on pages typeset with MathJax or KaTeX (TeX between `\(`…`\)`, `\[`…`\]` or `$$`…`$$`) and MathML already in the page become MathML, which KOReader typesets; code is never treated as TeX.

## PDFs

PDFs with a text layer become reflowable EPUBs, so text adapts to the reader's font size instead of breaking at every printed line. The converter is local, CPU-only and uses no OCR or machine-learning models (PyMuPDF reads positioned text; a few seconds per book). It rebuilds paragraphs across lines, columns and pages from indents, gaps and line endings; joins hyphenated words using the book's own vocabulary; repairs broken ligature glyphs (e.g. "De˵ne" → "Define"); drops running headers, footers and page numbers; and keeps headings (as the table of contents), lists, code listings, shaded boxes, images, footnotes and sub/superscripts. The first page becomes the cover. Images are prepared for e-ink: grayscale (Kindle screens have no color), at most 1264×1680 px, photos and screenshots as JPEG and flat diagrams as lossless PNG. The EPUB is written directly without Calibre, so an 800-page illustrated book converts in seconds, and the same PDF always produces the same EPUB.

Scanned PDFs without text are rejected. Complex tables and mathematical formulas are kept as text in reading order, not as tables or equations. Use **Download EPUB** in the web app, or `kindle convert`, to review a conversion before sending it.

## Automatic refresh in KOReader

The optional companion refreshes the visible destination folder after a verified delivery, and files finished articles away:

```sh
make install-refresh
```

Keep the Kindle awake with SSH running for installation. The installer checks the required KOReader APIs and verifies uploaded bytes. It adds `kindle_drop_refresh.koplugin` under `/mnt/us/koreader/plugins`; updates keep a hidden backup and unrecognized existing plugins are not overwritten. Restart **KOReader once**, then start its SSH server again. In the file browser's Tools menu, **Kindle Drop auto refresh** and **Kindle Drop: file finished articles in Leídos** can be toggled off or on.

After a successful send, the PC atomically replaces a small completion marker in KOReader's settings directory. The plugin checks it every five seconds only while the file browser is active and awake. It refreshes only the displayed destination folder, defers while a dialog/menu covers it, and preserves the folder and sort order. It never opens a book, interrupts reading, changes History, or connects to the network. A send remains successful even if requesting refresh fails; the web app reports the fallback. The marker confirms the request, not that the screen refreshed: the plugin must be loaded and enabled. Sorting by last read can still place unread books further down; search by title or choose date-added sorting.

About once a minute while the file browser shows, the plugin also moves each article KOReader marks as finished from `Artículos` to `Artículos/Leídos/<year-month> <month>`, the same way cutting and pasting in the file browser does: its progress, highlights, History entry and collections move with it. Nothing is deleted, an article already filed under that name is left in place, and books outside `Artículos` are never touched. Articles sent before the `Artículos` folder existed move there with `kindle organize` (or `make organize`); the plugin carries them over the next time the file browser shows.

Reinstall after replacing KOReader if its plugins folder was removed. Remove the plugin folder while KOReader is closed and restart it to uninstall. Companion APIs were checked against KOReader v2025.08; other versions are checked at installation, but need their own screen validation.

## Configuration and development

`MOUNT`, `HOST`, `SSH_PORT`, `FINGERPRINT`, `DESTINATION`, `WEB_PORT`, `LAN` and `INPUT` are Make variables. To isolate multiple readers, set `KINDLE_DROP_DATA` to a different private state directory. Set `CALIBRE` to an executable path if the optional Calibre is not found automatically.

```sh
make help
make tests
node tests/test_ui.cjs       # optional browser state/progress regression tests
make open WEB_PORT=8770
# The CLI is also available without Make after installation:
kindle-drop --help
kindle-drop send "books/A book.epub"
kindle-drop open --lan
```

Terminal Make arguments containing spaces should use `INPUT="..."`. For a literal `$` in a Make variable, write `$$`, or use the direct CLI. Globs expand inside Python as well as in Unix shells.

The package contains the transport/conversion core, CLI, prerequisite checker, KUAL diagnostic, and static browser UI. Tests use isolated state, simulated USB volumes and a real local SSH/SFTP server. CI runs on Windows, Linux and macOS; the actual device path has previously been exercised on a Paperwhite 3, firmware 5.16.2.1.1, KOReader v2025.08. Other devices need their own validation.

Article conversion preserves headings, paragraphs, emphasis, lists, quotations, code, tables and captions. Images are downloaded, normalized to reader-compatible PNGs, and embedded for offline reading; responsive light variants are preferred. Reader-friendly typography replaces the website's layout. If an image fails, its original link and a warning with the number of failed images are included. Images are bounded to 32 per article, 8 MB each and 32 MB total.

Limitations: JavaScript-only pages, logins, DRM, paywalls and interactive layouts are not supported. EPUBs are limited to 40 MB. This project does not block Amazon endpoints or alter firmware. Turn SSH off before joining unfamiliar networks. Re-run the diagnostic after firmware or KOReader changes.

MIT licensed. See [CONTRIBUTING.md](CONTRIBUTING.md).
