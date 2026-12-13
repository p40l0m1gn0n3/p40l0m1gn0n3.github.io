"""Responsive and navigation audit for the static academic website.

Run from repository root:
  python -m pip install playwright
  python -m playwright install chromium
  python .github/scripts/responsive_audit.py --browser chromium

The local HTTP server serves the checked-out revision. Screenshots and JSON
reports go to audit-results/<browser>. External catalogue diagnostics are
optional, use clean browser sessions, and never submit authentication forms.
"""
import argparse
import functools
import http.server
import json
import threading
from pathlib import Path
from urllib.parse import urlsplit, unquote

from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout

ROOT = Path(__file__).resolve().parents[2]
VIEWPORTS = [
    (320, 568), (360, 640), (390, 844), (430, 932),
    (768, 1024), (1024, 768), (1280, 720), (1366, 768),
    (1440, 900), (1536, 720), (1920, 1080), (2560, 1440),
]
SECTIONS = [
    "top", "AcademicProfile", "Activities", "Publications", "Courses",
    "Projects", "Software", "Datasets",
]
CATALOGUES = [
    "https://ckan-sobigdata.cloud.d4science.org/dataset/human_and_mouse_gene_regulatory_networks",
    "https://ckan-sobigdata.cloud.d4science.org/dataset/stroke_and_sepsi",
]


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass


def wait_fonts(page):
    page.evaluate("() => Promise.race([document.fonts.ready, new Promise(r => setTimeout(r, 5000))])")


def audit_viewport(browser, base_url, width, height, output):
    context = browser.new_context(
        viewport={"width": width, "height": height},
        device_scale_factor=1, has_touch=width <= 430,
    )
    page = context.new_page()
    issues = []
    measurements = {}
    prefix = f"{width}x{height}"
    try:
        page.goto(base_url, wait_until="load", timeout=60000)
        wait_fonts(page)
        # Compare actual rendered viewport to the document width.
        layout = page.evaluate("""() => {
            const w = document.documentElement.clientWidth;
            const overflow = document.documentElement.scrollWidth - w;
            const offenders = [...document.querySelectorAll('body *')]
              .filter(e => e.getClientRects().length && getComputedStyle(e).position !== 'fixed')
              .filter(e => { const r = e.getBoundingClientRect(); return r.right > w + 3; })
              .slice(0, 12).map(e => ({tag:e.tagName, className:e.getAttribute('class') || ''}));
            const anchors = [...document.querySelectorAll('a[href^="#"]')].map(e=>e.getAttribute('href'))
              .filter(h => h.length > 1 && !document.getElementById(decodeURIComponent(h.slice(1))) &&
                 !document.getElementsByName(decodeURIComponent(h.slice(1))).length);
            return {overflow, offenders, anchors, font:getComputedStyle(document.body).fontFamily};
        }""")
        measurements["layout"] = layout
        if layout["overflow"] > 3:
            issues.append(f"Horizontal overflow: {layout['overflow']}px")
        if layout["anchors"]:
            issues.append(f"Missing local anchors: {layout['anchors']}")
        # Capture every section from its top, using instant scroll (not an animation).
        for section in SECTIONS:
            selector = '[name="top"]' if section == "top" else "#" + section
            if page.locator(selector).count() != 1:
                issues.append(f"Missing or non-unique section: {section}")
                continue
            page.evaluate("""sel => {
                const e = document.querySelector(sel);
                const y = e.getBoundingClientRect().top + scrollY;
                window.scrollTo({top:Math.max(0,y-10),behavior:'instant'});
            }""", selector)
            page.screenshot(path=str(output / f"{prefix}-{section}.png"), animations="disabled")
        # Inspect actual card bounds: a long section is allowed, but visible content
        # must not extend outside its card or be inaccessible.
        cards = page.evaluate("""() => {
            const results=[];
            for(const card of document.querySelectorAll('.resource-card,.career-stage,.service-card')) {
              const r=card.getBoundingClientRect();
              for(const e of card.querySelectorAll('h3,h4,p,a,summary,.resource-heading,.resource-actions')) {
                if(!e.getClientRects().length || (e.closest('details:not([open])') && e.tagName !== 'SUMMARY' && !e.closest('summary'))) continue;
                const b=e.getBoundingClientRect();
                if(b.right>r.right+3 || b.left<r.left-3 || b.bottom>r.bottom+3)
                  results.push({card:card.innerText.slice(0,80),element:e.tagName});
              }
            }
            return results;
        }""")
        if cards:
            issues.append(f"Card content outside bounds: {cards[:8]}")
        # Closed dataset cards must show their links above the fold on desktop.
        page.evaluate("""() => {
            const e=document.getElementById('Datasets');
            window.scrollTo({top:Math.max(0,e.getBoundingClientRect().top+scrollY-10),behavior:'instant'});
        }""")
        dataset = page.evaluate("""() => {
            const actions=[...document.querySelectorAll('#Datasets .resource-action')];
            const details=[...document.querySelectorAll('#Datasets details')];
            return {actions:actions.length, descriptions:details.length,
                    visible:actions.every(e=>{const r=e.getBoundingClientRect();return r.top>=-2 && r.bottom<=innerHeight+2;}),
                    lastActionBottom:Math.max(...actions.map(e=>e.getBoundingClientRect().bottom))};
        }""")
        measurements["datasets"] = dataset
        if dataset["actions"] != 8 or dataset["descriptions"] != 3:
            issues.append("Dataset actions or expandable descriptions missing")
        if width >= 1280 and height >= 720 and not dataset["visible"]:
            issues.append(f"Desktop dataset actions exceed first viewport: {dataset['lastActionBottom']:.1f}px")
        # Verify actual user interaction for all three descriptions.
        for j in range(page.locator("#Datasets details").count()):
            detail = page.locator("#Datasets details").nth(j)
            detail.locator("summary").click()
            if detail.get_attribute("open") is None or not detail.locator(".dataset-detail-body").is_visible():
                issues.append(f"Dataset description {j+1} failed to expand")
            detail.locator("summary").click()
        # Check homepage navigation at representative desktop sizes.
        page.evaluate("() => window.scrollTo({top:0,behavior:'instant'})")
        nav = page.evaluate("""() => {
            const links=[...document.querySelectorAll('.hero-links-grid .hero-link')];
            const hero=document.querySelector('.opening-scene').getBoundingClientRect();
            const bottom=Math.max(...links.map(e=>e.getBoundingClientRect().bottom));
            return {count:links.length,bottom,heroBottom:hero.bottom,viewport:innerHeight};
        }""")
        measurements["home"] = nav
        if nav["count"] != 6:
            issues.append("Homepage navigation has missing entries")
        if width >= 1280 and height >= 720 and nav["bottom"] > height+2:
            issues.append("Homepage navigation exceeds first desktop viewport")
        # Verify the actual rendered geometry, not only the CSS declaration.
        directions = page.evaluate("""() => {
            const grid = document.querySelector('.research-topic-directions > .ri-tags');
            if (!grid) return {count:0};
            const style = getComputedStyle(grid);
            const boxes = [...grid.querySelectorAll(':scope > .tag')].map(e => {
                const b = e.getBoundingClientRect();
                return {x:b.x,y:b.y,width:b.width,height:b.height,label:e.textContent.trim()};
            });
            return {count:boxes.length,display:style.display,columns:style.gridTemplateColumns,boxes};
        }""")
        measurements["emerging_directions"] = directions
        if directions["count"] != 4 or directions.get("display") != "grid":
            issues.append("Emerging directions must render as a grid of four tags")
        else:
            a,b,c,d = directions["boxes"]
            if width > 380:
                aligned = (abs(a["y"]-b["y"]) <= 2 and abs(c["y"]-d["y"]) <= 2
                           and c["y"] > a["y"]+2 and abs(a["x"]-c["x"]) <= 2
                           and abs(b["x"]-d["x"]) <= 2 and b["x"] > a["x"]+2
                           and max(x["width"] for x in (a,b,c,d))-min(x["width"] for x in (a,b,c,d)) <= 2)
                if not aligned:
                    issues.append("Emerging directions are not arranged in two equal columns and two rows")
            elif any(abs(x["x"]-a["x"]) > 2 for x in (b,c,d)) or not a["y"] < b["y"] < c["y"] < d["y"]:
                issues.append("Emerging directions must stack at narrow mobile widths")
        # Use a real click to confirm that navigation targets are reachable.
        page.locator('.hero-links-grid a[href="#AcademicProfile"]').click()
        page.wait_for_function("() => location.hash === '#AcademicProfile'")
        page.wait_for_timeout(650)
        profile_top = page.locator("#AcademicProfile").bounding_box()["y"]
        measurements["profile_top_after_click"] = profile_top
        if profile_top < -100 or profile_top > height:
            issues.append("Profile anchor did not scroll into view")
    except Exception as exc:
        issues.append(f"Audit exception: {type(exc).__name__}: {exc}")
    finally:
        context.close()
    return {"viewport": prefix, "issues": issues, "measurements": measurements}


def safe_location(url):
    """Do not record query parameters or fragments that may hold session tokens."""
    parts = urlsplit(url)
    return parts.scheme + "://" + parts.netloc + parts.path


def catalogue_diagnostics(browser):
    """Observe consecutive navigations in the same clean context, then close it."""
    results = []
    for url in CATALOGUES:
        ctx = browser.new_context()
        p = ctx.new_page()
        attempts = []
        public_description = None
        try:
            for n in (1, 2):
                try:
                    response = p.goto(url, wait_until="domcontentloaded", timeout=20000)
                    try:
                        p.wait_for_load_state("networkidle", timeout=5000)
                    except PlaywrightTimeout:
                        pass
                    chain = []
                    if response:
                        request = response.request
                        while request:
                            chain.insert(0, safe_location(request.url))
                            request = request.redirected_from
                    reached = urlsplit(p.url).path.rstrip("/") == urlsplit(url).path.rstrip("/")
                    attempts.append({"attempt": n, "status": response.status if response else None,
                                     "final_url": safe_location(p.url), "redirect_chain": chain,
                                     "dataset_path_reached": reached})
                    if reached:
                        # Read only public CKAN dataset description, not session data.
                        for selector in (".notes.embedded-content", ".module-content .notes", "[property=\"dct:description\"]", "meta[name=\"description\"]"):
                            node = p.locator(selector).first
                            if node.count():
                                value = node.get_attribute("content") if selector.startswith("meta") else node.inner_text()
                                public_description = (value or "").strip()[:12000]
                                if public_description:
                                    break
                except Exception as exc:
                    attempts.append({"attempt": n, "error_type": type(exc).__name__})
        finally:
            ctx.close()
        results.append({"requested": url, "attempts": attempts, "public_description": public_description})
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", choices=["chromium", "firefox", "webkit", "chrome"], default="chromium")
    parser.add_argument("--catalogue", action="store_true", help="Also diagnose the public D4Science redirects")
    args = parser.parse_args()
    output = ROOT / "audit-results" / args.browser
    output.mkdir(parents=True, exist_ok=True)
    handler = functools.partial(QuietHandler, directory=str(ROOT))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}/"
    try:
        with sync_playwright() as pw:
            if args.browser == "chrome":
                browser = pw.chromium.launch(channel="chrome")
            else:
                browser = getattr(pw, args.browser).launch()
            report = {"browser": args.browser, "version": browser.version, "viewports": []}
            for w,h in VIEWPORTS:
                result = audit_viewport(browser, base_url, w, h, output)
                report["viewports"].append(result)
                print(f"{args.browser} {w}x{h}: {'FAIL' if result['issues'] else 'PASS'}", flush=True)
                for issue in result["issues"]:
                    print("  " + issue, flush=True)
            if args.catalogue:
                report["catalogue_diagnostics"] = catalogue_diagnostics(browser)
                print(json.dumps(report["catalogue_diagnostics"], ensure_ascii=False), flush=True)
            browser.close()
        (output / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        failures = sum(bool(v["issues"]) for v in report["viewports"])
        print(f"{len(VIEWPORTS)-failures}/{len(VIEWPORTS)} viewport checks passed", flush=True)
        return int(failures > 0)
    finally:
        server.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
