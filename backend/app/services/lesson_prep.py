"""集体备课领域服务：备课记录登记、签阅、存档，含跨模块触发同行评议。

签阅受理结果会同步为同行评议待办（评议邀请）：
- 有可派同行时自动分派，邀请进入“待接手”；
- 缺少可派同行时邀请停留在“待派评”，明确显示卡在哪一步；
- 撤销签阅会暂停未接手的邀请（“待确认”），重新签阅后恢复；
- 签阅/撤销全程留痕，原签阅记录可追溯。
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from app.services.base import BaseModuleService
from app.store import store


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class LessonPrepService(BaseModuleService):
    MODULE = "lesson_prep"
    ENTITY = "备课记录"
    OPERATION_TERM = "签阅记录"
    LIST_FIELDS = ["备课章节", "主备教师", "参与教师", "备课日期", "研讨要点", "教学资源", "课后反思", "备注说明"]
    REQUIRED_FIELDS = ["备课章节", "主备教师", "参与教师"]
    STATUS_ORDER = ["草稿", "待签阅", "已签阅", "已存档"]
    ACTION_RULES = {"签阅记录": "已签阅", "补充意见": "草稿", "存档记录": "已存档", "撤销签阅": "待签阅"}
    NEGATIVE_ACTIONS = []

    def run_action(self, entry_id: int, action: str, remark: str | None = None) -> tuple[dict[str, Any] | None, str]:
        """执行动作，含跨模块联动：签阅后同步同行评议待办，撤销签阅会暂停未接手的邀请。"""
        entry = self.get_entry(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        # 签阅记录的幂等保护
        if action == "签阅记录":
            if entry.get("status") == "已签阅":
                return None, f"{self.ENTITY} {entry_id} 已是已签阅状态，无需重复签阅"
            if entry.get("status") == "已存档":
                return None, f"{self.ENTITY} {entry_id} 已存档，不可再签阅"

        # 撤销签阅：仅已签阅的记录可撤销，原签阅记录留痕可追溯
        if action == "撤销签阅":
            if entry.get("status") != "已签阅":
                return None, f"{self.ENTITY} {entry_id} 当前状态为'{entry.get('status')}'，仅已签阅记录可撤销签阅"

        result_entry, message = super().run_action(entry_id, action, remark=remark)
        if result_entry is None:
            return result_entry, message

        if action == "签阅记录":
            self._record_sign_history(entry, "签阅记录", remark)
            message = self._sync_peer_review_after_sign(entry, message)
        elif action == "撤销签阅":
            self._record_sign_history(entry, "撤销签阅", remark)
            message = self._suspend_peer_review_invitations(entry, message)

        return result_entry, message

    def _record_sign_history(self, entry: dict[str, Any], action: str, remark: str | None) -> None:
        """签阅与撤销都留痕：即使撤销，原签阅记录依旧可追溯。"""
        history = entry.setdefault("签阅历史", [])
        operator = f"（操作人：{remark}）" if remark else ""
        history.append(f"{_now()} {action}{operator}")
        if action == "签阅记录" and remark:
            entry["签阅人"] = remark

    def _linked_reviews(self, prep_id: int) -> list[dict[str, Any]]:
        """找到本备课签阅生成的所有评议邀请（按评议来源，兼容旧的评议意见标记）。"""
        marker = f"lesson_prep:{prep_id}"
        return [
            row for row in store.rows("peer_review")
            if str(row.get("评议来源", "") or "") == marker
            or marker in str(row.get("评议意见", ""))
        ]

    def _sync_peer_review_after_sign(self, entry: dict[str, Any], message: str) -> str:
        """签阅受理后：先恢复被撤销中断的邀请，再按需新建邀请（幂等）。"""
        prep_id = int(entry.get("id", 0))
        resumed = 0
        for row in self._linked_reviews(prep_id):
            if row.get("status") == "待确认":
                row["status"] = row.get("中断前状态") or "待派评"
                row["中断前状态"] = ""
                resumed += 1
        if resumed:
            return f"{message}，已恢复{resumed}份中断的评议邀请"

        created = self._maybe_create_peer_review(entry)
        if created is not None:
            return f"{message}，评议邀请已同步到同行评议待办（{created['status']}）"
        return message

    def _suspend_peer_review_invitations(self, entry: dict[str, Any], message: str) -> str:
        """撤销签阅时暂停未接手的邀请；已汇总/已公示的评议保持原填写人及签阅出处。"""
        prep_id = int(entry.get("id", 0))
        suspended = 0
        for row in self._linked_reviews(prep_id):
            if row.get("status") in ("待派评", "待接手"):
                row["中断前状态"] = row["status"]
                row["status"] = "待确认"
                row["pending"] = True
                suspended += 1
        if suspended:
            return f"{message}，{suspended}份未接手的评议邀请已暂停，待签阅人确认"
        return message

    def _maybe_create_peer_review(self, entry: dict[str, Any]) -> dict[str, Any] | None:
        """根据备课课后反思创建同行评议邀请；缺少可派同行时邀请停留在待派评。"""
        reflection = str(entry.get("课后反思", "") or "")
        if not reflection or ("改进" not in reflection and "评议" not in reflection):
            return None

        prep_id = int(entry.get("id", 0))
        if self._linked_reviews(prep_id):
            return None  # 幂等：同一份备课只生成一份评议邀请

        teacher = str(entry.get("主备教师", "") or "")
        candidates = self._review_candidates(entry)
        reviewer = candidates[0] if candidates else ""
        review_rows = store.rows("peer_review")
        new_id = max((int(r.get("id", 0)) for r in review_rows), default=0) + 1
        row = {
            "id": new_id,
            "被评教师": teacher,
            "评议维度": "备课教学质量",
            "得分": "",
            "评议意见": f"由备课记录 #{prep_id} 课后反思触发 [lesson_prep:{prep_id}]",
            "评议人员": reviewer,
            "评议日期": "",
            "是否匿名": "否",
            "备注说明": (
                "备课签阅后自动生成评议邀请"
                if reviewer
                else "备课签阅后自动生成评议邀请：暂无合适评议人，停留在待派评"
            ),
            "status": "待接手" if reviewer else "待派评",
            "pending": True,
            "abnormal": False,
            "评议来源": f"lesson_prep:{prep_id}",
            "派评次数": 1 if reviewer else 0,
            "派评方式": "自动分派" if reviewer else "",
            "中断前状态": "",
            "接手时间": "",
        }
        review_rows.append(row)
        return row

    @staticmethod
    def _review_candidates(entry: dict[str, Any]) -> list[str]:
        """从参与教师中挑出可派同行（排除主备教师本人）。"""
        teacher = str(entry.get("主备教师", "") or "").strip()
        raw = str(entry.get("参与教师", "") or "")
        names = [name.strip() for name in re.split(r"[、,，;；/\s]+", raw) if name.strip()]
        return [name for name in names if name and name != teacher]
