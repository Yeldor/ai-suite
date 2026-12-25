"""How often does a model finish a three-step task? The real loop (browser_agent.py) and a real model on a
pretend page, so one try takes seconds: for choosing settings, not for testing the browser part.
    .venv/Scripts/python.exe tests/browser/bench.py flint:40b --tries 5 --set temperature=0.3 --set think=true"""
import argparse, json, os, sys, tempfile, time
APP = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, APP)
a = argparse.ArgumentParser(); a.add_argument("model"); a.add_argument("--node", default="mac"); a.add_argument("--tries", type=int, default=5)
a.add_argument("--set", action="append", default=[]); a.add_argument("--seconds", type=float, default=50); a.add_argument("--effort", default="low"); a.add_argument("-v", action="store_true")
a.add_argument("--ask", action="store_true", help="a question whose answer is further down the page, instead of the task")
o = a.parse_args()
prefs = os.path.join(tempfile.mkdtemp(), "prefs.json")
json.dump({"browser_host": o.node, "browser_model": {o.node: o.model}, "browser_effort": o.effort}, open(prefs, "w"))
os.environ["PREFS_FILE"] = prefs
import browser_agent as A, browser_host as H  # noqa: E402

PAGE = """Screen 1 of about 4, more below (1 controls). Only this screen is listed; read_page gives the text of the whole page.
Corner Shop
[1] link "Home"
[2] link "Contact"
[3] textbox "Search products" (empty)
[4] button "Search"
[5] button "Cart"
# Today's teas
We ship worldwide. Orders over $40 ship free.
# Jasmine Pearl
Hand-rolled green tea, $18.50 for 100 g.
[6] button "Add to cart"
# Smoky Lapsang
Pine-smoked black tea, $12.00 for 100 g.
[7] button "Add to cart"
# Mint Garden
Nana mint, $9.75 for 50 g. Sold out
[8] button "Add to cart" (disabled)
[11] checkbox "Gift wrap" ({gift})
[12] dropdown "Country" (now: "{country}", options: Choose… | United States | Egypt | Jordan)
[13] textbox "Deliver on" (empty, date)
Cart: {cart}
Further down this page: Returns"""


class Shop:
    def __init__(self): self.s = {"gift": "off", "country": "Choose…", "cart": "empty"}; self.steps = []
    def view(self): return {"text": PAGE.format(**self.s), "more": True, "title": "Corner Shop", "url": "http://localhost/"}
    def __call__(self, name, args, _view):
        t, s, ok, text = args.get("target"), self.s, True, ""
        if name != "_view": self.steps.append(name + ":" + str(t or args.get("text") or args.get("direction") or ""))
        if name == "click" and t in (6, 7):
            tea = {6: "Jasmine Pearl", 7: "Smoky Lapsang"}[t]; s["cart"] = tea if s["cart"] == "empty" else s["cart"] + ", " + tea; text = f"Clicked “Add to cart” ({tea})."
        elif name == "click" and t == 11: s["gift"] = "off" if s["gift"] == "on" else "on"; text = "Clicked “Gift wrap”."
        elif name == "click" and t == 12: ok, text = False, "“Country” is a dropdown list. Use choose_option with the option you want."
        elif name == "choose_option" and t == 12: s["country"] = args.get("option", ""); text = f"Chose “{s['country']}” in “Country”."
        elif name == "tick_many" and args.get("targets") == [11]:
            want = "on" if args.get("on") else "off"; text = "Already as asked, nothing to do: Gift wrap." if s["gift"] == want else f"{'Ticked' if want == 'on' else 'Unticked'} 1 box: Gift wrap."; s["gift"] = want
        elif name == "tick_many": ok, text = False, "Can't be done: that is not a checkbox."
        elif name == "fill_many":
            did = []
            for x in args.get("fields") or []:
                if x["target"] == 12: s["country"] = x["value"]; did.append(f'Country: "{x["value"]}"')
                elif x["target"] == 11: s["gift"] = "off" if x["value"].lower() in ("no", "off", "false") else "on"; did.append("Gift wrap")
            ok, text = bool(did), f"Filled in {len(did)} fields: {'; '.join(did)}." if did else "Can't be done: not a field."
        elif name == "list_controls": return {"ok": True, "keep": True, "view": self.view(), "text": "1 checkbox on the whole page:\n[11] checkbox \"Gift wrap\" (" + s["gift"] + ")" if args.get("kind") != "fields" else "3 fields on the whole page:\n" + "\n".join(l for l in PAGE.format(**s).splitlines() if l.startswith(("[3]", "[12]", "[13]", "[11]")))}
        elif name == "read_page": return {"ok": True, "keep": True, "text": PAGE.format(**s) + "\n# Returns\nYou can send tea back within 45 days.", "view": self.view()}
        elif name != "_view": text = f"Done: {name}. Nothing on the page seems to have changed."
        return {"ok": ok, "text": text, "view": self.view()}


s = H.Session(lambda m: None)
err = s._connect() or s._load(lambda t: None)
if err: sys.exit(err)
rec = s.m.active_record(); brain = s.m.active_brain(); kept = []
for kv in o.set:
    k, v = kv.split("=", 1)
    if k == "think": brain.think = {"true": True, "false": False}.get(v, v)
    else: brain.options[k] = float(v)
print(f"{rec.human_name}  think={brain.think}  {brain.options}")
good = n = 0; end = time.time() + o.seconds; times = []
for i in range(o.tries):
    if time.time() > end: break
    shop, t0, said = Shop(), time.time(), []
    r = A.BrowserAgent(s.m, shop, emit=lambda k, t: said.append((k, t))).run("How long do I have to return tea?" if o.ask else "Add the lapsang to my cart, tick gift wrap, and set the country to Egypt.")
    won = "45" in (r.get("text") or "") if o.ask else shop.s == {"gift": "on", "country": "Egypt", "cart": "Smoky Lapsang"} and bool(r.get("text")); good += won; n += 1; times.append(time.time() - t0)
    print(f"  {'ok  ' if won else 'BAD '} {times[-1]:.1f}s  {' '.join(shop.steps)}  -> {(r.get('text') or r.get('error') or r.get('note') or '')[:110]!r}" + ("" if won else f"  {shop.s}"))
    if o.v: print("     ", len("".join(t for k, t in said if k == "think")) // 4, "tokens of thinking:", repr("".join(t for _k, t in said)[:900]))
print(f"  = {good} of {n}, {sum(times) / max(1, n):.1f} s each")
s.close(); sys.stdout.flush(); os._exit(0)
