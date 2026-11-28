# zenspyder

**A fast, polite, katana-style web crawler and endpoint finder for Python.**

zenspyder crawls a website and reports every URL, form and API call it can find: links in HTML, endpoints hidden in
JavaScript, sitemaps, feeds, source maps and (optionally) requests made by a real browser. Output is plain text or JSONL,
ready for other tools.

> [!IMPORTANT]
> Only crawl sites you own or are explicitly authorised to test. zenspyder does not rate limit unless you ask it to:
> **always pass `-rl` and `--respect-robots`** on sites that are not yours. It detects challenge and CAPTCHA pages and
> labels them; it never tries to bypass them, and it never submits forms.

## Contents

- [Features](#features)
- [Install](#install)
- [Quick start](#quick-start)
- [Common recipes](#common-recipes)
- [Options reference](#options-reference)
- [Output format](#output-format)
- [How it behaves](#how-it-behaves)
- [Headless mode](#headless-mode-optional)
- [jsluice](#jsluice--jsl-optional)
- [Resuming a crawl](#resuming-a-crawl)
- [Troubleshooting](#troubleshooting)
- [Limitations](#limitations)

## Features

- **Asynchronous crawler** with a worker pool, global and per-host rate limits, retries, and automatic back-off on
  HTTP 429/503 (honours `Retry-After`).
- **Wide discovery:** 20+ HTML tag/attribute pairs, forms, inline and external JavaScript, JSON responses, `robots.txt`,
  gzipped sitemaps, RSS/Atom, `Link` headers, JSON-LD, `__NEXT_DATA__`, source maps and JavaScript route tables.
- **Scope control:** root domain, exact host, or domain keyword; regex in/out of scope; excluded hosts and CIDR ranges.
  Scope never widens to shared hosting suffixes such as `github.io` or `workers.dev`.
- **Optional headless browser** (Playwright / Chrome) that renders JavaScript apps and records their XHR/fetch calls.
- **Passive discovery** from the Wayback Machine and Common Crawl (`-ps`).
- **No self-identification:** each run uses a random current browser User-Agent (Chrome, Edge or Firefox), and
  zenspyder's name is never sent, not even in archive lookups or probe requests. `-ua` sets a fixed one.
- **Catch-all (soft-404) detection**, so a site that answers 200 to everything does not flood the results.
- **Filtering and output:** field selection, regex and extension filters, a small condition language, JSONL, stored
  responses.
- **Resumable:** an interrupted or time-limited crawl writes a resume file; URLs found but not yet fetched are still
  reported (`fetched: false`).
- Falls back to the standard library when `aiohttp` / `lxml` are not installed. Runs on Windows and Linux.

## Install

zenspyder is installed with **pipx**, which gives the app its own isolated environment and puts the `zenspyder` command on
your PATH. This is also what the Kali and Debian documentation recommend, because `pip install` into the system Python is
blocked there (PEP 668, "externally-managed-environment").

First get the source: clone this repository or download and unpack it, then open a terminal **in that folder** (the one
containing `pyproject.toml`).

### Windows 10 / 11

1. Install Python 3.10 or newer (3.10 to 3.13 are tested) from
   <https://www.python.org/downloads/windows/> and tick "Add python.exe to PATH".
2. Install pipx (use `scoop install pipx` instead if you use Scoop):
   ```powershell
   py -m pip install --user pipx
   ```
   This usually ends with a warning that `pipx.exe` is in a folder that is not on PATH. Go to that folder and run
   `.\pipx.exe ensurepath`, then **restart the terminal**.
3. Install zenspyder from the source folder (or [straight from GitHub](#install-straight-from-github)):
   ```powershell
   pipx install .
   ```

### Debian, Ubuntu and other Debian-based distributions

```bash
sudo apt update
sudo apt install pipx          # Ubuntu 23.04+ / Debian 12+
pipx ensurepath                # then open a new terminal
pipx install .
```

### Kali Linux

pipx is pre-installed from Kali 2024.4 on. Otherwise:

```bash
sudo apt install -y pipx
pipx install .
```

Kali's documentation says `ensurepath` is not needed: log out and back in so `~/.local/bin` is on your PATH. If `zenspyder`
is still not found, run `pipx ensurepath`.

### Arch Linux and derivatives

```bash
sudo pacman -S python-pipx
pipx ensurepath                # then open a new terminal
pipx install .
```

### Other Linux distributions

```bash
python3 -m pip install --user pipx
python3 -m pipx ensurepath
pipx install .
```

If your distribution blocks `pip install --user` (PEP 668) and has no pipx package, pipx's documentation gives this
alternative:

```bash
python3 -m venv ~/.local/share/pipx-venv
~/.local/share/pipx-venv/bin/pip install pipx
ln -s ~/.local/share/pipx-venv/bin/pipx ~/.local/bin/pipx
pipx ensurepath
```

### Install straight from GitHub

No source folder needed. pipx fetches the code straight from GitHub:

```bash
pipx install "zenspyder[headless] @ git+https://github.com/0Day3xpl0it/zenspyder.git"
# or without headless support:
pipx install "git+https://github.com/0Day3xpl0it/zenspyder.git"
```

### Commands it installs

| Command | What it does |
|---|---|
| `zenspyder` | The crawler. |
| `zenspyder-install-browser` | Downloads Chromium for headless mode ahead of time (the first `-hl` run also does it; needs the `[headless]` extra). |
| `zenspyder-install-jsluice` | Builds the optional jsluice extractor for `-jsl` (see [jsluice](#jsluice--jsl-optional)). |

### Update and uninstall

```bash
pipx install --force .            # update from a newer copy of the source folder (add [headless] if you use it)
pipx upgrade zenspyder            # update an install made from GitHub
pipx uninstall zenspyder
```

### Running without installing

`zenspyder.py` is a single file. `python zenspyder.py -h` works with only Python 3.10+ (standard-library fallback); install
`aiohttp lxml tldextract brotli` for the fast path. On Windows, `setup_zenspyder.bat` does a one-time pip setup for this
mode.

## Quick start

```bash
zenspyder -version
zenspyder -u https://example.com -d 2 -rl 4 --respect-robots
```

By default zenspyder prints one discovered URL per line, live, as it finds them. Add `-j` for JSONL and `-o FILE` to
write to a file. Add `-stats` for a progress line every few seconds on stderr, which never mixes with the results:

```text
[stats] 0:45 | fetched 312 | queued 840 | found 1290 | errors 2 | blocked 1 | 9.8 req/s
```

## Common recipes

All examples assume a site you are allowed to crawl.

```bash
# Polite crawl: 4 requests/second, obey robots.txt, depth 3, results to a file
zenspyder -u https://example.com -d 3 -rl 4 --respect-robots -o urls.txt

# Stay on one host only (default scope is the root domain and its subdomains)
zenspyder -u https://app.example.com -fs fqdn -rl 4

# Full detail as JSONL, with robots/sitemap/feeds probing and technology detection
zenspyder -u https://example.com -kf all -td -j -o results.jsonl

# Only real endpoints: drop static assets from the output
zenspyder -u https://example.com -ef png,jpg,jpeg,gif,svg,ico,webp,woff,woff2,css -rl 4

# Only JSON/API responses that succeeded
zenspyder -u https://example.com -j -mdc "status==200 && content_type contains json"

# Several targets
zenspyder -u https://a.example -u https://b.example
zenspyder -list targets.txt

# Forms (never submitted), with inputs and types, as JSONL
zenspyder -u https://example.com -fx -j -o forms.jsonl

# JavaScript-heavy site: render only pages that look like empty app shells, capture XHR/fetch calls
zenspyder -u https://spa.example.com -hl auto -xhr -j -o spa.jsonl

# Time-boxed crawl that you can continue later
zenspyder -u https://example.com -ct 300 -rl 4 -resume crawl.resume.json -o urls.txt

# Add archived URLs from Wayback / Common Crawl (sent: only the domain name)
zenspyder -u https://example.com -ps -psl 2000 -rl 4

# Print only paths, or only query parameter names
zenspyder -u https://example.com -f path
zenspyder -u https://example.com -f key
```

Everything on the command line can also be put in a config file (`-config FILE`, JSON/TOML/YAML) using long flag names;
flags on the command line win.

## Options reference

Run `zenspyder -h` for the exact list for your version. Defaults are shown where they matter. Short and long names do
the same thing; config files (`-config`) use the long names without the leading dashes, e.g. `{"rate-limit": 4}`.

### Input

| Flag | Long name | Meaning |
|---|---|---|
| `-u URL` | `--url` | Target URL (repeatable). A bare host such as `example.com` gets `https://`. |
| `-list FILE` | `--list` | File with one target per line. Targets can also be piped on stdin. |
| `-config FILE` | `--config` | JSON, TOML or YAML file of long-flag defaults. TOML needs Python 3.11+ (or `pip install tomli`); YAML needs `pip install pyyaml`. |
| `-resume FILE` | `--resume` | Resume file: loaded if it exists, kept up to date while crawling, deleted when the crawl completes. |

### Crawl control

| Flag | Long name | Meaning |
|---|---|---|
| `-d N` | `--depth` | Maximum depth (default 3). |
| `-s breadth-first\|depth-first` | `--strategy` | Crawl order. |
| `-mp N` | `--max-pages` | Stop fetching after N pages. URLs found after that are still listed, with `fetched: false`. |
| `-ct SECONDS` | `--crawl-duration` | Stop after this much time. |
| `-kf [all\|robotstxt\|sitemapxml]` | `--known-files` | Also probe standard public files. `all` adds feeds, `security.txt`, manifests and `wp-json`. |
| `-nojc` | `--no-js-crawl` | Do not extract endpoints from JavaScript. |
| `-jsl` | `--jsluice` | Also parse JavaScript with [jsluice](#jsluice--jsl-optional) when it is installed. |
| `-ps`, `-psl N` | `--passive`, `--passive-limit` | Add archived URLs from Wayback / Common Crawl (up to N per source, default 5000). |
| `-iqp` | `--ignore-query-params` | Treat URLs that differ only in query values as duplicates. |
| `-dr` | `--disable-redirects` | Do not follow redirects (the `Location` target is still reported). |
| `-td` | `--tech-detect` | Fingerprint technologies from headers, cookies and HTML. |
| `--no-soft404` | (same) | Disable catch-all detection. |

### Scope

| Flag | Long name | Meaning |
|---|---|---|
| `-fs rdn\|fqdn\|dn` | `--field-scope` | `rdn` (default): root domain and subdomains; `fqdn`: exact host; `dn`: domain keyword. |
| `-cs REGEX`, `-cos REGEX` | `--crawl-scope`, `--crawl-out-scope` | In-scope / out-of-scope URL regex. |
| `-e HOST\|DOMAIN\|CIDR` | `--exclude` | Never request these (repeatable or comma list). |
| `-ns` | `--no-scope` | Follow links to any host. Applies a 200-page cap unless `-mp` or `-ct` is set. |
| `-do` | `--display-out-scope` | Print out-of-scope URLs that were found (they are never fetched). |
| `--respect-robots` | (same) | Do not fetch URLs that `robots.txt` disallows (they are still reported). Each host's `robots.txt` is read the first time that host is fetched, so subdomains and resumed crawls are covered too. |

### Speed and politeness

| Flag | Long name | Meaning |
|---|---|---|
| `-rl N` | `--rate-limit` | Maximum requests per second across the crawl. **Default 0 = unlimited; set this.** |
| `-rlh N` | `--rate-limit-host` | Maximum requests per second per host. |
| `-rlm N` | `--rate-limit-minute` | Maximum requests per minute. |
| `-rd SECONDS` | `--delay` | Delay before each request. |
| `-c N` | `--concurrency` | Concurrent workers (default 20). |
| `-p N` | `--parallelism` | Maximum simultaneous requests per host. |
| `-timeout S`, `-retry N` | `--timeout`, `--retries` | Request timeout (default 10 s) and retries (default 1). |
| `-mrs BYTES` | `--max-response-size` | Maximum response body read (default 4 MiB). |

### Request

| Flag | Long name | Meaning |
|---|---|---|
| `-H "Name: value"` | `--header` | Add a header (repeatable; also accepts a file). |
| `-ua STRING` | `--user-agent` | User-Agent, or `random` (default: a random current Chrome, Edge or Firefox UA, kept for the whole run; Chromium-only with `-hl`). |
| `-proxy URL` | `--proxy` | HTTP(S) proxy. |
| `-k` | `--insecure` | Skip TLS verification. |

### Output and filtering

| Flag | Long name | Meaning |
|---|---|---|
| `-o FILE` | `--output` | Write results to a file. |
| `-j` | `--json` | JSONL output. |
| `-f FIELD` | `--field` | Plain-mode field: `url path fqdn rdn rurl qurl qpath file key value kv dir udir`. |
| `-sf FIELDS`, `-sfd DIR` | `--store-field`, `--store-field-dir` | Save unique values of fields per host into files. |
| `-mr REGEX`, `-fr REGEX` | `--match-regex`, `--filter-regex` | Keep only / drop URLs matching a regex (repeatable). |
| `-em EXT`, `-ef EXT` | `--extension-match`, `--extension-filter` | Keep only / drop these file extensions (comma list). |
| `-mdc EXPR`, `-fdc EXPR` | `--match-condition`, `--filter-condition` | Keep / drop records by condition, e.g. `status==200 && content_type contains json`. |
| `-fx` | `--form-extraction` | Include full form detail (inputs, types, enctype). Forms are never submitted. |
| `-sr`, `-srd DIR`, `-ob` | `--store-response`, `--store-response-dir`, `--omit-body` | Store requests and responses on disk (`-ob`: headers only). |
| `-silent` | `--silent` | Print only results, no status lines on stderr. |
| `-nc` | `--no-color` | Accepted for katana compatibility; zenspyder prints no colour anyway. |
| `-v` | `--verbose` | Print errors and back-off notices. |
| `-stats` | `--stats` | Print a progress line on stderr every few seconds (shown even with `-silent`). |
| `-si SECONDS` | `--stats-interval` | Seconds between `-stats` lines (default 5). |

### Headless

Needs the `[headless]` extra; see [Headless mode](#headless-mode-optional).

| Flag | Long name | Meaning |
|---|---|---|
| `-hl [always\|auto]` | `--headless` | Render pages in Chromium. `always` (default when given) or `auto` = only pages that look like empty JavaScript app shells. |
| `-xhr` | `--xhr-extraction` | Report the page's XHR/fetch calls (method, headers, body, status). |
| `-ts SECONDS` | `--time-stable` | Seconds to wait for network idle (default 3). |
| `-sc` | `--system-chrome` | Use the installed Google Chrome instead of Playwright's Chromium. |
| `-scp PATH` | `--system-chrome-path` | Path of the browser executable to use. |
| `-sb` | `--show-browser` | Show the browser window. |
| `-ho ARGS` | `--headless-options` | Extra Chromium arguments, comma separated. |
| `-nos` | `--no-sandbox` | Start Chromium with `--no-sandbox`. |
| `-cdd DIR` | `--chrome-data-dir` | Persistent browser profile directory. |
| `-noi` | `--no-incognito` | Keep a persistent profile. |
| `-cwu URL` | `--chrome-ws-url` | Attach to a running Chrome (`http://host:9222`). |

### Other

| Flag | Long name | Meaning |
|---|---|---|
| `-version` | `--version` | Print the version and exit. |
| `-h` | `--help` | List every option with its default. |

## Output format

**Plain mode** prints one URL (or the field chosen with `-f`) per line.

**`-j` JSONL** prints one JSON object per line. Every record has a `type`:

| `type` | Meaning |
|---|---|
| `endpoint` | A URL. Fields include `url`, `method`, `source` (where it was found), `tag`/`attribute`, `depth`, `status`, `content_type`, `length`, `final_url`, `title`, and `technologies` with `-td`. Also katana-style `request` and `response` objects. |
| `form` | A form found on a page: `url`, `method`, `params`, and with `-fx` the `inputs`. |
| `xhr` | A request made by the page in headless mode (`-xhr`): method, headers, body and status. `Cookie` and `Authorization` values are redacted. |
| `sourcemap` | An original source path listed in a JavaScript source map (`url`, `source` = the `.map` file). Not fetched. |

Extra fields appear when relevant:

- `fetched: false` for URLs found but not fetched before a time limit, Ctrl-C or the `-mp` page limit.
- `out_of_scope: true` on URLs printed by `-do`.
- `error` (exception name, such as `TimeoutError`) when a request failed.
- `soft404`, and `blocked` (`cloudflare`, `captcha`, `waf`) for challenge pages.
- On forms, `method_explicit: false` when the form has no `method` attribute (browsers then use GET), and with `-fx`
  `enctype` plus the `inputs`.

Status lines go to stderr; at the end zenspyder prints a summary such as
`fetched 1814 | unique endpoints 8454 | errors 0 | 322.3s (5.6 req/s)`.

## How it behaves

- **Crawl only what is in scope.** Out-of-scope URLs are not requested. Static files (images, CSS, fonts) are listed but
  not downloaded.
- **Politeness.** Use `-rl`, `-rlh` and `--respect-robots`. On 429/503 the crawler slows that host down by itself.
- **No self-identification.** Every request, including archive lookups (`-ps`) and the soft-404 probe, uses an ordinary
  browser User-Agent chosen at random per run; zenspyder's name is never sent. Set `-ua` to use a fixed one. With
  `--respect-robots`, robots.txt rules for `*` apply.
- **No forms are submitted** and no passwords are recorded. Form auto-fill is deliberately not implemented.
- **Bot protection is never bypassed.** Challenge pages (Cloudflare, CAPTCHA, WAF) are labelled `blocked` and left alone.
- **Catch-all sites.** One probe request per host detects sites that answer 200 for any path; such pages are reported as
  `soft404` and not parsed.

## Headless mode (optional)

`-hl`, `-xhr` and `-sb` render pages in a real browser and need Playwright:

```bash
pipx install ".[headless]"        # or, if already installed:  pipx install --force ".[headless]"
```

The first headless run downloads Playwright's Chromium (one time, about 150 MB) and then carries on with the crawl. It
downloads again after an upgrade that brings a new Playwright browser build. To download it ahead of time, run
`zenspyder-install-browser` (it runs `python -m playwright install chromium`).

- `-hl always` renders every page; `-hl auto` renders only pages that look like empty JavaScript app shells.
- `-xhr` records the page's XHR/fetch calls.
- `-sc` uses your installed Google Chrome instead of Playwright's Chromium (no browser download); `-scp PATH` points at
  another browser executable; `-sb` shows the window.
- `-sc`, `-scp` and `-cwu` never trigger a download.
- Playwright may need system libraries on Linux. If the browser says libraries are missing, run
  `zenspyder-install-browser --with-deps` (asks for sudo), or use the distribution's browser: `-scp /usr/bin/chromium`.

## jsluice (`-jsl`, optional)

`-jsl` also parses JavaScript with [jsluice](https://github.com/BishopFox/jsluice), an AST-based extractor. The jsluice
project publishes source only (Go plus a C library), so zenspyder ships a command that builds it:

```bash
zenspyder-install-jsluice          # without installing zenspyder: python zenspyder_jsluice.py
```

It detects Windows or Linux and asks before downloading or installing anything:

- **Windows:** downloads Go (go.dev) and the w64devkit gcc (github.com/skeeto/w64devkit) into
  `%LOCALAPPDATA%\zenspyder\toolchain` if you do not already have them, checking each download against the SHA-256 the
  publisher lists. Nothing is installed system-wide.
- **Linux:** never downloads toolchains. If Go or gcc is missing it prints the command for your distribution (`apt install
  golang-go build-essential` on Debian, Ubuntu and Kali; `pacman -S go gcc` on Arch) and runs it for you with
  `--install-deps`. Other distributions: install Go and gcc yourself first.
- Then it builds jsluice pinned to a reviewed commit (`go install` verifies the source through Go's checksum database),
  runs a self-test, and puts the binary in `%LOCALAPPDATA%\zenspyder\bin` (Windows) or `~/.local/bin` (Linux).

zenspyder finds it there automatically. Options: `--check` (report only), `--yes` (no prompts). zenspyder works fine without
jsluice.

## Resuming a crawl

When a crawl ends early (`-ct`, Ctrl-C), zenspyder writes a resume file (the `-resume FILE` you gave, otherwise
`resume.json` in the current folder) and reports every URL it had found but not fetched
with `fetched: false`:

```text
[!] stopped early: 1814 fetched, 5523 discovered but not fetched (listed in the output with fetched=false). Continue with: -resume crawl.resume.json
```

Run the same command again with the same `-resume FILE` to continue where it stopped. The file is deleted when the crawl
finishes.

## Troubleshooting

| Problem | What to do |
|---|---|
| `zenspyder: command not found` | Run `pipx ensurepath` and open a new terminal (on Kali, log out and in). |
| `externally-managed-environment` | Do not use `pip install` on the system Python. Use pipx as shown above. |
| Pages show `blocked` | The site is serving a challenge page. zenspyder does not bypass these; slow down with `-rl`, or crawl only what you are permitted to. |
| `-hl` says Playwright is missing | Reinstall with the `[headless]` extra (`pipx install --force ".[headless]"`), or use `-sc` with Chrome installed. |
| `-hl` says the Chromium download failed | Check the network or proxy, then run `zenspyder-install-browser`, or use `-scp /usr/bin/chromium`. |
| `-hl` says system libraries are missing | `zenspyder-install-browser --with-deps` (Linux, asks for sudo), or `-scp /usr/bin/chromium`. |
| `-jsl: 'jsluice' not found` | Run `zenspyder-install-jsluice`. The built-in extractor is used meanwhile. |
| Crawl is slow | Check `-rl` and `-c`; headless pages are much slower than plain fetches. |
| Wayback fails | `-ps` depends on third-party archive services that are sometimes unreachable; Common Crawl may still return URLs. |

## Limitations

- Coverage is not measured against a ground truth; a crawl finds what is linked or referenced, not everything a site has.
- The `-td` technology table is small and built in, not a full fingerprint database.
- `-mdc` / `-fdc` accept simple `field OP value` expressions joined by `&&` / `||`, not katana's full expression language.
- Not implemented on purpose: form auto-fill, TLS/JA3 impersonation and anything meant to evade bot detection.
- Compared with katana on `portswigger.net` the Python crawler found more URLs in the same time, but that comparison is
  one site and not a coverage benchmark.
