"""Package the V6.1 finals submission. Usage: pack_finals.py <freeze-commit-or-label>"""
import hashlib, json, sys, zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SUB, FINAL = ROOT / "submission", ROOT / "submission" / "final"
REPO = ROOT
PKG = "GlobalInfra_AI_AI出海赛道_决赛提交材料_V6.1"
ZIP = FINAL / "GlobalInfra_AI_交融杯_AI出海赛道_决赛提交包_V6.1.zip"
COMMIT = sys.argv[1]
ZIP_TIME = (2026, 11, 27, 0, 0, 0)

docs = ["02_五分钟演示脚本与分镜.md", "03_证据真实性与数据边界清单.md", "04_模型与算法评测报告.md",
        "05_一键复现与开源说明.md", "06_最终提交检查表.md", "07_参赛版本发布说明.md", "08_第三方组件清单.md", "README.md"]
entries = [(f"{PKG}/GlobalInfra_AI_AI出海应用设计报告.docx", (FINAL / "GlobalInfra_AI_AI出海应用设计报告.docx").read_bytes()),
           (f"{PKG}/GlobalInfra_AI_AI出海应用设计报告.pdf", (FINAL / "GlobalInfra_AI_AI出海应用设计报告.pdf").read_bytes())]
for name in docs:
    text = (SUB / name).read_text(encoding="utf-8").replace("FREEZE_COMMIT", COMMIT)
    assert "V5.1 历史" not in text, name
    entries.append((f"{PKG}/{name}", text.encode("utf-8")))
for name in ["LICENSE", "NOTICE.md", "NOTICE.zh-CN.md"]:
    entries.append((f"{PKG}/开源许可/{name}", (REPO / name).read_bytes()))

files = [{"path": p, "bytes": len(b), "sha256": hashlib.sha256(b).hexdigest()} for p, b in entries]
manifest = {
    "package": "GlobalInfra AI 第二届交融杯 AI出海赛道决赛提交材料",
    "release": "V6.1 决赛版",
    "freeze_commit": COMMIT,
    "scoring_standard": "附件5 第二届“交融杯”决赛评分标准 赛道三 AI出海（11 项，100 分）",
    "data_boundary": "项目、事件、函件、合同样例、数字孪生和评测样本均为合成数据；东海岸铁路资料来自公开报道；条款库为官方法规释义，不构成法律意见。",
    "manual_items_remaining": ["团队成员与报名编号", "配对计时试验结果", "属地专家抽审", "决赛 PPT 与重录视频"],
    "files": files,
}
man = json.dumps(manifest, ensure_ascii=False, indent=2).encode() + b"\n"
sums = "".join(f"{f['sha256']}  {f['path']}\n" for f in files).encode()
(FINAL / "FINAL_SUBMISSION_MANIFEST.json").write_bytes(man)
(FINAL / "SHA256SUMS.txt").write_bytes(sums)
entries += [(f"{PKG}/FINAL_SUBMISSION_MANIFEST.json", man), (f"{PKG}/SHA256SUMS.txt", sums)]
with zipfile.ZipFile(ZIP, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
    for p, b in entries:
        info = zipfile.ZipInfo(p, ZIP_TIME); info.compress_type = zipfile.ZIP_DEFLATED; info.external_attr = 0o100644 << 16
        z.writestr(info, b)
print(ZIP, ZIP.stat().st_size, len(entries), "files")
