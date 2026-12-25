"""One real task through the panel with a real model, in a test Chromium.
    .venv/Scripts/python.exe tests/browser/ask.py --model gemma-4-abliterated:48b --at contact.html "Fill in the form for Sam"
Asks are answered by --say (yes|no); every step, question and answer is printed."""
import argparse, sys, time
sys.stdout.reconfigure(encoding="utf-8")
from lab import Lab
a = argparse.ArgumentParser()
a.add_argument("goal", nargs="+"); a.add_argument("--model"); a.add_argument("--node", default="mac"); a.add_argument("--effort", default="low")
a.add_argument("--at", default="", help="a page of site/, or a web address"); a.add_argument("--say", default="yes", choices=["yes", "no"]); a.add_argument("--mode", default="auto", choices=["auto", "ask"])
a.add_argument("--limit", type=int, default=240); a.add_argument("--shot", default=""); a.add_argument("--check", default="", help="JavaScript whose value is printed from the page at the end")
o = a.parse_args()
L = Lab(node=o.node, model=o.model, effort=o.effort)
page, tab = L.open(o.at if "://" in o.at else "/" + o.at.lstrip("/"))
page.on("dialog", lambda d: (print("  (page dialog, answered OK)", d.message), d.accept()))
p = L.panel(tab)
p.wait_for_selector("#dot.dot", timeout=60000)
for _ in range(120):
    if "Looking" not in p.inner_text("#modelName") and p.inner_text("#modelWhere"): break
    p.wait_for_timeout(500)
print("model:", p.inner_text("#modelName"), "|", p.inner_text("#modelWhere"))
p.select_option("#mode", o.mode)
for goal in o.goal:
    t0 = time.time()
    p.fill("#say", goal); p.click("#send")
    seen = p.locator(".turn").count()
    while time.time() - t0 < o.limit:
        p.wait_for_timeout(250)
        g = p.locator(".gate")
        if g.count():
            print("  ASKED:", " / ".join(g.first.locator("p").all_inner_texts()), "->", o.say)
            g.first.locator("button").nth(0 if o.say == "yes" else 1).click(); continue
        if p.locator(".turn").last.locator(".foot").count(): break
    else:
        print("  (took too long: stopped)"); p.click("#send"); p.wait_for_timeout(500)
    print(f"\n> {goal}   [{time.time() - t0:.0f} s]\n" + "\n".join("  " + l for l in p.locator(".turn").last.inner_text().splitlines() if l.strip()))
    if o.shot: p.screenshot(path=o.shot)
if o.check: print("check:", L.ctx.pages[1].evaluate(o.check) if page.is_closed() else page.evaluate(o.check))
if L.errors: print("panel errors:", L.errors)
L.close()
