"""Do real models use the bulk steps by themselves? Three tasks on site/many.html, in a test Chromium, marked
by what the page holds afterwards.
    .venv/Scripts/python.exe tests/browser/many.py --model flint:40b [--node mac] [--effort low] [--only mail,todo,order]"""
import argparse, sys, time
sys.stdout.reconfigure(encoding="utf-8")
from lab import Lab
a = argparse.ArgumentParser(); a.add_argument("--model"); a.add_argument("--node", default="mac"); a.add_argument("--effort", default="low"); a.add_argument("--only", default="mail,todo,order"); a.add_argument("--limit", type=int, default=60)
o = a.parse_args()
TASKS = {
    "mail": ("Tick every unread email.", "[...document.querySelectorAll('#mail tr')].every(r=>r.querySelector('input').checked===r.classList.contains('new')) && !news.checked && !terms.checked"),
    "todo": ("Tick everything on the to-do list except paying the rent.", "jobs.filter(j=>!j.d).map(j=>j.t).join()==='Pay rent' && !document.querySelector('#mail input:checked')"),
    "order": ("Fill in the order for Sam Reed: phone 5551234, Egypt, 25 March 2027, note Ring twice, and gift wrap it. Don't send it.",
              "[fn,ln,ph,co,dy,no].map(e=>e.value).join('|')==='Sam|Reed|(555) 1234|eg|2027-03-25|Ring twice' && gi.checked && document.title!=='SENT'"),
}
L = Lab(node=o.node, model=o.model, effort=o.effort); good = 0; key = o.model.split("/")[-1].split(":")[0].split("-")[-1].lower() if o.model else ""
names = [n for n in o.only.split(",") if n in TASKS]
for name in names:
    goal, right = TASKS[name]
    page, tab = L.open("/many.html"); p = L.panel(tab); p.wait_for_selector("#dot.dot", timeout=60000)
    for _ in range(120):
        if "Looking" not in p.inner_text("#modelName") and p.inner_text("#modelWhere"): break
        p.wait_for_timeout(500)
    if name == names[0]: print("model:", p.inner_text("#modelName"), "|", p.inner_text("#modelWhere"))
    if key not in p.inner_text("#modelName").lower(): print(f"{o.model} isn't on this host (the panel took another): nothing tested"); L.close(); sys.exit(2)
    p.select_option("#mode", "ask"); p.fill("#say", goal); t0 = time.time(); p.click("#send"); asked = []
    while time.time() - t0 < o.limit + (60 if name == names[0] else 0):       # (the first one may have to load the model)
        p.wait_for_timeout(200)
        g = p.locator(".gate")
        if g.count():
            asked.append(g.first.locator("p").first.inner_text()); g.first.locator("button").first.click(); continue
        if p.locator(".turn").last.locator(".foot").count(): break
    else:
        print("  (took too long: stopped)"); p.click("#send"); p.wait_for_timeout(400)
    ok = page.evaluate(right) if not page.is_closed() else False; good += bool(ok)
    print(f"\n{'ok  ' if ok else 'BAD '} {name}: {time.time() - t0:.0f} s, asked {len(asked)}x: {asked}\n" + "\n".join("     " + l[:230] for l in p.locator(".turn").last.inner_text().splitlines() if l.strip()))
    p.close(); page.close()
if L.errors: print("panel errors:", L.errors)
L.close()
print(f"= {good} of {len(names)}")
