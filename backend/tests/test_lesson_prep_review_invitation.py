"""备课签阅→评议邀请链路测试：派评、接手、撤销冲突、中断恢复与可追溯。"""
from app.services.lesson_prep import LessonPrepService
from app.services.peer_review import PeerReviewService
from app.store import store


def clear_all():
    for name in store.module_names():
        store.rows(name).clear()


def make_prep(prep_svc, **overrides):
    values = {
        "备课章节": "L-46 图结构遍历",
        "主备教师": "杨老师",
        "参与教师": "杨老师",
        "课后反思": "本次备课需要改进教学主线设计，建议进行同行评议",
    }
    values.update(overrides)
    prep, missing = prep_svc.create_entry(values)
    assert not missing
    return prep


def linked_review(prep_id):
    rows = [
        row for row in store.rows("peer_review")
        if str(row.get("评议来源", "")) == f"lesson_prep:{prep_id}"
    ]
    assert len(rows) == 1
    return rows[0]


class TestLessonPrepReviewInvitation:
    """签阅受理结果同步到同行评议待办，缺少可派同行时显示停在哪一步。"""

    def setup_method(self):
        clear_all()
        self.prep_svc = LessonPrepService()
        self.review_svc = PeerReviewService()

    def test_sign_without_candidate_leaves_invitation_at_dispatch_step(self):
        prep = make_prep(self.prep_svc)  # 参与教师只有主备本人 → 暂无可派同行
        _, message = self.prep_svc.run_action(prep["id"], "签阅记录")
        assert "评议邀请已同步" in message

        invite = linked_review(prep["id"])
        assert invite["status"] == "待派评", "缺少可派同行的邀请应停在待派评"
        assert invite["评议人员"] == ""
        assert invite["派评次数"] == 0
        # 不再出现评议人员为空的待汇总记录
        assert not (invite["status"] == "待汇总" and not invite["评议人员"])

    def test_sign_with_candidates_auto_dispatches_first_peer(self):
        prep = make_prep(self.prep_svc, 参与教师="杨老师、李老师、王老师")
        self.prep_svc.run_action(prep["id"], "签阅记录")
        invite = linked_review(prep["id"])
        assert invite["status"] == "待接手"
        assert invite["评议人员"] == "李老师"
        assert invite["派评次数"] == 1
        assert invite["派评方式"] == "自动分派"

    def test_unaccepted_invitation_cannot_be_summarized(self):
        prep = make_prep(self.prep_svc)
        self.prep_svc.run_action(prep["id"], "签阅记录")
        invite = linked_review(prep["id"])
        result, message = self.review_svc.run_action(invite["id"], "汇总评议")
        assert result is None
        assert "未接手的事项不能汇总" in message
        assert invite["status"] == "待派评"

    def test_director_assigns_external_peer_once(self):
        prep = make_prep(self.prep_svc)
        self.prep_svc.run_action(prep["id"], "签阅记录")
        invite = linked_review(prep["id"])

        result, message = self.review_svc.run_action(invite["id"], "指派评议人", remark="外课程组张老师")
        assert result is not None
        assert invite["status"] == "待接手"
        assert invite["评议人员"] == "外课程组张老师"
        assert invite["派评方式"] == "主任指派"

        # 同一份邀请只能分派一次
        result2, message2 = self.review_svc.run_action(invite["id"], "指派评议人", remark="别人")
        assert result2 is None
        assert "只能分派一次" in message2
        assert invite["评议人员"] == "外课程组张老师"

    def test_assign_requires_reviewer_name(self):
        prep = make_prep(self.prep_svc)
        self.prep_svc.run_action(prep["id"], "签阅记录")
        invite = linked_review(prep["id"])
        result, message = self.review_svc.run_action(invite["id"], "指派评议人")
        assert result is None
        assert "评议人姓名" in message


class TestSignoffRevocationConflict:
    """L-46 场景：主任补进外课程组同行，原签阅人同时发起撤销，两边冲突后的处理。"""

    def setup_method(self):
        clear_all()
        self.prep_svc = LessonPrepService()
        self.review_svc = PeerReviewService()
        self.prep = make_prep(self.prep_svc)
        self.prep_svc.run_action(self.prep["id"], "签阅记录", remark="签阅人老李")
        self.invite = linked_review(self.prep["id"])
        # 主任补进一名外课程组的同行
        self.review_svc.run_action(self.invite["id"], "指派评议人", remark="外课程组张老师")
        # 原签阅人发起撤销
        _, self.revoke_message = self.prep_svc.run_action(self.prep["id"], "撤销签阅", remark="签阅人老李")

    def test_revocation_suspends_pending_invitation(self):
        assert self.prep["status"] == "待签阅"
        assert self.invite["status"] == "待确认"
        assert self.invite["中断前状态"] == "待接手"
        assert "待签阅人确认" in self.revoke_message

    def test_original_signoff_remains_traceable(self):
        history = self.prep.get("签阅历史", [])
        assert any("签阅记录" in item for item in history), "原签阅记录必须可追溯"
        assert any("撤销签阅" in item for item in history)
        assert self.prep.get("签阅人") == "签阅人老李"

    def test_assignee_told_to_wait_for_signer_confirmation(self):
        result, message = self.review_svc.run_action(self.invite["id"], "接手评议")
        assert result is None
        assert "待签阅人确认" in message
        assert self.invite["status"] == "待确认"

    def test_suspended_invitation_cannot_be_summarized_or_redispatched(self):
        result, message = self.review_svc.run_action(self.invite["id"], "汇总评议")
        assert result is None
        assert "未接手的事项不能汇总" in message
        result2, message2 = self.review_svc.run_action(self.invite["id"], "指派评议人", remark="别人")
        assert result2 is None
        assert "待签阅人确认" in message2

    def test_resume_after_resign_keeps_single_dispatch(self):
        # 签阅人重新确认 → 邀请恢复到中断前的待接手
        _, message = self.prep_svc.run_action(self.prep["id"], "签阅记录", remark="签阅人老李")
        assert "已恢复" in message
        assert self.invite["status"] == "待接手"
        assert self.invite["评议人员"] == "外课程组张老师"

        # 中断恢复后依旧只能分派一次，不可换人或重复派
        result, msg = self.review_svc.run_action(self.invite["id"], "指派评议人", remark="别人")
        assert result is None
        assert "只能分派一次" in msg

        # 接任人现在可以获得资格并接手，随后正常汇总
        accepted, _ = self.review_svc.run_action(self.invite["id"], "接手评议")
        assert accepted is not None
        assert self.invite["status"] == "待汇总"
        summarized, _ = self.review_svc.run_action(self.invite["id"], "汇总评议")
        assert summarized is not None
        assert self.invite["status"] == "已汇总"
        assert self.invite["评议人员"] == "外课程组张老师"
        assert self.invite["评议来源"] == f"lesson_prep:{self.prep['id']}"

    def test_completed_review_keeps_filler_and_source_after_revocation(self):
        # 先恢复并完成评议
        self.prep_svc.run_action(self.prep["id"], "签阅记录")
        self.review_svc.run_action(self.invite["id"], "接手评议")
        self.review_svc.run_action(self.invite["id"], "汇总评议")
        assert self.invite["status"] == "已汇总"

        # 再次撤销签阅：已完成的评议保持原填写人及签阅出处
        self.prep_svc.run_action(self.prep["id"], "撤销签阅")
        assert self.invite["status"] == "已汇总"
        assert self.invite["评议人员"] == "外课程组张老师"
        assert self.invite["评议来源"] == f"lesson_prep:{self.prep['id']}"

    def test_revoke_is_idempotent(self):
        result, message = self.prep_svc.run_action(self.prep["id"], "撤销签阅")
        assert result is None
        assert "仅已签阅记录可撤销签阅" in message


class TestInvitationAcceptanceFlow:
    """接手→汇总的主流程，以及汇总时的接手人检查。"""

    def setup_method(self):
        clear_all()
        self.prep_svc = LessonPrepService()
        self.review_svc = PeerReviewService()

    def test_accept_then_summarize(self):
        prep = make_prep(self.prep_svc, 参与教师="杨老师、李老师")
        self.prep_svc.run_action(prep["id"], "签阅记录")
        invite = linked_review(prep["id"])

        accepted, _ = self.review_svc.run_action(invite["id"], "接手评议")
        assert accepted is not None
        assert invite["status"] == "待汇总"
        assert invite["接手时间"]

        summarized, _ = self.review_svc.run_action(invite["id"], "汇总评议")
        assert summarized is not None
        assert invite["status"] == "已汇总"

    def test_summary_requires_actual_assignee(self):
        prep = make_prep(self.prep_svc, 参与教师="杨老师、李老师")
        self.prep_svc.run_action(prep["id"], "签阅记录")
        invite = linked_review(prep["id"])
        # 人为清掉接手人：汇总必须拦截
        self.review_svc.run_action(invite["id"], "接手评议")
        invite["评议人员"] = ""
        result, message = self.review_svc.run_action(invite["id"], "汇总评议")
        assert result is None
        assert "没有接手人" in message

    def test_invitation_cannot_be_returned_via_generic_action(self):
        prep = make_prep(self.prep_svc, 参与教师="杨老师、李老师")
        self.prep_svc.run_action(prep["id"], "签阅记录")
        invite = linked_review(prep["id"])
        result, message = self.review_svc.run_action(invite["id"], "退回评议")
        assert result is None
        assert "不支持退回评议" in message

    def test_manual_review_still_summarizes_from_draft(self):
        review, _ = self.review_svc.create_entry({
            "被评教师": "孙老师",
            "评议维度": "教学质量",
            "得分": "70",
            "评议意见": "教学方法需要改进，建议增加互动环节",
        })
        result, _ = self.review_svc.run_action(review["id"], "汇总评议")
        assert result is not None
        assert result["status"] == "已汇总"
