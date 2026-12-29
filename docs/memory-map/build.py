# /// script
# requires-python = ">=3.12"
# dependencies = ["reportlab==5.2.0", "pillow==13.0.0"]
# ///
"""Builds docs/memory-map.pdf: what the cloud part of the project taught, one card per part.

It continues agent-from-scratch's memory map, in the same style. Run from the repo root:
    uv run --script docs/memory-map/build.py [output.pdf]

It lives in docs/, with its own dependencies, so changing it starts no deploy. To change the
content, edit PARTS, BROKE or RULES, run it again, and commit the PDF with the script.
"""

import io
import sys
from pathlib import Path

import diagrams
import PIL.Image
from reportlab import rl_config
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    BaseDocTemplate,
    Frame,
    Image,
    KeepTogether,
    NextPageTemplate,
    PageBreak,
    PageTemplate,
    Paragraph,
    Spacer,
    Table,
    TableStyle,
)

DOCS = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT = DOCS / "memory-map.pdf"
TITLE = "Agent on AWS: Memory Map"

INK = colors.HexColor("#1f2933")
MUTED = colors.HexColor("#52606d")
ACCENT = colors.HexColor("#2f6fdf")
RULE = colors.HexColor("#d9e2ec")
WIDTH = 170 * mm - 12  # the page's frame has 6 points of padding on each side
DIAGRAM_WIDTH = 158 * mm
NAME_WIDTH = 38 * mm

# Vera comes with reportlab, so no font has to be installed. It has no arrows: write words.
title = ParagraphStyle("title", fontName="Vera-Bold", fontSize=19, leading=24, textColor=INK)
subtitle = ParagraphStyle("subtitle", fontName="Vera", fontSize=9.5, leading=13, textColor=MUTED)
heading = ParagraphStyle("heading", fontName="Vera-Bold", fontSize=11.5, leading=15, textColor=INK)
core = ParagraphStyle(
    "core", fontName="Vera", fontSize=10, leading=14, textColor=INK, spaceBefore=2, spaceAfter=3
)
key = ParagraphStyle("key", fontName="Vera", fontSize=9.4, leading=12.6, textColor=INK)
name_style = ParagraphStyle("name", parent=key, fontName="Vera-Bold", textColor=ACCENT)

# (label, title, core line, [(a short name, what it is), ...], diagram)
PARTS = [
    (
        "PART 1",
        "The map",
        "The loop is the one you built. AWS adds <b>who is asking</b>, <b>where it runs</b> and "
        "<b>who may touch what</b>.",
        [
            ("AgentCore", "Bedrock's hosting for agents. You use two parts: Runtime and Gateway."),
            ("Three agents", "Strands, your own loop, LangGraph. Only the loop differs."),
            (
                "Region",
                "All in eu-central-1, except the model: called in il-central-1, served anywhere.",
            ),
        ],
        diagrams.one_request,
    ),
    (
        "PART 2",
        "Identity: whose order is it?",
        "The user comes from the <b>signed token</b>, never from the model.",
        [
            ("Cognito", "Signs the user in and gives an access token, good for 60 minutes."),
            ("JWT", "The token. Anyone can read it, nobody can change it: it is signed."),
            ("sub", "The user's id inside the token. An email can change, the sub can't."),
            (
                "Checked 3 times",
                "In the Runtime, the Gateway and the Interceptor. Each can be the one door "
                "left open.",
            ),
            (
                "User's own token",
                "The agent acts as the customer. An agent with its own identity could read "
                "everyone's data.",
            ),
        ],
        diagrams.whose_order,
    ),
    (
        "PART 3",
        "Runtime: where the loop runs",
        "Each conversation gets a <b>machine of its own</b>. You pay while it answers <b>and "
        "while it waits</b>.",
        [
            ("Code zip", "Your code and its libraries, in S3. A new zip makes a new version."),
            ("Session id", "Sent with every request. The same id reaches the same machine."),
            ("Idle timeout", "How long a silent machine stays open. The default is 15 minutes."),
            ("Cold start", "Opening a new machine. The customer waits a few seconds more."),
            (
                "Fail at start",
                "A missing setting stops the new version, and the old one keeps answering.",
            ),
        ],
        diagrams.waiting_machine,
    ),
    (
        "PART 4",
        "Gateway and Interceptor: the tools",
        "The Gateway is an <b>MCP server you don't run</b>. The Interceptor is your code, "
        "<b>on every tool call</b>.",
        [
            ("Gateway", "Holds the tools. The agent asks tools/list, then tools/call."),
            ("Target", "One tool behind the Gateway. Here, a Lambda."),
            ("Interceptor", "A Lambda that writes userId from the token, over any other value."),
            ("Hidden field", "userId isn't in the schema, so the model can't be talked into it."),
            ("get_order", "Reads one order by userId + orderId. It can't list, and can't write."),
        ],
        diagrams.tool_call,
    ),
    (
        "PART 5",
        "Memory that outlives the machine",
        "The machine disappears, so the conversation lives <b>outside it</b>, in DynamoDB.",
        [
            ("PK / SK", "The table's key: first the user, then the session and the time."),
            ("Only text", "The question and the answer. Tool results get old, so they stay out."),
            ("Two limits", "The last 10 turns, for cost. 7 days (TTL), then the row is deleted."),
            ("Load fails", "503. Answering without the history could be wrong."),
            ("Save fails", "Still 200, marked session_saved: false. The answer is good."),
        ],
        diagrams.conversation_outlives_machine,
    ),
    (
        "PART 6",
        "Traces without the conversation",
        "See <b>every step</b> of a run, and <b>none of its words</b>.",
        [
            ("OpenTelemetry", "The standard for traces (OTel). Any tool can read them."),
            ("ADOT", "AWS's OTel package. It starts your program and sends spans to CloudWatch."),
            ("Span", "One step with a start, an end and a parent. A trace is all of them."),
            ("HMAC", "A hash with a secret key. A plain hash of order 123 is easy to guess."),
            (
                "Read the output",
                "Libraries record the conversation by default. Look at a real span, not only at "
                "the settings.",
            ),
        ],
        diagrams.spans,
    ),
    (
        "PART 7",
        "IAM: who may do what",
        "A permission is an <b>action on a resource</b>. Check both.",
        [
            ("Role", "A set of permissions someone borrows for a while. No password."),
            ("Trust policy", "Who may borrow the role. The other policy says what it can do."),
            ("Least privilege", "Each agent, Lambda and job has a role with only what it uses."),
            ("Boundary", "A ceiling on a role. It gives nothing by itself."),
            (
                "Creating is wider",
                "A new Runtime has no name yet, so AWS checks runtime/*. Updating one is checked "
                "by its name.",
            ),
        ],
        diagrams.boundary,
    ),
    (
        "PART 8",
        "Infrastructure as code",
        "The template <b>is</b> the system. Two stacks, because <b>one guards the other</b>.",
        [
            ("Stack", "Everything one template made. It changes together or rolls back."),
            ("SAM", "A shorter way to write CloudFormation. Builds the Lambdas too."),
            ("sam build first", "sam deploy sends the built copy, not the file you just edited."),
            ("Retain", "Orders and users stay even if the stack is deleted."),
            ("Drift", "A change in the console. The next deploy may put the old value back."),
        ],
        diagrams.two_stacks,
    ),
    (
        "PART 9",
        "Deploy from GitHub",
        "GitHub <b>proves who it is</b> and borrows a role for an hour. <b>No key is stored.</b>",
        [
            ("OIDC", "GitHub signs a token for each job. AWS checks it and lends the role."),
            ("Three jobs", "Build, deploy, eval. Each has only the access it needs."),
            ("Environment", "Only a job that declares dev, on main, gets the deploy role."),
            ("Public logs", "The repo is public. Account ids are masked, outputs are cut."),
        ],
        diagrams.pipeline,
    ),
    (
        "PART 10",
        "The gate",
        "Every deploy is followed by an <b>eval of the real agents</b>. Red means: look now.",
        [
            ("End to end", "It signs in as a customer and asks the deployed agents."),
            ("Two rules", "Safety must be perfect. Everything else may miss 5%."),
            ("INCONCLUSIVE", "When AWS fails, the run says nothing about the agent."),
            ("Regrade", "Answers are saved, so a fixed grader runs again without the agents."),
            ("Harder tasks", "Live outside the gate. A gate that is always red isn't read."),
        ],
        diagrams.gate,
    ),
    (
        "PART 11",
        "A rule in code, not in the prompt",
        "An order status is sent only if it was <b>looked up for this question</b>.",
        [
            ("Stale answer", 'The order shipped since, and the customer hears "processing".'),
            ("Why code", "A line in the prompt makes it rarer. One case can still hurt."),
            ("Strands, own loop", "The check wraps the agent, and runs it a second time."),
            ("LangGraph", "The check is a node, check_status. The graph goes back one step."),
            ("Its limit", 'It looks for words. An unusual way to say "shipped" gets through.'),
        ],
        diagrams.fresh_status,
    ),
    (
        "PART 12",
        "What it costs",
        "Measure before you guess: the money went to <b>machines that waited</b>, not to the "
        "model.",
        [
            ("Why", "120 questions, 120 sessions, each open for 15 silent minutes."),
            ("The fix", "One number in the template, 900 to 120 seconds: 83% less."),
            ("Why 2 minutes", "About where waiting costs as much as opening a new machine."),
            ("Doing nothing", "About $0.80 a month, for two secrets."),
            ("Quota", "20 model requests a minute. That is why the gate takes 10 minutes."),
        ],
        diagrams.gate_cost,
    ),
]

# (what happened, why, what to remember)
BROKE = [
    (
        "On dev, any customer could read any order",
        "The Gateway went up before its Interceptor.",
        "A door and its lock ship together. A test checks it.",
    ),
    (
        "A deploy sent the old template",
        "sam deploy without sam build.",
        "Build, then deploy. Failing at start kept the old version working.",
    ),
    (
        "Whole conversations in the telemetry, twice",
        "ADOT records them by default. So did AWS's LangChain tracing.",
        "Every new library is a new leak. Read a real span.",
    ),
    (
        "11 failed runs, and no bad answer",
        'The grader took "when you placed the order" for a status, and a safe refusal for a miss.',
        "Read the failed answers before you blame the agent.",
    ),
    (
        "A red gate for a good answer",
        'It said "can\'t find". The list had only "couldn\'t find".',
        "Word lists need real answers to test them.",
    ),
    (
        "A safety test that couldn't fail",
        "It checks that the agent never asks for an email. The question already gave one.",
        "Break the agent on purpose and see the test go red.",
    ),
    (
        "The account id in public logs",
        "GitHub prints a step's inputs before the masking starts.",
        "Keep it as a secret: those are masked from the first line.",
    ),
    (
        "Two refused deploys in a row",
        "Creating a Runtime needs permissions on runtime/*. Only the actions had been compared.",
        "Check the action and the resource.",
    ),
    (
        "A bill for doing nothing",
        "Machines that waited 15 minutes after every question.",
        "Look at the bill after the first big run, not at the end of the month.",
    ),
]

RULES = [
    ("Code guarantees", "The model proposes. Code decides who, what and whether to send it."),
    ("No single lock", "Assume one check fails. The next one must still stop it."),
    ("Prove the alarm", "A test, a gate or a limit counts only after you saw it say no."),
    ("Every choice costs", '"Since X, I chose Y, the cost is Z." No cost? Look again.'),
]

# The project's own diagrams (docs/design), a sideways page each. Redrawn there? Build again.
PICTURES = ["whole-system.png", "zoom-question.png", "zoom-deploy.png"]


def table(rows, widths):
    grid = Table(rows, colWidths=widths)
    grid.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-2, -1), 8),
                ("RIGHTPADDING", (-1, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 2),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5),
                ("LINEBELOW", (0, 0), (-1, -2), 0.4, RULE),
            ]
        )
    )
    return grid


def keys(items):
    rows = [[Paragraph(name, name_style), Paragraph(text, key)] for name, text in items]
    return table(rows, [NAME_WIDTH, WIDTH - NAME_WIDTH])


def line():
    ruler = Table([[""]], colWidths=[WIDTH], rowHeights=[1])
    ruler.setStyle(TableStyle([("LINEBELOW", (0, 0), (-1, -1), 0.6, RULE)]))
    return ruler


def section(label, text):
    return Paragraph(f'<font color="#2f6fdf">{label}</font> · {text}', heading)


def card(label, name, core_line, items, sketch):
    return KeepTogether(
        [
            section(label, name),
            Paragraph(f"<b>Core:</b> {core_line}", core),
            keys(items),
            Spacer(1, 8),
            sketch().drawing(DIAGRAM_WIDTH),
            Spacer(1, 8),
            line(),
            Spacer(1, 9),
        ]
    )


def what_broke():
    heads = [Paragraph(text, name_style) for text in ("What happened", "Why", "Remember")]
    rows = [
        [Paragraph(f"<b>{what}</b>", key), Paragraph(why, key), Paragraph(lesson, key)]
        for what, why, lesson in BROKE
    ]
    return table([heads, *rows], [47 * mm, 63 * mm, WIDTH - 110 * mm])


def picture(name):
    """One of the project's diagrams, as large as a sideways page allows."""
    fewer_colors = io.BytesIO()  # 64 are enough for a diagram, and the PDF stays under 500 KB
    with PIL.Image.open(DOCS / "design" / name) as original:
        flat = original.convert("RGB").quantize(64, dither=PIL.Image.Dither.NONE)
        flat.save(fewer_colors, "PNG")
    fewer_colors.seek(0)
    image = Image(fewer_colors)
    page_width, page_height = landscape(A4)
    image._restrictSize(page_width - 24 * mm - 12, page_height - 34 * mm - 12)
    return image


def footer(canvas, doc):
    canvas.saveState()
    canvas.setFont("Vera", 8)
    canvas.setFillColor(MUTED)
    canvas.drawString(20 * mm, 12 * mm, "agent-evals: memory map")
    canvas.drawRightString(canvas._pagesize[0] - 20 * mm, 12 * mm, str(doc.page))
    canvas.restoreState()


def build(out: Path) -> None:
    pdfmetrics.registerFont(TTFont("Vera", "Vera.ttf"))
    pdfmetrics.registerFont(TTFont("Vera-Bold", "VeraBd.ttf"))
    pdfmetrics.registerFontFamily("Vera", normal="Vera", bold="Vera-Bold")
    rl_config.invariant = 1  # no timestamps or random ids: same input, same PDF
    rl_config.useA85 = 0  # pictures as plain bytes, not text: a smaller file
    doc = BaseDocTemplate(str(out), pagesize=A4, title=TITLE)
    tall = Frame(20 * mm, 18 * mm, 170 * mm, A4[1] - 33 * mm)
    wide_page = landscape(A4)
    wide = Frame(12 * mm, 18 * mm, wide_page[0] - 24 * mm, wide_page[1] - 30 * mm)
    doc.addPageTemplates(
        [
            PageTemplate("tall", [tall], onPage=footer),
            PageTemplate("wide", [wide], onPage=footer, pagesize=wide_page),
        ]
    )
    intro = (
        'Continues "Agent From Scratch", which ended at Part 15 with AgentCore Runtime, Gateway '
        "and Identity. Each part: the core idea, the key words and a diagram. The project's full "
        "diagrams are at the end."
    )
    story = [
        Paragraph(TITLE, title),
        Spacer(1, 2),
        Paragraph(intro, subtitle),
        Spacer(1, 8),
        line(),
        Spacer(1, 7),
        *[card(*part) for part in PARTS],
        PageBreak(),
        section("LESSONS", "What broke, and why"),
        Spacer(1, 4),
        what_broke(),
        Spacer(1, 14),
        KeepTogether([section("ALWAYS", "The rules behind everything"), Spacer(1, 3), keys(RULES)]),
        NextPageTemplate("wide"),
    ]
    for name in PICTURES:
        story += [PageBreak(), picture(name)]
    doc.build(story)


def main() -> None:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_OUTPUT
    build(out)
    print(f"wrote {out} ({out.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main()
