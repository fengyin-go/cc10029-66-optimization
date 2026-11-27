"""同行评议领域服务：评议登记、汇总、公示，含备课评议邀请的派评、接手与中断恢复。

备课签阅生成的评议邀请走专门的生命周期：
  待派评 →（指派评议人）→ 待接手 →（接手评议）→ 待汇总 →（汇总评议）→ 已汇总 → 已公示
                ↑__________ 签阅被撤销时邀请暂停为“待确认”，签阅人重新确认后恢复 __________↑

约束：
- 缺少可派同行的邀请停留在“待派评”，明确显示停在哪一步；
- 汇总评议前必须确认邀请有真实接手人，未接手的事项不能冒充正式汇总；
- 同一份邀请只能分派一次，中断恢复后也不例外；
- 已汇总/已公示的评议保持原填写人及签阅出处，不随签阅撤销改动。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class PeerReviewService(BaseModuleService):
    MODULE = "peer_review"
    ENTITY = "评议表"
    OPERATION_TERM = "汇总评议"
    LIST_FIELDS = ["被评教师", "评议维度", "得分", "评议意见", "评议人员", "评议日期", "是否匿名", "备注说明"]
    REQUIRED_FIELDS = ["被评教师", "评议维度", "得分"]
    STATUS_ORDER = ["草稿", "待派评", "待接手", "待确认", "待汇总", "已汇总", "已公示"]
    ACTION_RULES = {
        "汇总评议": "已汇总",
        "退回评议": "草稿",
        "公示结果": "已公示",
        "指派评议人": "待接手",
        "接手评议": "待汇总",
    }
    NEGATIVE_ACTIONS = []

    def run_action(self, entry_id: int, action: str, remark: str | None = None) -> tuple[dict[str, Any] | None, str]:
        """执行动作，含跨模块联动：汇总评议可关联学期目标。"""
        entry = self.get_entry(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        # 邀请专属动作：派评与接手
        if action == "指派评议人":
            return self._assign_reviewer(entry, remark)
        if action == "接手评议":
            return self._accept_invitation(entry)

        # 汇总评议的状态约束
        if action == "汇总评议":
            blocked = self._summary_block_reason(entry)
            if blocked:
                return None, blocked

        # 公示结果：必须先汇总
        if action == "公示结果":
            if entry.get("status") != "已汇总":
                return None, f"{self.ENTITY} {entry_id} 必须先汇总评议，才能公示"

        # 退回评议：备课签阅生成的邀请不走退回，避免绕过邀请生命周期
        if action == "退回评议" and self._is_invitation(entry):
            return None, f"{self.ENTITY} {entry_id} 是备课签阅生成的评议邀请，不支持退回评议"

        result_entry, message = super().run_action(entry_id, action, remark=remark)

        # 评议汇总后，检查是否需要触发教学反馈
        if result_entry and action == "汇总评议":
            teacher = entry.get("被评教师", "")
            dimension = entry.get("评议维度", "")
            opinion = entry.get("评议意见", "")
            # 如果评议意见含有"改进"关键词，自动生成教学反馈
            if opinion and ("改进" in str(opinion) or "不足" in str(opinion)):
                self._maybe_create_feedback(teacher, dimension, opinion, entry_id)

        return result_entry, message

    @staticmethod
    def _is_invitation(entry: dict[str, Any]) -> bool:
        """是否备课签阅生成的评议邀请（有签阅出处）。"""
        return bool(str(entry.get("评议来源", "") or "").strip())

    def _summary_block_reason(self, entry: dict[str, Any]) -> str | None:
        """汇总前的检查：邀请必须已被真实接手，未接手的事项不能冒充正式汇总。"""
        entry_id = entry.get("id")
        status = entry.get("status")
        if self._is_invitation(entry):
            hints = {
                "待派评": "还没有分派评议人",
                "待接手": "评议人尚未接手",
                "待确认": "的签阅已撤销，待签阅人确认",
            }
            if status in hints:
                return f"{self.ENTITY} {entry_id} 的评议邀请{hints[status]}，未接手的事项不能汇总"
            if status != "待汇总":
                return f"{self.ENTITY} {entry_id} 当前状态为'{status}'，不可汇总"
            if not str(entry.get("评议人员", "") or "").strip():
                return f"{self.ENTITY} {entry_id} 的评议邀请没有接手人，不能汇总"
            return None
        if status not in ("待汇总", "草稿"):
            return f"{self.ENTITY} {entry_id} 当前状态为'{status}'，不可汇总"
        return None

    def _assign_reviewer(self, entry: dict[str, Any], remark: str | None) -> tuple[dict[str, Any] | None, str]:
        """主任指派评议人（可补进外课程组同行）；同一份邀请只能分派一次。"""
        entry_id = int(entry.get("id", 0))
        if not self._is_invitation(entry):
            return None, f"{self.ENTITY} {entry_id} 不是备课签阅生成的评议邀请，无需指派评议人"
        status = entry.get("status")
        if status == "待确认":
            return None, f"{self.ENTITY} {entry_id} 的签阅已撤销，待签阅人确认后再分派"
        if status != "待派评" or int(entry.get("派评次数", 0) or 0) >= 1:
            return None, f"{self.ENTITY} {entry_id} 已分派过评议人，同一份邀请中断后恢复也只能分派一次"
        reviewer = (remark or "").strip()
        if not reviewer:
            return None, "指派评议人需要在 remark 中提供评议人姓名"

        result_entry, _ = super().run_action(entry_id, "指派评议人", remark=remark)
        if result_entry is None:
            return None, f"{self.ENTITY} {entry_id} 指派评议人失败"
        entry["评议人员"] = reviewer
        entry["派评次数"] = 1
        entry["派评方式"] = "主任指派"
        note = f"主任指派评议人：{reviewer}"
        existing_note = str(entry.get("备注说明", "") or "")
        entry["备注说明"] = f"{existing_note}；{note}" if existing_note else note
        return result_entry, f"{self.ENTITY}已指派评议人：{reviewer}，等待本人接手"

    def _accept_invitation(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        """接任人确认接手；签阅被撤销的邀请要等签阅人确认后才能接。"""
        entry_id = int(entry.get("id", 0))
        if not self._is_invitation(entry):
            return None, f"{self.ENTITY} {entry_id} 不是评议邀请，无需接手"
        status = entry.get("status")
        if status == "待确认":
            return None, f"{self.ENTITY} {entry_id} 的评议资格待签阅人确认，确认后再接手"
        if status == "待派评":
            return None, f"{self.ENTITY} {entry_id} 还没有分派评议人，不能接手"
        if status != "待接手":
            return None, f"{self.ENTITY} {entry_id} 当前状态为'{status}'，不可接手"
        if not str(entry.get("评议人员", "") or "").strip():
            return None, f"{self.ENTITY} {entry_id} 缺少评议人员，不能接手"

        result_entry, message = super().run_action(entry_id, "接手评议")
        if result_entry is not None:
            entry["接手时间"] = datetime.now().isoformat(timespec="seconds")
        return result_entry, message

    def _maybe_create_feedback(self, teacher: str, dimension: str, opinion: str, review_id: int) -> None:
        """根据评议结果创建教学反馈：如果评议指出不足，生成反馈单。"""
        feedback_rows = store.rows("feedback")
        # 检查是否已有相同内容的反馈（幂等保护）
        for row in feedback_rows:
            existing_source = str(row.get("反馈来源", ""))
            if existing_source == f"peer_review:{review_id}":
                return  # 已存在，不重复创建

        new_id = max((int(r.get("id", 0)) for r in feedback_rows), default=0) + 1
        feedback_rows.append({
            "id": new_id,
            "反馈对象": teacher,
            "反馈要点": f"同行评议中{dimension}维度反馈",
            "改进建议": opinion,
            "反馈来源": f"peer_review:{review_id}",
            "接收教师": teacher,
            "反馈日期": "",
            "处理期限": "",
            "备注说明": "由评议系统自动生成",
            "status": "待签收",
            "pending": True,
            "abnormal": False,
        })
