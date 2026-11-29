"""Build the V6.1 finals report from the canonical submission folder without touching repo code."""
import sys
from pathlib import Path
SUB_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import report_builder as b
from PIL import Image, ImageDraw

b.ASSET_DIR = SUB_ROOT / "submission" / "assets"
b.SCREENSHOT = b.ASSET_DIR / "phase91-production.png"

def create_architecture(path):
    img = Image.new("RGB", (1800, 1080), "white")
    draw = ImageDraw.Draw(img)
    draw.text((900, 45), "GlobalInfra AI 总体架构（V6.1 决赛版）", font=b.pil_font(46, True), fill="#0B1F33", anchor="ma")
    label_font, text_font = b.pil_font(31, True), b.pil_font(23)
    rows = [
        (130, "接入层", ["多语函件与文本\n中英马印阿", "PDF DOCX TXT", "现场 PWA\n离线上报", "企业连接器", "BIM GIS IoT"], "#EAF2F8"),
        (315, "智能层", ["总调度\n18 个子智能体", "智能体组织 3.0\n20 个专业智能体", "14 个标准技能\n全生命周期", "条款级检索\n合同风险审查", "受约束生成\n三档核验"], "#D9EAF7"),
        (500, "国际适配层", ["5 语种\n785 术语", "四国国家包\n271 条条款", "许可关口\n主管机关", "数据分级路由\nrestricted 本地", "云端与本地模型"], "#CBE3F6"),
        (685, "项目数字主线", ["项目与阶段", "事件与案例", "证据与决策", "行动与核验", "Twin ID 孪生"], "#DDEBF7"),
        (870, "治理与部署", ["身份 RBAC\n项目范围", "人工分权审批", "执行回执\n只出草稿", "独立核验\n签名证据", "云端 私有化 边缘"], "#E8EEF5"),
    ]
    for row_index, (y, label, items, fill) in enumerate(rows):
        b.rounded_box(draw, (80, y, 300, y + 130), "#17365D", "#17365D", radius=18)
        b.centered_multiline(draw, (80, y, 300, y + 130), label, label_font, "white")
        box_w, gap, start_x = 252, 18, 340
        for i, item in enumerate(items):
            x = start_x + i * (box_w + gap)
            b.rounded_box(draw, (x, y, x + box_w, y + 130), fill, "#7EA6C9", radius=18)
            b.centered_multiline(draw, (x + 12, y + 8, x + box_w - 12, y + 122), item, text_font)
        if row_index < len(rows) - 1:
            draw.line((900, y + 132, 900, y + 177), fill="#2F75B5", width=6)
            draw.polygon([(884, y + 164), (916, y + 164), (900, y + 184)], fill="#2F75B5")
    img.save(path, quality=95)

b.create_architecture = create_architecture
import json, re, subprocess, zipfile

SRC = SUB_ROOT / "submission" / "report_source.md"
DOCX = SUB_ROOT / "submission" / "final" / "GlobalInfra_AI_AI出海应用设计报告.docx"
PDF = DOCX.with_suffix(".pdf")
META = {"title": "GlobalInfra AI AI出海应用设计报告（V6.1 决赛版）",
        "keywords": "AI出海,交通基础设施,属地合规,多智能体,条款级知识库,可信执行"}


def fangsong_everywhere(path):
    """Template parts (doc defaults, footer) still name 宋体/黑体; the print edition is 仿宋 throughout."""
    tmp = path.with_suffix(".fs.docx")
    with zipfile.ZipFile(path) as zi, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zo:
        for it in zi.infolist():
            data = zi.read(it.filename)
            if it.filename.endswith(".xml"):
                data = data.decode().replace('"宋体"', '"仿宋"').replace('"黑体"', '"仿宋"').replace('"楷体"', '"仿宋"').encode()
            zo.writestr(it, data)
    tmp.replace(path)


def build(pages=None):
    b.build_report(source=SRC, output=DOCX, root=SUB_ROOT, meta=META, toc_pages=pages)
    fangsong_everywhere(DOCX)
    subprocess.run(["sh", str(Path(__file__).resolve().parent / "make_pdf.sh")], check=True, capture_output=True)


def heading_pages():
    n = int(re.search(r"Pages:\s+(\d+)", subprocess.run(["pdfinfo", str(PDF)], capture_output=True, text=True).stdout).group(1))
    texts = [re.sub(r"\s+", "", subprocess.run(["pdftotext", "-f", str(i), "-l", str(i), str(PDF), "-"], capture_output=True, text=True).stdout) for i in range(1, n + 1)]
    toc = next(i for i, t in enumerate(texts) if t.startswith("目录"))
    cur = toc
    while cur < n and "...." in texts[cur]:   # the contents pages themselves
        cur += 1
    pages = []
    for _, text in b.toc_headings(SRC.read_text(encoding="utf-8").splitlines()):
        key = re.sub(r"\s+", "", text)[:14]
        for i in range(cur, n):
            if key in texts[i]:
                cur = i
                break
        else:
            raise SystemExit(f"heading not found: {text}")
        pages.append(str(cur + 1))
    return pages


build()
first = heading_pages()
build(first)
second = heading_pages()
assert first == second, "TOC page numbers moved between passes"
print(DOCX, "TOC entries:", len(second))
