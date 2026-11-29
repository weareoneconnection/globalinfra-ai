"""Agent cards: the single, versioned definition of every agent.

A card states what an agent is responsible for, which tools it may call,
how much evidence it needs before it may conclude, and what it must do when
it cannot conclude. The public directory (``GET /agents``), the team
assembler and the runtime all read the same cards, so what the
organization page shows is what actually runs.

Every specialist is advise-only: no card grants execution, approval or
external-delivery authority. Those stay human actions in the governed
workflow.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from ..agents import AGENTS
from ..i18n import bi

CARD_VERSION = "3.0"

# Agents that coordinate the organization rather than analyse a discipline.
GOVERNANCE_AGENTS = ("planning", "localization", "verification")


@dataclass(frozen=True)
class AgentCard:
    id: str
    name: dict
    group: dict
    role: dict
    risk_level: str
    focus: dict
    focus_terms: str
    tools: tuple[str, ...]
    actions: tuple[dict, ...] = ()
    gap_question: dict | None = None
    country_terms: dict[str, str] = field(default_factory=dict)
    authority: str = "advise_only"
    min_confident_evidence: int = 1
    version: str = CARD_VERSION

    def payload(self) -> dict:
        return {
            "id": self.id, "name": self.name, "group": self.group, "role": self.role,
            "risk_level": self.risk_level, "focus": self.focus, "tools": list(self.tools),
            "authority": self.authority, "version": self.version,
            "governance": self.id in GOVERNANCE_AGENTS,
            "evidence_policy": bi(
                f"At least {self.min_confident_evidence} confident source must back a conclusion; otherwise the finding is recorded as an evidence gap.",
                f"结论至少需要 {self.min_confident_evidence} 条高相关来源支撑，否则记为证据缺口。",
            ),
            "escalation": self.gap_question,
            "countries": sorted(self.country_terms),
        }


def _action(en: str, zh: str, owner_en: str, owner_zh: str) -> dict:
    return {"text": bi(en, zh), "owner_role": bi(owner_en, owner_zh)}


# Discipline-specific behaviour. Search terms bias retrieval toward the
# agent's discipline; actions are what a confident finding recommends;
# the gap question is what the agent asks a human when evidence is missing.
SPECS: dict[str, dict] = {
    "contract": dict(
        focus=bi("contractual responsibility", "合同责任划分"),
        terms="contract clause responsibility matrix scope exclusion temporary works variation instruction 合同 条款 责任 矩阵 范围 除外 临时工程 变更 指令",
        tools=("knowledge.search", "case.precedents"),
        actions=(_action("Confirm the contractual position against the cited clause before replying", "依据所引条款确认合同立场后再答复", "Contract Manager", "合同经理"),),
        gap=bi("Which contract clause or written instruction governs this matter?", "该事项适用哪一条合同条款或哪一份书面指令？"),
    ),
    "cost": dict(
        focus=bi("cost and valuation", "费用与计价"),
        terms="cost valuation rate bill of quantities budget forecast variation price quantity 费用 计价 单价 工程量清单 预算 预测 变更 工程量",
        tools=("knowledge.search", "cost.estimate", "project.status"),
        actions=(_action("Value the change against contract rates and record the cost exposure", "按合同单价对变更计价并记录费用敞口", "Quantity Surveyor", "造价工程师"),),
        gap=bi("Please provide the quantities and the rate build-up for the claimed change.", "请提供所申请变更的工程量和单价分析。"),
    ),
    "claims": dict(
        focus=bi("entitlement and time", "权利与工期"),
        terms="claim entitlement notice time bar extension of time delay evidence timeline instruction 索赔 权利 通知 时效 工期延长 延误 证据 时间线 指令",
        tools=("knowledge.search", "schedule.impact", "case.precedents"),
        actions=(_action("Check notice timing and entitlement before accepting any time or cost", "在接受任何工期或费用前核查通知时效与权利依据", "Claims Manager", "索赔经理"),),
        gap=bi("When was the event first notified, and is there a written instruction for it?", "该事件最早何时通知？是否有书面指令？"),
    ),
    "engineering": dict(
        focus=bi("technical/engineering causation", "工程技术成因"),
        terms="engineering technical evidence crack location width chronology causation structural 工程 技术 证据 裂缝 位置 宽度 时序 成因",
        tools=("knowledge.search", "twin.locate"),
        actions=(_action("Record the technical facts and cause before any responsibility is assigned", "在认定责任前记录技术事实与成因", "Lead Engineer", "主任工程师"),),
        gap=bi("What are the technical facts (location, element, dimensions, chronology)?", "请提供技术事实（位置、构件、尺寸、时间顺序）。"),
    ),
    "interface": dict(
        focus=bi("cross-discipline interface coordination", "跨专业接口协调"),
        terms="interface civil mep rail systems external boundary coordination earthwork 接口 土建 机电 轨道 系统 边界 协调 土方",
        tools=("knowledge.search", "twin.locate"),
        actions=(_action("Hold a joint interface review and agree the boundary in writing", "召开接口联合复核并书面确认边界", "Interface Manager", "接口经理"),),
        gap=bi("Which package and party own the interface boundary here?", "该接口边界归属哪个标段和哪一方？"),
    ),
    "hse": dict(
        focus=bi("safety and environmental control", "安全与环境管控"),
        terms="safety environment hazard control fall protection working at height ppe 安全 环境 危险源 管控 坠落 防护 高处作业",
        tools=("knowledge.search", "twin.locate", "permit.gates"),
        actions=(_action("Stop the unsafe activity and verify controls before restart", "停止不安全作业，复工前核实管控措施", "HSE Manager", "HSE 经理"),),
        gap=bi("Which control measures were in place at the time of the observation?", "发现问题时现场有哪些管控措施？"),
        country=dict(MY="DOSH OSHA Act 514 CIDB", ID="K3 SMK3", SA="OSH regulations", AE="MOHRE OHS"),
    ),
    "compliance": dict(
        focus=bi("local compliance and permitting", "当地合规与许可"),
        terms="compliance permit local law regulation method statement approval registration 合规 许可 当地法规 施工方案 审批 注册",
        tools=("knowledge.search", "permit.gates"),
        actions=(_action("Confirm the permit and registration gates with the competent authority", "向主管机关确认许可和注册关卡", "Compliance Manager", "合规经理"),),
        gap=bi("Which local permits or registrations already exist for this work?", "该作业目前已具备哪些当地许可或注册？"),
        country=dict(MY="CIDB DOSH registration permit", ID="OSS NIB PBG SLF", SA="Balady SBC licence", AE="Civil Defence NOC"),
    ),
    "workforce": dict(
        focus=bi("workforce competency and training", "人力资质与培训"),
        terms="workforce competency training productivity localization registration 人力 能力 资质 培训 生产率 本地化 注册",
        tools=("knowledge.search",),
        actions=(_action("Verify competency records and deliver toolbox training in the local language", "核查资质记录并以当地语言开展班前培训", "Training Lead", "培训负责人"),),
        gap=bi("Do the workers involved hold the required competency records?", "涉及的作业人员是否具备所需资质记录？"),
        country=dict(MY="CIDB personnel registration Bahasa Melayu"),
    ),
    "quality": dict(
        focus=bi("inspection and defect disposition", "检验与缺陷处置"),
        terms="quality inspection ncr defect corrective action trend crack honeycomb 质量 检验 不符合项 缺陷 纠正措施 趋势 裂缝 蜂窝",
        tools=("knowledge.search", "twin.locate", "case.precedents"),
        actions=(_action("Raise or close the NCR with a verified corrective action", "以经验证的纠正措施提出或关闭不符合项", "QA/QC Manager", "质量经理"),),
        gap=bi("Is there an inspection record or ITP hold point for this element?", "该构件是否有检验记录或 ITP 停检点？"),
    ),
    "construction": dict(
        focus=bi("site execution and work packages", "现场施工与工作包"),
        terms="construction work package method site condition progress 施工 工作包 方法 现场条件 进度",
        tools=("knowledge.search", "project.status"),
        actions=(_action("Adjust the work package sequence and brief the site team", "调整工作包顺序并向现场班组交底", "Construction Manager", "施工经理"),),
        gap=bi("Which work package and crew are affected?", "受影响的是哪个工作包和班组？"),
    ),
    "knowledge": dict(
        focus=bi("approved project precedent", "已批准的项目先例"),
        terms="knowledge approved project memory standards lessons learned 知识 项目记忆 标准 经验教训",
        tools=("knowledge.search", "case.precedents"),
        actions=(_action("Apply the approved precedent and record the lesson learned", "参照已批准先例并记录经验教训", "Document Controller", "文控负责人"),),
        gap=None,
    ),
    "procurement": dict(
        focus=bi("procurement and supply", "采购与供应"),
        terms="procurement supplier delivery lead time purchase order 采购 供应商 交付 周期 订单",
        tools=("knowledge.search", "project.status"),
        actions=(_action("Confirm supplier lead time and delivery commitments", "确认供应商交付周期与承诺", "Procurement Manager", "采购经理"),),
        gap=bi("Which supplier and purchase order are involved, and what is the promised delivery date?", "涉及哪家供应商和哪张订单？承诺交付日期是什么？"),
    ),
    "plant": dict(
        focus=bi("plant and equipment readiness", "机械设备就绪"),
        terms="plant equipment crane lifting maintenance breakdown utilization inspection certificate 设备 起重机 吊装 维护 故障 利用率 检验证书",
        tools=("knowledge.search", "permit.gates"),
        actions=(_action("Verify equipment inspection certificates before use", "使用前核验设备检验证书", "Plant Manager", "设备经理"),),
        gap=bi("Is there a valid inspection certificate for the equipment involved?", "涉及的设备是否有有效检验证书？"),
    ),
    "commissioning": dict(
        focus=bi("testing and commissioning readiness", "测试与调试就绪"),
        terms="commissioning testing punch list handover system readiness 调试 测试 遗留项 移交 系统就绪",
        tools=("knowledge.search", "twin.locate"),
        actions=(_action("Update the system readiness and punch list status", "更新系统就绪度与遗留项状态", "Commissioning Manager", "调试经理"),),
        gap=bi("Which system and test pack does this affect?", "受影响的是哪个系统和哪个试验包？"),
    ),
    "asset": dict(
        focus=bi("asset handover and operations", "资产移交与运维"),
        terms="asset register handover maintenance operations 资产 台账 移交 维护 运营",
        tools=("knowledge.search", "twin.locate"),
        actions=(_action("Update the asset register and maintenance plan", "更新资产台账与维护计划", "Asset Manager", "资产经理"),),
        gap=bi("Which asset tag and maintenance plan apply?", "适用哪个资产编号和维护计划？"),
    ),
    "risk": dict(
        focus=bi("risk exposure and mitigation", "风险敞口与缓解"),
        terms="risk exposure probability impact mitigation contingency 风险 敞口 概率 影响 缓解 应急",
        tools=("knowledge.search", "project.status", "case.precedents"),
        actions=(_action("Record the risk in the register with an owner and mitigation", "将风险登记入册并指定负责人与缓解措施", "Risk Manager", "风险经理"),),
        gap=None,
    ),
    "design-review": dict(
        focus=bi("design review, RFIs and design decisions", "设计评审、技术澄清与设计决策"),
        terms="design review rfi request for information clarification comment drawing revision specification design decision 设计 评审 技术澄清 意见 图纸 版次 规范 设计决策",
        tools=("knowledge.search", "drawing.review"),
        actions=(_action("Log the RFI or comment, route it to the designer of record and record the design decision with its drawing revision", "登记技术澄清或评审意见，转交设计责任方，并连同图纸版次记录设计决策", "Design Manager", "设计经理"),),
        gap=bi("Which RFI or design comment, and which drawing number and revision, does this concern?", "涉及哪一份技术澄清或评审意见，对应哪个图号与版次？"),
    ),
    "drawing_qto": dict(
        focus=bi("drawing review and quantity takeoff", "图纸会审与工程量计算"),
        terms="drawing revision title block dimension chain level schedule room quantity takeoff bill of quantities 图纸 版次 图签 尺寸 标高 明细表 房间 工程量",
        tools=("drawing.review", "drawing.takeoff", "knowledge.search"),
        actions=(
            _action("Engineer confirms each flagged drawing issue and re-issues the drawing where needed before any quantity is used", "工程师逐项确认图纸会审问题，必要时重新出图，之后方可使用工程量", "Lead Engineer", "主任工程师"),
            _action("Quantity surveyor checks each blocked takeoff line against confirmed inputs before tender use", "造价工程师在招标使用前，对阻塞的工程量行逐项核对已确认输入", "Quantity Surveyor", "造价工程师"),
        ),
        gap=bi("Which drawing number and revision does this request refer to, and has that drawing been uploaded?", "该请求涉及哪个图号与版次？该图纸是否已上传？"),
    ),
    "corrective_action": dict(
        focus=bi("corrective-action closure", "整改闭环"),
        terms="corrective action ncr sir safety ncr rectification requirement evidence reinspection recurrence overdue 整改 不符合项 安全 复检 复发 超期 证据",
        tools=("rectification.gaps", "knowledge.search"),
        actions=(
            _action("Compare the after-photos and descriptions with each requirement item and return any gap to the responsible party", "逐条对照整改后照片与说明，将缺口退回责任方", "QA/QC Manager", "质量经理"),
            _action("Check the NCR, SIR or safety NCR history for recurrence before any closure is proposed", "提出关闭前，核对 NCR、SIR 或安全 NCR 历史以检查复发", "QA/QC Manager", "质量经理"),
        ),
        gap=bi("Which corrective-action task (NCR, SIR or safety NCR number) and which requirement text does this refer to?", "涉及哪个整改任务（NCR、SIR 或安全 NCR 编号）及哪一条整改要求？"),
    ),
    "environment_stakeholder": dict(
        focus=bi("environmental permits, nuisance and stakeholder correspondence", "环境许可、扰民与利益相关方函件"),
        terms="environment environmental permit eia dust noise vibration drainage discharge effluent community complaint government letter notice 环境 许可 环评 粉尘 噪声 排水 排放 社区 投诉 政府 函件",
        tools=("knowledge.search", "permit.gates", "environment.facts"),
        actions=(
            _action("Log the complaint or letter, reply within its deadline citing the permit condition it relies on, and escalate to the environment manager", "登记投诉或函件，在时限内引用相关许可条件答复，并升级至环境经理", "Environment Manager", "环境经理"),
            _action("Check dust, noise and drainage monitoring records against the permit limits before replying", "答复前将粉尘、噪声、排水监测记录与许可限值逐项核对", "Environment Manager", "环境经理"),
        ),
        gap=bi("Which permit condition, monitoring record or complaint reference applies, and what is the response deadline?", "适用哪一条许可条件、监测记录或投诉编号？答复时限是什么时候？"),
        country=dict(
            MY="Environmental Quality Act 1974 EIA order DOE noise guideline effluent",
            ID="UU 32/2009 PPLH AMDAL PP 22/2021 baku mutu limbah",
            SA="environment law permit MEWA emissions",
            AE="Federal Law 24 1999 environment permit EIAD",
        ),
    ),
    "planning": dict(focus=bi("schedule and response plan", "进度与响应计划"), terms="schedule critical path delay recovery programme 进度 关键路径 延误 恢复 计划", tools=("schedule.impact", "project.status")),
    "localization": dict(focus=bi("bilingual terminology", "双语术语"), terms="", tools=("terminology.lock",)),
    "verification": dict(focus=bi("evidence verification", "证据核验"), terms="", tools=("evidence.verify",)),
}


def _build() -> dict[str, AgentCard]:
    cards = {}
    for agent in AGENTS:
        spec = SPECS.get(agent["id"])
        if spec is None:
            continue
        cards[agent["id"]] = AgentCard(
            id=agent["id"], name=agent["name"], group=agent["group"], role=agent["role"],
            risk_level=agent["risk_level"], focus=spec["focus"], focus_terms=spec["terms"],
            tools=spec["tools"], actions=spec.get("actions", ()), gap_question=spec.get("gap"),
            country_terms=spec.get("country", {}),
        )
    return cards


CARDS: dict[str, AgentCard] = _build()
SPECIALIST_IDS: tuple[str, ...] = tuple(card_id for card_id in CARDS if card_id not in GOVERNANCE_AGENTS)
