#!/usr/bin/env python3
"""Search the web and read pages through the user's real Safari (macOS only).

Drives Safari with AppleScript, so requests come from a normal, logged-in
browser profile instead of a headless client. Pages are opened in one
dedicated Safari window that is reused between calls.

If a site shows a CAPTCHA / "unusual traffic" check, the script does NOT try
to bypass it: it brings Safari to the front and waits for the user to solve it.

One-time setup:
  Safari > Settings > Advanced > "Show features for web developers"
  Develop menu > "Allow JavaScript from Apple Events"
  First run: allow your terminal to control Safari when macOS asks.

Usage:
  safari_search.py search "query" [--engine duckduckgo|bing|google] [-n 10]
  safari_search.py fetch URL [--max-chars 20000]
  safari_search.py close
Output is JSON on stdout.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

STATE_FILE = Path(os.environ.get("SAFARI_SEARCH_STATE", Path.home() / ".safari_search_state.json"))
MIN_INTERVAL = float(os.environ.get("SAFARI_SEARCH_MIN_INTERVAL", "3"))  # seconds between navigations
LOAD_TIMEOUT = 30
CAPTCHA_WAIT = int(os.environ.get("SAFARI_SEARCH_CAPTCHA_WAIT", "180"))

ENGINES = {
    "duckduckgo": "https://html.duckduckgo.com/html/?q={q}",
    "bing": "https://www.bing.com/search?q={q}",
    "google": "https://www.google.com/search?q={q}",
}

CHALLENGE_MARKERS = (
    "unusual traffic", "are you a robot", "verify you are human", "captcha",
    "checking your browser", "press & hold", "i'm not a robot", "complete the security check",
)

# --- AppleScript helpers -----------------------------------------------------

def osa(script: str, *args: str) -> str:
    """Run AppleScript; values are passed via argv so nothing needs escaping."""
    r = subprocess.run(["osascript", "-e", script, *args], capture_output=True, text=True)
    if r.returncode != 0:
        msg = r.stderr.strip()
        if "JavaScript" in msg and "Apple Events" in msg:
            msg += "\n-> Enable Develop > 'Allow JavaScript from Apple Events' in Safari."
        if "Not authorized" in msg or "-1743" in msg:
            msg += "\n-> Allow your terminal to control Safari: System Settings > Privacy & Security > Automation."
        raise RuntimeError(msg)
    return r.stdout.rstrip("\n")


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception:
        return {}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state))


def window_exists(win_id: int | None) -> bool:
    if not win_id:
        return False
    out = osa('on run argv\ntell application "Safari" to return (exists window id (item 1 of argv as integer))\nend run',
              str(win_id))
    return out.strip() == "true"


def pace(state: dict) -> None:
    wait = state.get("last_nav", 0) + MIN_INTERVAL - time.time()
    if wait > 0:
        time.sleep(wait)


def navigate(url: str) -> int:
    state = load_state()
    pace(state)
    win = state.get("window_id")
    if window_exists(win):
        osa('on run argv\ntell application "Safari" to set URL of current tab of window id '
            '(item 1 of argv as integer) to (item 2 of argv)\nend run', str(win), url)
    else:
        win = int(osa('on run argv\ntell application "Safari"\n'
                      'make new document with properties {URL:(item 1 of argv)}\n'
                      'return id of front window\nend tell\nend run', url))
    state.update(window_id=win, last_nav=time.time())
    save_state(state)
    wait_for_load(win)
    return win


def js(win: int, code: str) -> str:
    return osa('on run argv\ntell application "Safari" to do JavaScript (item 2 of argv) in current tab of '
               'window id (item 1 of argv as integer)\nend run', str(win), code)


def wait_for_load(win: int) -> None:
    time.sleep(0.8)
    deadline = time.time() + LOAD_TIMEOUT
    while time.time() < deadline:
        try:
            if js(win, "document.readyState") == "complete":
                time.sleep(1.0)  # let client-side rendering settle
                return
        except RuntimeError:
            pass
        time.sleep(0.5)


def handle_challenge(win: int) -> None:
    """If the page is a bot check, hand it to the human; never try to bypass it."""
    def blocked() -> bool:
        text = js(win, "(document.title + ' ' + (document.body ? document.body.innerText.slice(0, 3000) : ''))").lower()
        return any(m in text for m in CHALLENGE_MARKERS)

    if not blocked():
        return
    osa('on run argv\ntell application "Safari"\nactivate\n'
        'set index of window id (item 1 of argv as integer) to 1\nend tell\nend run', str(win))
    print(f"[safari_search] Verification page detected. Please complete it in Safari "
          f"(waiting up to {CAPTCHA_WAIT}s)...", file=sys.stderr)
    deadline = time.time() + CAPTCHA_WAIT
    while time.time() < deadline:
        time.sleep(3)
        if not blocked():
            wait_for_load(win)
            return
    raise RuntimeError("Verification page was not completed in time; try again later or use another engine.")

# --- Extraction --------------------------------------------------------------

RESULTS_JS = r"""
(function(engine, limit){
  const out = [], seen = new Set();
  function add(a, snippetEl){
    if (!a) return;
    let href = a.href || '';
    try { // unwrap DuckDuckGo redirect links
      const u = new URL(href);
      if (u.hostname.endsWith('duckduckgo.com') && u.searchParams.get('uddg')) href = u.searchParams.get('uddg');
    } catch(e) {}
    if (!/^https?:/.test(href) || seen.has(href)) return;
    const title = (a.innerText || '').trim();
    if (!title) return;
    seen.add(href);
    out.push({title, url: href, snippet: snippetEl ? snippetEl.innerText.trim() : ''});
  }
  if (engine === 'duckduckgo') {
    document.querySelectorAll('.result').forEach(r => add(r.querySelector('a.result__a'), r.querySelector('.result__snippet')));
  } else if (engine === 'bing') {
    document.querySelectorAll('li.b_algo').forEach(r => add(r.querySelector('h2 a'), r.querySelector('.b_caption p, p')));
  } else if (engine === 'google') {
    document.querySelectorAll('#search a h3').forEach(h => {
      const a = h.closest('a'); const block = h.closest('div.g, div[data-hveid]');
      add(a, block ? block.querySelector('[data-sncf], .VwiC3b') : null);
    });
  }
  if (!out.length) document.querySelectorAll('a h3, h2 a, h3 a').forEach(el => add(el.closest('a') || el, null));
  return JSON.stringify(out.slice(0, limit));
})(%s, %d)
"""

PAGE_JS = r"""
(function(){
  const main = document.querySelector('article, main, [role=main]') || document.body;
  return JSON.stringify({title: document.title, url: location.href,
                         text: main ? main.innerText.replace(/\n{3,}/g, '\n\n').trim() : ''});
})()
"""

# --- Commands ----------------------------------------------------------------

def cmd_search(args) -> dict:
    url = ENGINES[args.engine].format(q=urllib.parse.quote_plus(args.query))
    win = navigate(url)
    handle_challenge(win)
    results = json.loads(js(win, RESULTS_JS % (json.dumps(args.engine), args.n)) or "[]")
    return {"query": args.query, "engine": args.engine, "results": results}


def cmd_fetch(args) -> dict:
    if urllib.parse.urlparse(args.url).scheme not in ("http", "https"):
        raise SystemExit("fetch needs an http(s) URL")
    win = navigate(args.url)
    handle_challenge(win)
    page = json.loads(js(win, PAGE_JS) or "{}")
    text = page.get("text", "")
    page["truncated"] = len(text) > args.max_chars
    page["text"] = text[: args.max_chars]
    return page


def cmd_close(_args) -> dict:
    state = load_state()
    if window_exists(state.get("window_id")):
        osa('on run argv\ntell application "Safari" to close window id (item 1 of argv as integer)\nend run',
            str(state["window_id"]))
    STATE_FILE.unlink(missing_ok=True)
    return {"closed": True}


def main() -> None:
    if platform.system() != "Darwin":
        sys.exit("safari_search only runs on macOS (it drives the Safari app).")
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("search"); s.add_argument("query")
    s.add_argument("--engine", choices=ENGINES, default="duckduckgo"); s.add_argument("-n", type=int, default=10)
    f = sub.add_parser("fetch"); f.add_argument("url"); f.add_argument("--max-chars", type=int, default=20000)
    sub.add_parser("close")
    args = p.parse_args()
    try:
        result = {"search": cmd_search, "fetch": cmd_fetch, "close": cmd_close}[args.cmd](args)
    except RuntimeError as e:
        print(json.dumps({"error": str(e)}))
        sys.exit(1)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
