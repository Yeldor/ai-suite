"""Build "Getting Started.pdf" (the app folder) - the short guide that goes in the package.
    python docs/make_getting_started.py      (needs reportlab: pip install reportlab)"""
import os

from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import inch
from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(os.path.dirname(HERE), "Getting Started.pdf")

ACCENT = colors.HexColor("#c4613f")
INK = colors.HexColor("#1f1e1d")
MUTED = colors.HexColor("#5f5b55")
LINE = colors.HexColor("#dcd8d0")
SOFT = colors.HexColor("#f4f1ec")

title = ParagraphStyle("title", fontName="Helvetica-Bold", fontSize=19, leading=22, textColor=INK)
sub = ParagraphStyle("sub", fontName="Helvetica", fontSize=9.6, leading=12.6, textColor=MUTED, spaceAfter=2)
h = ParagraphStyle("h", fontName="Helvetica-Bold", fontSize=11.2, leading=14, textColor=ACCENT, spaceBefore=7,
                   spaceAfter=2.5)
body = ParagraphStyle("body", fontName="Helvetica", fontSize=9.0, leading=12.0, textColor=INK, alignment=TA_LEFT)
small = ParagraphStyle("small", parent=body, fontSize=8.3, leading=11, textColor=MUTED)
bullet = ParagraphStyle("bullet", parent=body, leftIndent=12, bulletIndent=2, spaceAfter=1.5)
cell = ParagraphStyle("cell", parent=body, fontSize=8.7, leading=11.2)
cellb = ParagraphStyle("cellb", parent=cell, fontName="Helvetica-Bold")


def P(text, style=body):
    return Paragraph(text, style)


def bullets(items):
    return [Paragraph(t, bullet, bulletText="•") for t in items]


def code(t):
    return f'<font face="Courier-Bold">{t}</font>'


def section(heading, *flow):
    return KeepTogether([P(heading, h)] + [f for part in flow for f in (part if isinstance(part, list) else [part])])


story = [
    P("AI Suite — Getting started", title),
    P("<b>Local AI use in your LAN.</b> "
      "Make pictures and chat with AI on your own graphics cards, or on another computer’s on your home "
      "network. Windows, macOS and Linux. Everything stays on your local network.", sub),
]

story.append(section(
    "1. Before you start",
    bullets([
        "<b>Python 3.9 or newer</b> — python.org/downloads. On Windows, tick <b>Add python.exe to PATH</b> "
        "while installing.",
        "Only to run AI on <i>this</i> computer: <b>ComfyUI</b> for pictures and <b>Ollama</b> for chat "
        "(ollama.com). Neither is needed to use another computer’s cards — the welcome panel tells you "
        "what’s missing and where to get it.",
    ])))

grid = Table([
    [P("", cellb), P("Windows", cellb), P("macOS", cellb), P("Linux", cellb)],
    [P("Open the app", cellb), P("double-click<br/>" + code("AI Suite.bat"), cell),
     P("double-click<br/>" + code("AI Suite.command"), cell), P("in a terminal:<br/>" + code("./ai-suite.sh"), cell)],
    [P("Share cards only<br/>(no app)", cellb), P(code("Start host.bat"), cell), P(code("Start host.command"), cell),
     P(code("./start-host.sh"), cell)],
], colWidths=[1.35 * inch, 1.9 * inch, 2.0 * inch, 1.85 * inch])
grid.setStyle(TableStyle([
    ("BACKGROUND", (0, 0), (-1, 0), SOFT), ("BACKGROUND", (0, 1), (0, -1), SOFT),
    ("GRID", (0, 0), (-1, -1), 0.6, LINE), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ("TOPPADDING", (0, 0), (-1, -1), 3.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 3.5),
    ("LEFTPADDING", (0, 0), (-1, -1), 6), ("RIGHTPADDING", (0, 0), (-1, -1), 6),
]))
story.append(section(
    "2. Install and open",
    P("Unzip the file you were sent, open the <b>AI Suite</b> folder inside it, and run:"),
    Spacer(1, 3), grid, Spacer(1, 3),
    bullets([
        "The <b>first start</b> takes a few minutes and needs internet: it sets up the app’s own Python "
        "folder. After that it opens at once.",
        "<b>macOS:</b> the first time, right-click the file and choose <b>Open</b>. "
        "<b>Linux:</b> after the first run, AI Suite is in your app menu.",
    ])))

story.append(section(
    "3. The welcome panel",
    P("The first time the app opens it asks how this computer will be used:"),
    bullets([
        "<b>Use another computer’s cards</b> — pick the host from the list and type its pairing code.",
        "<b>Share this computer’s cards</b> — others on your network can use them; Host settings opens.",
        "<b>Just this computer for now.</b>",
    ]),
    P("Change your mind later with <b>Set up this computer…</b> at the bottom of the window.", small)))

story.append(section(
    "4. Use someone else’s computer",
    bullets([
        "<b>In the app:</b> the switcher at the top › <b>Add a host on my network…</b> › pick it "
        "(or type its address) › type the 6-digit pairing code its owner gives you.",
        "<b>From any browser, nothing installed</b> (phone, tablet, Chromebook): open the address the owner gives "
        "you, for example " + code("http://192.168.1.20:47800") + ", type the code and press <b>Open ComfyUI</b> "
        "on a card. If someone else is using it you get in line, and ComfyUI opens by itself when it’s your turn.",
    ])))

story.append(section(
    "5. Share your computer",
    bullets([
        "In the app, tick <b>Share this computer on my network</b> — or run <b>Start host</b> without the app.",
        "<b>Host settings › Computers › Make a pairing code</b>, and give the code to the other person "
        "(it works once, for 10 minutes).",
        "The first time, allow the network question: <b>Windows</b> — on Private networks; <b>macOS</b> "
        "— Allow. Linux doesn’t ask: setup prints the firewall commands if a firewall is on.",
        "Your own use always comes first: <b>Use it now</b>, <b>Gaming</b> and <b>Pause</b> take the card back "
        "whenever you want it (Host settings › Sharing has the rest: VIPs, turn length, who may use it).",
    ])))

story.append(section(
    "6. If something doesn’t work",
    bullets([
        "<b>“Python isn’t installed”</b> — install it from python.org (Windows: tick Add to PATH), "
        "then run the launcher again.",
        "<b>macOS says it can’t be opened</b> — right-click the file › Open.",
        "<b>Linux: a window-toolkit error</b> — setup prints the one install command; run it, delete the "
        ".venv folder, then run " + code("python3 setup.py --system-gtk") + ".",
        "<b>The host isn’t listed</b> — both computers must be on the same network (on Windows, set your "
        "Wi-Fi to Private); or type the host’s address instead.",
        "<b>Setup stopped part-way</b> — run the launcher again; it carries on where it stopped.",
    ]),
    Spacer(1, 3),
    P("Nothing keeps running after you close the app or the host window. More detail: "
      "<b>START HERE.txt</b> in the same folder.", small)))


def footer(canvas, doc):
    canvas.saveState()
    canvas.setStrokeColor(LINE)
    canvas.setLineWidth(0.6)
    canvas.line(doc.leftMargin, 0.55 * inch, letter[0] - doc.rightMargin, 0.55 * inch)
    canvas.setFont("Helvetica", 8)
    canvas.setFillColor(MUTED)
    canvas.drawString(doc.leftMargin, 0.38 * inch, "AI Suite — Getting started")
    canvas.drawRightString(letter[0] - doc.rightMargin, 0.38 * inch, f"Page {doc.page}")
    canvas.restoreState()


doc = SimpleDocTemplate(OUT, pagesize=letter, leftMargin=0.7 * inch, rightMargin=0.7 * inch,
                        topMargin=0.55 * inch, bottomMargin=0.75 * inch,
                        title="AI Suite - Getting started", author="AI Suite", subject="How to install and start")
doc.build(story, onFirstPage=footer, onLaterPages=footer)
print("wrote", OUT)
