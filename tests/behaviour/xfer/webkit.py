# SPDX-License-Identifier: GPL-3.0-or-later
"""tests/behaviour/test_xfer.py class WebKit.

The page in Playwright's WebKit, on the server container's network: log in after a 401 (as Safari), list GAMES,
upload one file and record the progress bar's width at every frame. Prints the widths and PASS or FAIL lines.

    python3 -I webkit.py IP USER PASS FILE [TOKEN]

With TOKEN: no credentials; the page opens at /?k=TOKEN (the QR code's address) and must end at http://IP/.
"""
import sys
import time

from playwright.sync_api import sync_playwright

IP, USER, PASSWORD, FILE = sys.argv[1:5]
TOKEN = sys.argv[5] if len(sys.argv) > 5 else ""
ok = True


def check(cond, what):
    global ok
    ok = ok and bool(cond)
    print(("PASS " if cond else "FAIL ") + what, flush=True)


with sync_playwright() as p:
    browser = p.webkit.launch()
    ctx = browser.new_context() if TOKEN else browser.new_context(http_credentials={"username": USER, "password": PASSWORD})
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("console", lambda m: m.type == "error" and errors.append(m.text))
    try:
        page.goto(f"http://{IP}/?k={TOKEN}" if TOKEN else f"http://{IP}/")
        page.wait_for_selector("#list tbody tr", timeout=15000)
        if TOKEN:
            check(page.url == f"http://{IP}/", "the token left the address: " + page.url.replace(TOKEN, "TOKEN"))
        names = page.eval_on_selector_all("#list tbody td.name a", "as => as.map(a => a.textContent)")
        check("Roms" in names, "listing: " + "|".join(names))
        page.evaluate("""() => {
            window.__w = [];
            const f = () => { const s = document.getElementById('pfill').style.width;
                              if (s && (!window.__w.length || window.__w[window.__w.length - 1] !== s)) window.__w.push(s);
                              requestAnimationFrame(f); };
            requestAnimationFrame(f);
        }""")
        page.set_input_files("#pick", FILE)
        # A loop here, not wait_for_function: the page's Content-Security-Policy has no 'unsafe-eval'.
        end = time.time() + 120
        while page.evaluate("() => document.getElementById('msg').textContent") != "1 uploaded" and time.time() < end:
            time.sleep(0.05)
        check(page.evaluate("() => document.getElementById('msg').textContent") == "1 uploaded", "upload done")
        widths = [int(w.rstrip("%")) for w in page.evaluate("window.__w")]
        print("widths " + ",".join(map(str, widths)), flush=True)
        check(all(b >= a for a, b in zip(widths, widths[1:])), "progress never goes back")
        names = page.eval_on_selector_all("#list tbody td.name a", "as => as.map(a => a.textContent)")
        check(FILE.rsplit("/", 1)[-1] in names, "uploaded file listed")
    except Exception as e:  # noqa: BLE001 - reported as a failed check
        check(False, repr(e))
    check(not errors, "no page errors: " + repr(errors))
    browser.close()
print("ALL PASSED" if ok else "SOME FAILED", flush=True)
