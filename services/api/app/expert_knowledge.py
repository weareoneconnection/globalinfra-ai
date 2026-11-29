"""Knowledge entries for the three expert agents (drawing_qto, corrective_action,
environment_stakeholder).

Two kinds of entry, each labelled in ``document_type`` and ``tags``:

* ``SYNTHETIC`` project procedures. They are invented for the demo and are not
  any real project's documents. They give the agents a procedure to cite
  when a case concerns drawing control, quantity takeoff, corrective-action
  closure or community complaints.
* ``REGULATION_INDEX`` entries for public laws. Each one names the instrument,
  the authority and the public URL to check. The text is **not** reproduced
  and no clause is paraphrased: the entry tells a reader where the governing
  text is and what to confirm there. Numeric limits are never stored here.

Every entry is advisory, and the seeded knowledge base is the only place the
agents can cite from. An agent that finds nothing relevant records a gap.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from .i18n import bi
from .models import KnowledgeDocument

SYNTHETIC_TAG = "SYNTHETIC"
EXPERT_REVIEW_TAG = "EXPERT_REVIEW_REQUIRED"

EXPERT_PROCEDURES = [
    {
        "ref": "PROC-DRW-01", "agent": "drawing_qto", "title": ("Synthetic Drawing Review and Revision Control Procedure", "模拟图纸会审与版次控制程序"),
        "summary": ("Synthetic procedure for checking drawing number, revision, title block, dimensions, levels and schedules before construction use.",
                    "关于施工使用前核对图号、版次、图签、尺寸、标高及明细表的模拟程序。"),
        "content": ("Before a drawing is used for construction, check that the drawing number and revision agree with the title block and the revision register; "
                    "that the revision history records each change with its date and reason; that dimension chains close within tolerance and each dimension is stated once; "
                    "that floor levels agree across plans, sections and the level schedule; and that room names in the schedule match the plan. Each mismatch is an open "
                    "review item for the design engineer. The reviewer does not change the drawing or the revision.",
                    "施工使用图纸前，须核对图号与版次与图签及版次登记表一致；版次记录须逐项写明日期与原因；尺寸链须在公差内闭合且每个尺寸只标注一次；"
                    "楼面标高须在平面、剖面与标高表之间一致；明细表中的房间名称须与平面一致。每一处不一致均为供设计工程师处理的待复核事项，复核人不得擅自修改图纸或版次。"),
        "tags": ["drawing", "revision", "title block", "dimension", "level", "schedule"],
    },
    {
        "ref": "PROC-QTO-01", "agent": "drawing_qto", "title": ("Synthetic Quantity Takeoff Procedure", "模拟工程量计算程序"),
        "summary": ("Synthetic rule: quantities come only from confirmed geometry and parameters; anything unconfirmed is shown as blocked.",
                    "模拟规则：工程量仅取自已确认的几何与参数，未确认的项目显示为阻塞。"),
        "content": ("A quantity is taken only from confirmed geometry and confirmed parameters such as scale, unit, storey height and wall thickness. A line with any "
                    "unconfirmed input is shown as blocked with its reason and is not estimated. Draft quantities are checked by the quantity surveyor against the "
                    "Bill of Quantities before any tender use.",
                    "工程量仅取自已确认的几何与参数，如比例、单位、层高与墙厚。任一输入未确认的行均显示为阻塞并注明原因，不做估算。"
                    "草稿工程量须经造价工程师对照工程量清单复核后，方可用于招标。"),
        "tags": ["quantity", "takeoff", "bill of quantities", "blocked", "confirmed inputs"],
    },
    {
        "ref": "PROC-NCR-01", "agent": "corrective_action", "title": ("Synthetic Corrective Action and Closure Procedure", "模拟整改与关闭程序"),
        "summary": ("Synthetic procedure: numbered requirements, before and after evidence, re-inspection by a qualified engineer, recurrence and escalation.",
                    "模拟程序：编号整改要求、整改前后证据、合格工程师复检、复发及升级规则。"),
        "content": ("Each NCR, SIR or safety NCR requirement is recorded as a numbered requirement item at dispatch. The responsible party submits before and after "
                    "evidence with location, capture time and a description that addresses each item. The gap check lists missing or unaddressed items; it is not a "
                    "pass. Closure requires re-inspection by a qualified engineer who records the outcome. Repeat findings with the same issue key within 12 months are "
                    "linked as recurrence and reviewed by the QA/QC manager. Overdue tasks escalate to the project manager at the due date, to the HSE manager after "
                    "7 days and to the organization administrator after 14 days.",
                    "派发时，每条 NCR、SIR 或安全 NCR 整改要求均记录为编号条目。责任方提交整改前后证据，附位置、拍摄时间及逐条对应的说明。缺口检查仅列出缺失或未被说明的条目，"
                    "不构成合格结论。关闭须由合格工程师复检并记录结果。12 个月内相同问题键的重复发现记为复发，由质量经理复核。超期任务于到期日升级至项目经理，"
                    "超期 7 天升级至 HSE 经理，超期 14 天升级至组织管理员。"),
        "tags": ["corrective action", "ncr", "sir", "safety ncr", "reinspection", "recurrence", "overdue"],
    },
    {
        "ref": "PROC-ENV-01", "agent": "environment_stakeholder", "title": ("Synthetic Environmental Compliance and Community Complaint Procedure", "模拟环境合规与社区投诉程序"),
        "summary": ("Synthetic procedure for logging and classifying complaints and government letters, and for replying against permit conditions.",
                    "关于登记、分类投诉与政府函件，并依据许可条件答复的模拟程序。"),
        "content": ("Log every community complaint and government letter with the date received, sender, reference and deadline. Classify it as a permit condition "
                    "(dust, noise, drainage or discharge), a nuisance complaint or an information request. Check the relevant monitoring records against the permit limits "
                    "before replying. Replies cite the permit condition or regulation relied on. A first reply does not admit liability; the matter is escalated to the "
                    "environment manager.",
                    "每份社区投诉与政府函件均须登记收到日期、发函方、编号及答复时限，并分类为许可条件事项（粉尘、噪声、排水或排放）、扰民投诉或信息请求。"
                    "答复前，须将相关监测记录与许可限值逐项核对。答复须引用所依据的许可条件或法规；首次答复不得承认责任，事项须升级至环境经理。"),
        "tags": ["environment", "dust", "noise", "drainage", "discharge", "complaint", "government letter", "permit condition"],
    },
]

PUBLIC_INDEXES = [
    {
        "ref": "MY-EQA-1974", "country": "MY", "category": ("Environment", "环境"), "authority": "Department of Environment Malaysia (JAS)",
        "title": ("Environmental Quality Act 1974 (Act 127)", "1974 年环境质量法令（第 127 号）"), "url": "https://www.doe.gov.my/",
        "summary": ("Principal Malaysian statute on pollution control and environmental permits; the source index for approval conditions.",
                    "马来西亚污染控制与环境许可的主要法令；审批条件的来源索引。"),
        "content": ("Environmental Quality Act 1974 is Malaysia's principal statute for pollution control. Environmental conditions attached to approvals, and the "
                    "environmental impact assessment regime, sit under it. Project teams must confirm the current consolidated text and any subsidiary orders; this entry "
                    "does not reproduce the Act.",
                    "1974 年环境质量法令是马来西亚污染控制的主要法令，审批附带的环境条件及环境影响评估制度均据此执行。项目团队须确认现行合订文本及附属命令；本条目不复述法令内容。"),
        "tags": ["environment", "permit", "pollution", "EQA"],
    },
    {
        "ref": "MY-EIA-2015", "country": "MY", "category": ("Environment", "环境"), "authority": "Department of Environment Malaysia (JAS)",
        "title": ("Environmental Impact Assessment Order 2015 (prescribed activities)", "2015 年环境影响评估命令（指定活动）"), "url": "https://www.doe.gov.my/",
        "summary": ("Index for which prescribed activities need an EIA report before approval; confirm the category for the project.",
                    "列明哪些指定活动在审批前须提交环境影响评估报告的索引；须确认项目所属类别。"),
        "content": ("Prescribed activities listed in the EIA Order require an environmental impact assessment report before approval. Confirm whether the project or its "
                    "construction camp, quarry or plant falls within a prescribed category and the current approval authority.",
                    "环境影响评估命令所列指定活动须在审批前提交环境影响评估报告。须确认项目、施工营地、采石场或设备场是否属于指定类别，以及现行审批机关。"),
        "tags": ["EIA", "permit", "prescribed activity"],
    },
    {
        "ref": "MY-DOE-NOISE", "country": "MY", "category": ("Environment", "环境"), "authority": "Department of Environment Malaysia (JAS)",
        "title": ("DOE environmental noise guidance (index)", "环境局噪声指南（索引）"), "url": "https://www.doe.gov.my/",
        "summary": ("Index only for noise limits; numeric limits must come from the approval conditions or the current guidance text.",
                    "仅为噪声限值索引；数值限值须取自审批条件或现行指南原文。"),
        "content": ("The Department of Environment publishes guidance on environmental noise from construction and industrial activity. This entry holds no numeric limit. "
                    "Where an approval condition states a limit, that condition governs the site; confirm the current guidance text before quoting any value.",
                    "环境局发布了关于建筑与工业活动环境噪声的指南。本条目不含数值限值；若审批条件规定了限值，以审批条件为准。引用任何数值前须确认现行指南原文。"),
        "tags": ["noise", "environment", "complaint"],
    },
    {
        "ref": "ID-UU32-2009", "country": "ID", "category": ("Environment", "环境"), "authority": "Ministry of Environment and Forestry (KLHK)",
        "title": ("UU 32/2009 Environmental Protection and Management (PPLH)", "UU 32/2009 环境保护与管理法（PPLH）"), "url": "https://peraturan.go.id/",
        "summary": ("Indonesian framework law for environmental permits, pollution control and environmental documents.",
                    "印尼关于环境许可、污染控制及环境文件的框架法。"),
        "content": ("UU 32/2009 requires environmental documents (AMDAL, UKL-UPL or SPPL) for activities with environmental impact and sets pollution-control duties. "
                    "Confirm the document type that applies and the regional environment agency competent for the site.",
                    "UU 32/2009 要求对有环境影响的活动提交环境文件（AMDAL、UKL-UPL 或 SPPL），并规定污染控制义务。须确认适用的文件类型及项目所在地的主管环境机关。"),
        "tags": ["AMDAL", "environment", "permit", "UKL-UPL"],
    },
    {
        "ref": "ID-PP22-2021", "country": "ID", "category": ("Environment", "环境"), "authority": "Government of Indonesia",
        "title": ("Government Regulation 22/2021 (implementing UU 32/2009)", "政府条例 22/2021（UU 32/2009 实施细则）"), "url": "https://peraturan.go.id/",
        "summary": ("Implementing regulation setting the categories of environmental document; confirm which category applies.",
                    "规定环境文件类别的实施条例；须确认适用类别。"),
        "content": ("Implementing regulation under UU 32/2009 that sets the categories of environmental document (AMDAL, UKL-UPL, SPPL) and their approval routes. "
                    "Confirm the category and the approving authority for each site.",
                    "UU 32/2009 的实施条例，规定环境文件类别（AMDAL、UKL-UPL、SPPL）及其审批路径。每个场地均须确认类别与审批机关。"),
        "tags": ["AMDAL", "UKL-UPL", "environment document"],
    },
    {
        "ref": "AE-FED-24-1999", "country": "AE", "category": ("Environment", "环境"), "authority": "Federal and emirate environment authorities",
        "title": ("Federal Law No. 24 of 1999 on environment protection", "1999 年第 24 号联邦环境保护法"), "url": "https://u.ae/",
        "summary": ("Federal framework for environmental protection and pollution control; emirate agencies may add permit conditions.",
                    "联邦环境保护与污染控制框架；酋长国机关可增加许可条件。"),
        "content": ("Federal Law No. 24 of 1999 is the UAE framework for environmental protection and pollution control. Emirate-level agencies issue approvals and may "
                    "attach further conditions. Confirm the competent emirate authority and the current amendments for the site.",
                    "1999 年第 24 号联邦法是阿联酋环境保护与污染控制框架。酋长国级机关负责审批，并可附加条件。须确认项目所在酋长国的主管机关及现行修订。"),
        "tags": ["environment", "permit", "pollution"],
    },
    {
        "ref": "SA-ENV-LAW", "country": "SA", "category": ("Environment", "环境"), "authority": "Ministry of Environment, Water and Agriculture",
        "title": ("Saudi Environment Law and implementing regulations (index)", "沙特环境法及实施条例（索引）"), "url": "https://mewa.gov.sa/",
        "summary": ("Index to the Saudi environmental framework for pollution control and permits; confirm the permit and regulations for the site.",
                    "沙特污染控制与许可环境框架的索引；须确认项目所需许可及条例。"),
        "content": ("The Saudi environmental framework for pollution control and environmental permits is administered by the Ministry of Environment, Water and Agriculture. "
                    "This entry is an index only; confirm the specific permit and implementing regulations for the site before relying on them.",
                    "沙特污染控制与环境许可框架由环境、水与农业部管理。本条目仅为索引；依赖前须确认项目适用的具体许可及实施条例。"),
        "tags": ["environment", "permit", "pollution"],
    },
]


def _values(ref: str, title, category, country, authority, summary, content, url, tags, document_type, status) -> dict:
    body = bi(*content)
    return dict(
        title=bi(*title), category=bi(*category), jurisdiction=bi(country or "Project", country or "项目"),
        language=bi("English", "英语"), source_ref=ref, content=body, summary=bi(*summary),
        country_code=country, document_type=document_type, authority=authority, version="1.0", status=status,
        effective_date=None, review_due="2027-06-30", source_url=url,
        content_hash=_content_hash(body, ref), tags=tags, lifecycle_stages=["construction", "operations"],
        confidentiality="PUBLIC", updated_at=datetime(2026, 11, 29),
    )


def _content_hash(content: dict, ref: str) -> str:
    return hashlib.sha256(json.dumps([content, ref, "1.0"], ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def seed_expert_knowledge(db: Session) -> None:
    """Idempotent: inserts or refreshes the expert entries by ``source_ref``."""
    for entry in EXPERT_PROCEDURES:
        values = _values(
            entry["ref"], entry["title"], ("Project Procedure", "项目程序"), None, None, entry["summary"],
            entry["content"], None, [entry["agent"], SYNTHETIC_TAG, EXPERT_REVIEW_TAG, *entry["tags"]], "PROCEDURE", "CURRENT",
        )
        _upsert(db, entry["ref"], values)
    for entry in PUBLIC_INDEXES:
        values = _values(
            entry["ref"], entry["title"], entry["category"], entry["country"], entry["authority"], entry["summary"],
            entry["content"], entry["url"], ["environment_stakeholder", EXPERT_REVIEW_TAG, *entry["tags"]], "REGULATION_INDEX", "CURRENT",
        )
        _upsert(db, entry["ref"], values)


def _upsert(db: Session, ref: str, values: dict) -> None:
    document = db.scalar(select(KnowledgeDocument).where(KnowledgeDocument.source_ref == ref))
    if document is None:
        db.add(KnowledgeDocument(**values))
    else:
        for key, value in values.items():
            setattr(document, key, value)
