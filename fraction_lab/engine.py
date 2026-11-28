"""纯领域逻辑：模板、有限卡片、推导判定与失效级联。

状态机：
    empty     空未填
    filled    已填卡片但未确认，不能作为前提
    confirmed 已显式确认，且当前由某模板 + 已确认先修空（或基础模板）支持，可作为前提
    review    原确认失去全部支持，原答案仍展示但不能作为前提，须重新请求确认
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


class EngineError(ValueError):
    """领域规则冲突，由 API 层映射为 409。"""


# --------------------------------------------------------------------------- #
# 题单结构
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Template:
    id: str
    allowed_value: str
    # 先修空：{blank_id: 该空必须已确认且取值属于允许集合}
    requires: dict[str, frozenset[str]] = field(default_factory=dict)

    @property
    def is_base(self) -> bool:
        """不含先修空的模板可作为推导起点。"""
        return not self.requires


@dataclass(frozen=True)
class Blank:
    id: str
    label: str
    cards: frozenset[str]
    required: bool
    templates: tuple[Template, ...]


@dataclass(frozen=True)
class Schema:
    worksheet_id: str
    title: str
    blanks: dict[str, Blank]

    def template(self, template_id: str) -> Template:
        for blank in self.blanks.values():
            for tpl in blank.templates:
                if tpl.id == template_id:
                    return tpl
        raise EngineError(f"未知模板: {template_id}")

    def templates_for(self, blank_id: str) -> tuple[Template, ...]:
        return self.blanks[blank_id].templates


def build_schema(worksheet_id: str, title: str, payload: dict) -> Schema:
    """把教师提交的 JSON 题单定义构造成不可变 Schema，并做完整性校验。"""
    blanks: dict[str, Blank] = {}
    blank_ids: set[str] = set()
    for b in payload.get("blanks", []):
        bid = b["id"]
        if bid in blank_ids:
            raise EngineError(f"空标识重复: {bid}")
        blank_ids.add(bid)

    for b in payload.get("blanks", []):
        bid = b["id"]
        cards = frozenset(b["cards"])
        if not cards:
            raise EngineError(f"空 {bid} 的可填卡片集合不能为空")
        tpls: list[Template] = []
        tpl_ids: set[str] = set()
        for t in b.get("templates", []):
            tid = t["id"]
            if tid in tpl_ids:
                raise EngineError(f"模板标识重复: {tid}")
            tpl_ids.add(tid)
            value = t["allowed_value"]
            if value not in cards:
                raise EngineError(
                    f"模板 {tid} 的允许值 {value!r} 不在空 {bid} 的卡片集合内"
                )
            requires: dict[str, frozenset[str]] = {}
            for req in t.get("requires", []):
                rid = req["blank_id"]
                if rid not in blank_ids:
                    raise EngineError(f"模板 {tid} 引用了不存在的先修空 {rid}")
                allowed = frozenset(req["allowed_values"])
                if not allowed:
                    raise EngineError(f"模板 {tid} 对先修空 {rid} 的允许集合为空")
                requires[rid] = allowed
            tpls.append(Template(id=tid, allowed_value=value, requires=requires))
        if not tpls:
            raise EngineError(f"空 {bid} 至少需要一个证明模板")
        blanks[bid] = Blank(
            id=bid,
            label=b.get("label", bid),
            cards=cards,
            required=bool(b.get("required", False)),
            templates=tuple(tpls),
        )

    if not blanks:
        raise EngineError("题单至少要定义一个空")
    return Schema(worksheet_id=worksheet_id, title=title, blanks=blanks)


# --------------------------------------------------------------------------- #
# 条目（方法内每个空的当前状态）
# --------------------------------------------------------------------------- #
@dataclass
class Entry:
    blank_id: str
    value: Optional[str]
    state: str  # empty | filled | confirmed | review
    confirmed_template_id: Optional[str] = None
    confirmed_at: Optional[str] = None
    updated_at: Optional[str] = None
    id: Optional[str] = None

    @property
    def usable_as_premise(self) -> bool:
        """只有当前已确认的空才能作为下一步证明的前提。"""
        return self.state == "confirmed"


def check_card(schema: Schema, blank_id: str, card: str) -> None:
    blank = schema.blanks[blank_id]
    if card not in blank.cards:
        raise EngineError(
            f"卡片 {card!r} 不在空 {blank_id} 的允许集合 {sorted(blank.cards)} 内"
        )


def matching_templates(
    schema: Schema, blank_id: str, entries: dict[str, Entry]
) -> list[Template]:
    """返回当前已确认先修空（或基础模板）支持的全部模板。

    待复查/已填未确认的空不能满足先修条件。
    """
    result: list[Template] = []
    for tpl in schema.templates_for(blank_id):
        ok = True
        for req_blank, allowed in tpl.requires.items():
            premise = entries.get(req_blank)
            if premise is None or not premise.usable_as_premise:
                ok = False
                break
            if premise.value not in allowed:
                ok = False
                break
        if ok:
            result.append(tpl)
    return result


def is_supported(schema: Schema, blank_id: str, entries: dict[str, Entry]) -> bool:
    return bool(matching_templates(schema, blank_id, entries))


def resolve_grounded(
    schema: Schema,
    target_ids: list[str],
    entries: dict[str, Entry],
) -> dict[str, Template]:
    """判断目标空组能否整体得到有根推导，返回每个空实际采用的模板。

    规则：
    - 组内空可相互引用，但单凭循环不能自证；
    - 采用哪些模板及推出次序由系统判定（不动点求解）；
    - 每个目标空最终必须能追溯到组外已确认空或基础模板。
    """
    targets = set(target_ids)
    unknown = targets - set(schema.blanks)
    if unknown:
        raise EngineError(f"未知空: {sorted(unknown)}")
    if len(target_ids) != len(targets):
        raise EngineError("确认请求中存在重复空")
    if not target_ids:
        raise EngineError("确认请求不能为空组")

    chosen: dict[str, Template] = {}
    # 已成立 = 组外当前已确认空，加上组内本轮已推出的空。
    grounded_external = {
        bid: e
        for bid, e in entries.items()
        if bid not in targets and e.usable_as_premise
    }

    def build_view() -> dict[str, Entry]:
        # 只让“当前可作前提”的空进入视图：组外已确认空 + 组内已推出空。
        # 组内尚未落地的空（filled/review/empty）一律不能充当前提，
        # 因此不会让循环引用被误判为成立。
        view: dict[str, Entry] = {bid: e for bid, e in grounded_external.items()}
        for gid, tpl in chosen.items():
            view[gid] = Entry(
                blank_id=gid,
                value=tpl.allowed_value,
                state="confirmed",
            )
        return view

    def supported_now(blank_id: str) -> list[Template]:
        view = build_view()
        out: list[Template] = []
        for tpl in matching_templates(schema, blank_id, view):
            if entries[blank_id].value == tpl.allowed_value:
                out.append(tpl)
        return out

    while len(chosen) < len(targets):
        progressed = False
        # 稳定次序，保证推出次序确定。
        for bid in sorted(targets - set(chosen)):
            entry = entries.get(bid)
            if entry is None or entry.value is None:
                raise EngineError(f"空 {bid} 尚未填写卡片，不能确认")
            tpls = supported_now(bid)
            if tpls:
                chosen[bid] = tpls[0]
                progressed = True
        if not progressed:
            # 剩余目标空无法在当前已成立集合上推出：循环自证或缺少有根前提。
            unresolved = sorted(targets - set(chosen))
            raise EngineError(
                "存在无法获得有根推导的空（可能为循环自证或缺少已确认前提）: "
                + ", ".join(unresolved)
            )
    return chosen


def cascade_review(
    schema: Schema, entries: dict[str, Entry]
) -> list[str]:
    """前提变化后把失去全部支持的已确认空级联转为待复查。

    - 原答案保留（value 不动），仅状态转 review 并清除已确认模板；
    - review 空不能再作为前提，因此其下游会继续失效；
    - 若仍有另一套模板被当前已确认空支持，则保留确认状态。
    返回被转待复查的空标识列表（按稳定次序）。
    """
    changed: list[str] = []
    while True:
        progressed = False
        for bid in sorted(entries):
            entry = entries[bid]
            if entry.state != "confirmed":
                continue
            if not is_supported(schema, bid, entries):
                entry.state = "review"
                entry.confirmed_template_id = None
                entry.confirmed_at = None
                changed.append(bid)
                progressed = True
        if not progressed:
            return changed


def required_missing(schema: Schema, entries: dict[str, Entry]) -> list[str]:
    return sorted(
        bid
        for bid, blank in schema.blanks.items()
        if blank.required and entries[bid].state != "confirmed"
    )
