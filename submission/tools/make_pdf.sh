#!/bin/sh
# Convert the finals report DOCX to PDF. LibreOffice here cannot see macOS system fonts,
# so the Chinese fonts are copied into a private profile and the PDF-only copy maps 宋体/黑体/仿宋 to them.
set -e
D=$(cd "$(dirname "$0")" && pwd)
F="$D/../final"
P="$D/.lo_profile"; W="$D/.pdfwork"
mkdir -p "$P/user/fonts" "$W"
[ -f "$P/user/fonts/Songti.ttc" ] || cp /System/Library/Fonts/Supplemental/Songti.ttc "$P/user/fonts/"
[ -f "$P/user/fonts/STHeiti Medium.ttc" ] || cp "/System/Library/Fonts/STHeiti Medium.ttc" "$P/user/fonts/"
[ -f "$P/user/fonts/STFANGSO.ttf" ] || cp "$(fc-list | grep -i 'STFANGSO.ttf' | head -1 | cut -d: -f1)" "$P/user/fonts/"
python3 - "$F/GlobalInfra_AI_AI出海应用设计报告.docx" "$W/GlobalInfra_AI_AI出海应用设计报告.docx" <<'PY'
import sys, zipfile
src, dst = sys.argv[1], sys.argv[2]
with zipfile.ZipFile(src) as zi, zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zo:
    for it in zi.infolist():
        data = zi.read(it.filename)
        if it.filename.endswith(".xml"):
            data = data.decode().replace('"宋体"', '"Songti SC"').replace('"黑体"', '"Heiti SC"').replace('"仿宋"', '"STFangsong"').encode()
        zo.writestr(it, data)
PY
(cd "$W" && soffice -env:UserInstallation="file://$P" --headless --convert-to pdf GlobalInfra_AI_AI出海应用设计报告.docx >/dev/null 2>&1)
cp "$W/GlobalInfra_AI_AI出海应用设计报告.pdf" "$F/"
pdfinfo "$F/GlobalInfra_AI_AI出海应用设计报告.pdf" | grep Pages
