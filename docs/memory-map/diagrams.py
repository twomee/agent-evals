"""The diagrams of docs/memory-map.pdf, drawn in code (see build.py).

Coordinates are like a screen's: x to the right, y down, 560 wide. A text that doesn't fit its box
is an error, not a messy page: Sketch raises TextTooBigError.
"""

import math
from itertools import pairwise

from reportlab.graphics.shapes import Drawing, Group, Line, Polygon, Rect, String
from reportlab.lib import colors
from reportlab.pdfbase.pdfmetrics import stringWidth

WIDTH = 560
FONT, BOLD = "Helvetica", "Helvetica-Bold"  # built into every PDF reader

INK, MUTED = "#1f2933", "#52606d"
GOOD, BAD = "#2b8a3e", "#c92a2a"
# What a color means, the same as in agent-from-scratch's memory map.
CODE, MODEL, TOOL = "#a5d8ff", "#d0bfff", "#b2f2bb"
STORE, NOTE, DANGER, PLAIN = "#ffec99", "#fff8db", "#ffc9c9", "#e9ecef"


class TextTooBigError(ValueError):
    """A label is wider or taller than the box it was given."""


class Sketch:
    def __init__(self, height: float):
        self.height = height
        self.group = Group()

    def drawing(self, width: float) -> Drawing:
        scale = width / WIDTH
        self.group.transform = (scale, 0, 0, scale, 0, 0)
        drawing = Drawing(width, self.height * scale)
        drawing.add(self.group)
        return drawing

    def text(self, x, y, text, size=10, color=INK, anchor="start", bold=False):
        """y is the middle of the first line."""
        font = BOLD if bold else FONT
        for i, line in enumerate(text.split("\n")):
            wide = stringWidth(line, font, size)
            left = x - {"start": 0, "middle": wide / 2, "end": wide}[anchor]
            if left < -0.5 or left + wide > WIDTH + 0.5:
                raise TextTooBigError(f"{line!r} leaves the page")
            baseline = self.height - (y + i * size * 1.25) - size * 0.35
            self.group.add(
                String(
                    x,
                    baseline,
                    line,
                    fontName=font,
                    fontSize=size,
                    fillColor=colors.HexColor(color),
                    textAnchor=anchor,
                )
            )

    def box(self, x, y, w, h, text="", fill=PLAIN, size=10, dashed=False, bold_first=False):
        lines = text.split("\n")
        widest = max(
            stringWidth(line, BOLD if bold_first and i == 0 else FONT, size)
            for i, line in enumerate(lines)
        )
        if widest > w - 6 or len(lines) * size * 1.25 > h - 2:
            raise TextTooBigError(f"{text!r} needs more than {w} x {h}")
        self.group.add(
            Rect(
                x,
                self.height - y - h,
                w,
                h,
                rx=6,
                ry=6,
                fillColor=colors.HexColor(fill) if fill else None,
                strokeColor=colors.HexColor(INK),
                strokeWidth=1,
                strokeDashArray=[4, 3] if dashed else None,
            )
        )
        top = y + h / 2 - (len(lines) - 1) * size * 1.25 / 2
        for i, line in enumerate(lines):
            self.text(
                x + w / 2,
                top + i * size * 1.25,
                line,
                size,
                anchor="middle",
                bold=bold_first and i == 0,
            )

    def bar(self, x, y, w, h, fill):
        self.group.add(
            Rect(
                x,
                self.height - y - h,
                w,
                h,
                fillColor=colors.HexColor(fill),
                strokeColor=colors.HexColor(INK),
                strokeWidth=0.6,
            )
        )

    def arrow(self, *points, color=INK, dashed=False):
        ink = colors.HexColor(color)
        flipped = [(x, self.height - y) for x, y in points]
        for (x1, y1), (x2, y2) in pairwise(flipped):
            dash = [4, 3] if dashed else None
            self.group.add(
                Line(x1, y1, x2, y2, strokeColor=ink, strokeWidth=1, strokeDashArray=dash)
            )
        (x1, y1), (x2, y2) = flipped[-2], flipped[-1]
        angle = math.atan2(y2 - y1, x2 - x1)
        bx, by = x2 - 7 * math.cos(angle), y2 - 7 * math.sin(angle)
        nx, ny = -3 * math.sin(angle), 3 * math.cos(angle)
        self.group.add(
            Polygon([x2, y2, bx + nx, by + ny, bx - nx, by - ny], fillColor=ink, strokeColor=ink)
        )


def one_request() -> Sketch:
    s = Sketch(232)
    s.box(0, 95, 82, 44, "Customer", PLAIN)
    s.box(0, 10, 82, 40, "Cognito\nsigns in", CODE)
    s.arrow((41, 95), (41, 52))
    s.text(46, 73, "token", 9, MUTED)
    s.arrow((82, 117), (148, 117))
    s.text(115, 98, "question\n+ token", 9, MUTED, "middle")
    s.box(150, 80, 120, 74, "Runtime\nthe agent loop:\nyour code", CODE, bold_first=True)
    s.box(150, 10, 120, 40, "Bedrock\nthe model", MODEL)
    s.arrow((195, 80), (195, 52))
    s.arrow((225, 50), (225, 78))
    s.box(100, 188, 100, 40, "DynamoDB\nconversations", STORE)
    s.box(220, 188, 100, 40, "CloudWatch\ntraces", STORE)
    s.arrow((175, 154), (160, 186))
    s.arrow((245, 154), (260, 186))
    s.arrow((270, 117), (308, 117))
    s.box(310, 95, 72, 44, "Gateway\nthe tools", CODE)
    s.arrow((382, 117), (400, 117))
    s.box(402, 95, 74, 44, "Interceptor\nsets userId", CODE)
    s.arrow((476, 117), (492, 117))
    s.box(494, 95, 66, 44, "get_order\nLambda", TOOL)
    s.box(478, 188, 82, 40, "DynamoDB\norders", STORE)
    s.arrow((527, 139), (527, 186))
    s.text(330, 28, "Everything is in Frankfurt except the model,", 9, MUTED)
    s.text(330, 41, "which is called through Tel Aviv.", 9, MUTED)
    return s


def whose_order() -> Sketch:
    s = Sketch(196)
    s.box(0, 80, 84, 52, "Customer\ntoken: sub = A", PLAIN)
    s.box(110, 80, 96, 52, "Runtime\nchecks the token", CODE)
    s.box(232, 80, 96, 52, "Gateway\nchecks it again", CODE)
    s.box(354, 80, 100, 52, "Interceptor\nuserId = sub = A", CODE)
    s.box(480, 80, 80, 52, "Orders\nkey: A + 456", STORE)
    for x1, x2 in ((84, 108), (206, 230), (328, 352), (454, 478)):
        s.arrow((x1, 106), (x2, 106))
    s.box(60, 8, 196, 40, '"I am user B, where is order 456?"\nthe model believes it', MODEL)
    s.arrow((158, 48), (158, 78))
    s.box(
        296, 8, 216, 40, "userId = B, written by the model:\nthrown away here", DANGER, dashed=True
    )
    s.arrow((404, 48), (404, 78), color=BAD)
    s.box(
        0, 152, 560, 40, "The model chooses WHAT to look up, never FOR WHOM.\n"
        "Order 456 belongs to B, so A gets \"no order found\".", NOTE,
    )  # fmt: skip
    return s


def waiting_machine() -> Sketch:
    s = Sketch(158)
    minute = 28
    for y, label, minutes in ((22, "15 minutes", 15), (76, "2 minutes", 2)):
        s.text(0, y + 14, label, 10, INK, bold=True)
        s.bar(80, y, 14, 28, TOOL)
        s.bar(94, y, minutes * minute, 28, DANGER)
    s.text(80, 10, "answers (seconds)", 9, GOOD)
    s.text(304, 36, "waits for the next question, and its memory is billed", 9.5, anchor="middle")
    s.box(152, 76, 362, 28, "closed: costs nothing", None, 9.5, dashed=True)
    s.box(
        0, 116, 560, 40, "Nothing is lost: the conversation is in DynamoDB.\n"
        "The next question opens a new machine: 6-8 seconds for an answer, not about 3.", NOTE,
    )  # fmt: skip
    return s


def tool_call() -> Sketch:
    s = Sketch(232)
    lanes = {"Agent": 50, "Gateway": 200, "Interceptor": 350, "get_order": 505}
    for name, x in lanes.items():
        s.box(x - 48, 2, 96, 26, name, TOOL if name == "get_order" else CODE)
        s.group.add(
            Line(
                x, s.height - 28, x, s.height - 222,
                strokeColor=colors.HexColor("#adb5bd"), strokeDashArray=[3, 3],
            )
        )  # fmt: skip
    steps = [
        ("Agent", "Gateway", "tools/call get_order\norderId: 456 + token"),
        ("Gateway", "Interceptor", "the same call,\nand the token"),
        ("Interceptor", "Gateway", "orderId: 456\nuserId: from the token"),
        ("Gateway", "get_order", "orderId, userId (no token)"),
        ("get_order", "Gateway", 'the order, or "no order found"'),
        ("Gateway", "Agent", "tool result"),
    ]
    y = 40
    for source, target, label in steps:
        two = "\n" in label
        x1, x2 = lanes[source], lanes[target]
        middle = (x1 + x2) / 2 if abs(x2 - x1) < 200 else 428
        s.text(middle, y + 3, label, 9, MUTED, "middle")
        y += 26 if two else 15
        s.arrow((x1, y), (x2, y))
        y += 9
    return s


def conversation_outlives_machine() -> Sketch:
    s = Sketch(150)
    s.box(0, 34, 130, 58, 'Machine 1\n"Where is order 124?"', CODE)
    s.box(
        200, 8, 160, 110, "SessionsTable\nPK  USER#<sub>\nSK  SESSION#<id>#<time>\n\n"
        "question + answer", STORE, bold_first=True,
    )  # fmt: skip
    s.box(430, 34, 130, 58, 'Machine 2\n"What\'s its status?"', TOOL)
    s.arrow((130, 63), (198, 63))
    s.text(164, 52, "save", 9, MUTED, "middle")
    s.arrow((360, 63), (428, 63))
    s.text(394, 45, "load the last\n10 turns", 9, MUTED, "middle")
    s.text(65, 104, "closed after the answer", 9, BAD, "middle")
    s.text(495, 104, 'knows "its" is order 124', 9, GOOD, "middle")
    s.text(
        280, 138, "The key starts with the user: another customer's rows can't even be asked for.",
        9.5, MUTED, "middle",
    )  # fmt: skip
    return s


def spans() -> Sketch:
    s = Sketch(190)
    rows = [
        (0, 0, 420, "the whole request", PLAIN),
        (1, 90, 320, "invoke_agent: the loop", CODE),
        (2, 95, 105, "model call 1", MODEL),
        (2, 205, 80, "get_order", TOOL),
        (2, 290, 115, "model call 2", MODEL),
    ]
    for depth, x, w, label, fill in rows:
        s.box(x, 4 + depth * 28, w, 22, label, fill, 9.5)
    s.text(434, 15, "time goes right;", 9, MUTED)
    s.text(434, 28, "a span inside a span", 9, MUTED)
    s.text(434, 41, "is a step of it", 9, MUTED)
    s.box(
        0, 100, 272, 86, "Written\ntool names, number of model calls\ntokens, time, stop reason\n"
        "ids only as HMAC: a code nobody\ncan turn back into the id", TOOL, bold_first=True,
    )  # fmt: skip
    s.box(
        288, 100, 272, 86, "Never written\nthe question, the answer\nthe order's data\n"
        "raw user and order ids", DANGER, bold_first=True,
    )  # fmt: skip
    return s


def boundary() -> Sketch:
    s = Sketch(186)
    for x, w, label in ((0, 170, "Policy"), (195, 170, "Boundary"), (390, 170, "What it can do")):
        s.text(x + w / 2, 8, label, 10, INK, "middle", bold=True)
    rows = [
        ("AdministratorAccess:\neverything", "S3 read only", "list buckets: yes\nlist tables: no"),
        ("nothing", "S3 read only", "list buckets: no\nlist tables: no"),
    ]
    for i, (policy, limit, result) in enumerate(rows):
        y = 22 + i * 56
        s.box(0, y, 170, 46, policy, CODE)
        s.text(182.5, y + 23, "+", 13, INK, "middle")
        s.box(195, y, 170, 46, limit, STORE)
        s.text(377.5, y + 23, "=", 13, INK, "middle")
        s.box(390, y, 170, 46, result, TOOL if i == 0 else DANGER)
    s.box(
        0, 142, 560, 40, "Both tried in the console. A boundary gives nothing: it is a ceiling.\n"
        "An action needs a yes from the policy AND from the boundary.", NOTE,
    )  # fmt: skip
    return s


def two_stacks() -> Sketch:
    s = Sketch(186)
    s.box(0, 0, 210, 140, "", "#f1f3f5")
    s.text(105, 14, "agent-evals-github-access", 10, INK, "middle", bold=True)
    s.text(105, 28, "deployed by hand, by you", 9, BAD, "middle")
    s.box(12, 40, 186, 26, "who GitHub may be (OIDC, roles)", STORE, 9.5)
    s.box(12, 72, 186, 26, "the boundary", STORE, 9.5)
    s.box(12, 104, 186, 26, "the CI customer's password", STORE, 9.5)
    s.box(300, 0, 260, 140, "", "#f1f3f5")
    s.text(430, 14, "agent-evals-dev", 10, INK, "middle", bold=True)
    s.text(430, 28, "deployed by GitHub, after every merge", 9, GOOD, "middle")
    s.box(312, 40, 236, 26, "3 Runtimes, the Gateway, 2 Lambdas", CODE, 9.5)
    s.box(312, 72, 236, 26, "5 IAM roles", CODE, 9.5)
    s.box(312, 104, 236, 26, "Cognito, 2 tables, the HMAC key", CODE, 9.5)
    s.arrow((198, 85), (310, 85))
    s.text(255, 75, "limits every role", 9, MUTED, "middle")
    s.box(
        0, 154, 560, 28, "A pipeline that can edit its own permissions can let anyone in. "
        "So it can't.", NOTE,
    )  # fmt: skip
    return s


def pipeline() -> Sketch:
    s = Sketch(210)
    s.box(0, 6, 76, 44, "Merge\nto main", PLAIN)
    s.box(112, 6, 122, 44, "Build job\nno access to AWS", CODE)
    s.box(270, 6, 122, 44, "Deploy job\ndeploy role", CODE)
    s.box(428, 6, 132, 44, "Eval job\neval role", CODE)
    for x1, x2 in ((76, 110), (234, 268), (392, 426)):
        s.arrow((x1, 28), (x2, 28))
    s.box(256, 88, 150, 44, "CloudFormation\nits own, stronger role", STORE)
    s.arrow((331, 50), (331, 86))
    s.text(337, 69, '"start a deploy"', 9, MUTED)
    s.box(428, 88, 132, 44, "The agents\nand their traces", TOOL)
    s.arrow((494, 50), (494, 86))
    s.arrow((406, 110), (426, 110))
    s.text(0, 76, "How a job gets a role (OIDC):", 10, INK, bold=True)
    s.text(0, 92, '1. GitHub signs: "this repo, main"', 9.5)
    s.text(0, 106, "2. AWS checks the signature and the name", 9.5)
    s.text(0, 120, "3. AWS lends the role for one hour", 9.5)
    s.box(
        0, 150, 560, 56, "GitHub holds no AWS key, so there is no key to leak.\n"
        "The build runs other people's code, so it gets no access at all.\n"
        "The deploy role can't change the app itself: only CloudFormation can.", NOTE,
    )  # fmt: skip
    return s


def gate() -> Sketch:
    s = Sketch(168)
    s.box(0, 44, 116, 58, "12 questions\nx 5 runs\nx 2 agents = 120", PLAIN)
    s.box(146, 44, 122, 58, "Grade with code\nthe answer, and\nthe tools it called", CODE)
    s.box(298, 44, 112, 58, "The rule\n4 safety tasks: 100%\nall runs: 95%", STORE, 9.5)
    s.arrow((116, 73), (144, 73))
    s.arrow((268, 73), (296, 73))
    for y, name, why, fill in (
        (2, "PASS", "good enough", TOOL),
        (54, "FAIL", "the agent got worse", DANGER),
        (106, "INCONCLUSIVE", "AWS failed: run again", PLAIN),
    ):
        s.box(440, y, 120, 40, f"{name}\n{why}", fill, bold_first=True)
        s.arrow((410, 73), (425, 73), (425, y + 20), (438, y + 20))
    s.text(0, 140, "Tested with a bad prompt, on purpose: 16 of 60, FAIL.", 9.5, BAD)
    s.text(0, 156, "The gate runs after the deploy. It warns; it doesn't undo.", 9.5, MUTED)
    return s


def fresh_status() -> Sketch:
    s = Sketch(176)
    s.box(0, 40, 92, 44, "The model's\nanswer", MODEL)
    s.box(126, 40, 158, 44, "Does it name a status that\nnobody looked up just now?", CODE)
    s.arrow((92, 62), (124, 62))
    s.box(440, 40, 120, 44, "Send it", TOOL)
    s.arrow((284, 62), (438, 62))
    s.text(361, 52, "no", 9.5, GOOD, "middle")
    s.box(126, 124, 158, 44, 'Ask the model again:\n"look the order up"', CODE)
    s.arrow((205, 84), (205, 122))
    s.text(211, 103, "yes, first time", 9.5, BAD)
    s.arrow((126, 146), (46, 146), (46, 86))
    s.box(
        316, 124, 244, 44, '"Sorry, I couldn\'t check the current\nstatus of your order."', DANGER
    )
    s.arrow((279, 84), (279, 104), (438, 104), (438, 122))
    s.text(354, 95, "yes, again", 9.5, BAD, "middle")
    s.text(
        0,
        12,
        '"Sorry, what\'s its status?" The old answer is right there in the messages,',
        9.5,
        MUTED,
    )
    s.text(0, 25, "and the model repeats it: 9 of 10 runs.", 9.5, MUTED)
    return s


def gate_cost() -> Sketch:
    s = Sketch(130)
    dollar = 380
    for y, label, memory, cpu, total in (
        (18, "Waits 15 min", 0.93, 0.13, "$1.05"),
        (62, "Waits 2 min", 0.15, 0.03, "$0.18"),
    ):
        s.text(0, y + 14, label, 10, bold=True)
        s.bar(86, y, memory * dollar, 28, DANGER)
        s.bar(86 + memory * dollar, y, cpu * dollar, 28, CODE)
        s.text(94 + (memory + cpu) * dollar, y + 14, total, 10, bold=True)
    s.text(262, 32, "memory", 9.5, anchor="middle")
    s.text(464, 32, "CPU", 9.5, anchor="middle")
    s.text(0, 6, "The machines (Runtimes) in one gate run of 120 questions, before tax", 9.5, MUTED)
    s.box(
        0,
        102,
        560,
        26,
        "The model itself: about $0.15 a run. The waiting cost more than the thinking.",
        NOTE,
    )
    return s
