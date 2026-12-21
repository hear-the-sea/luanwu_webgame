"""
消息系统视图测试
"""

import pytest
from bs4 import BeautifulSoup
from django.contrib.messages import get_messages
from django.db import DatabaseError
from django.urls import reverse

from gameplay.models import ItemTemplate, Message


@pytest.mark.django_db
class TestMessageViews:
    """消息系统视图测试"""

    def test_messages_page(self, manor_with_user):
        """消息列表页面"""
        manor, client = manor_with_user
        response = client.get(reverse("gameplay:messages"))
        assert response.status_code == 200
        assert "message_list" in response.context

    def test_messages_page_get_does_not_run_message_cleanup(self, manor_with_user, monkeypatch):
        _manor, client = manor_with_user
        monkeypatch.setattr(
            "gameplay.services.utils.messages.cleanup_old_messages",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("GET triggered message cleanup")),
        )

        response = client.get(reverse("gameplay:messages"))

        assert response.status_code == 200

    def test_non_object_attachments_render_safely_in_list_and_detail(self, manor_with_user):
        manor, client = manor_with_user
        messages = [
            Message.objects.create(
                manor=manor,
                kind=Message.Kind.SYSTEM,
                title=f"非对象附件 {index}",
                attachments=attachments,
            )
            for index, attachments in enumerate((["legacy"], "legacy", 7))
        ]

        list_response = client.get(reverse("gameplay:messages"))

        assert list_response.status_code == 200
        for message in messages:
            assert message.title in list_response.content.decode("utf-8")
            detail_response = client.get(reverse("gameplay:view_message", kwargs={"pk": message.pk}))
            assert detail_response.status_code == 200
            assert "delete-message-form" in detail_response.content.decode("utf-8")

    def test_nested_non_object_attachment_buckets_render_as_no_attachment(self, manor_with_user):
        manor, client = manor_with_user
        messages = [
            Message.objects.create(
                manor=manor,
                kind=Message.Kind.REWARD,
                title=f"脏附件分组 {index}",
                attachments=attachments,
            )
            for index, attachments in enumerate(({"items": "legacy"}, {"resources": ["legacy"]}))
        ]

        list_response = client.get(reverse("gameplay:messages"))

        assert list_response.status_code == 200
        for message in messages:
            detail_response = client.get(reverse("gameplay:view_message", kwargs={"pk": message.pk}))
            assert detail_response.status_code == 200
            body = detail_response.content.decode("utf-8")
            assert "delete-message-form" in body
            assert "领取附件" not in body

    def test_message_list_uses_one_selection_for_read_and_delete_actions(self, manor_with_user):
        manor, client = manor_with_user
        protected = Message.objects.create(
            manor=manor,
            kind=Message.Kind.REWARD,
            title="待领取保护消息",
            attachments={"resources": {"silver": 10}},
        )
        claimed = Message.objects.create(
            manor=manor,
            kind=Message.Kind.REWARD,
            title="已领取可删除消息",
            attachments={"resources": {"silver": 10}},
            is_claimed=True,
        )
        plain = Message.objects.create(manor=manor, kind=Message.Kind.SYSTEM, title="普通可删除消息")

        list_response = client.get(reverse("gameplay:messages"))
        list_soup = BeautifulSoup(list_response.content.decode("utf-8"), "html.parser")

        headers = [header.get_text(" ", strip=True) for header in list_soup.select(".msg-table thead th")]
        assert headers == ["选择", "消息内容", "时间"]

        for message in (protected, claimed, plain):
            row = list_soup.find("a", {"data-message-id": str(message.pk)}).find_parent("tr")
            checkboxes = row.select('input.msg-select-checkbox[name="message_ids"][form="message-form"]')
            assert len(checkboxes) == 1
            assert checkboxes[0].has_attr("disabled") is False
            assert checkboxes[0].get("aria-label") == f"选择消息“{message.title}”"
            assert row.select_one(".msg-delete-checkbox") is None

        mark_button = list_soup.find("button", string="标记已读")
        delete_button = list_soup.find("button", string="删除所选")
        assert mark_button.get("form") == "message-form"
        assert mark_button.get("formaction") == reverse("gameplay:mark_messages_read")
        assert delete_button.get("form") == "message-form"
        assert delete_button.get("formaction") == reverse("gameplay:delete_messages")
        assert list_soup.find(id="delete-selected-messages-form") is None

        mark_response = client.post(
            reverse("gameplay:mark_messages_read"),
            {"message_ids": [protected.pk]},
        )

        assert mark_response.status_code == 302
        protected.refresh_from_db()
        assert protected.is_read is True

        detail_response = client.get(reverse("gameplay:view_message", kwargs={"pk": protected.pk}))
        detail_soup = BeautifulSoup(detail_response.content.decode("utf-8"), "html.parser")

        assert detail_soup.find(id="delete-message-form") is None
        assert "领取附件后可删除" in detail_response.content.decode("utf-8")

    def test_delete_messages_html_reports_exact_deleted_and_protected_counts(self, manor_with_user):
        manor, client = manor_with_user
        protected = Message.objects.create(
            manor=manor,
            kind=Message.Kind.REWARD,
            title="待领取保护消息",
            attachments={"resources": {"silver": 10}},
        )
        plain = Message.objects.create(manor=manor, kind=Message.Kind.SYSTEM, title="普通可删除消息")

        response = client.post(
            reverse("gameplay:delete_messages"),
            {"message_ids": [protected.pk, plain.pk]},
        )

        assert response.status_code == 302
        feedback = [str(message) for message in get_messages(response.wsgi_request)]
        assert feedback == ["已删除 1 条消息，1 条未领取附件消息已保留"]

    def test_delete_messages_json_returns_exact_deleted_and_protected_counts(self, manor_with_user):
        manor, client = manor_with_user
        protected = Message.objects.create(
            manor=manor,
            kind=Message.Kind.REWARD,
            title="待领取保护消息",
            attachments={"resources": {"silver": 10}},
        )
        claimed = Message.objects.create(
            manor=manor,
            kind=Message.Kind.REWARD,
            title="已领取可删除消息",
            attachments={"resources": {"silver": 10}},
            is_claimed=True,
        )
        plain = Message.objects.create(manor=manor, kind=Message.Kind.SYSTEM, title="普通可删除消息")

        response = client.post(
            reverse("gameplay:delete_messages"),
            {"message_ids": [protected.pk, claimed.pk, plain.pk]},
            HTTP_ACCEPT="application/json",
        )

        assert response.status_code == 200
        payload = response.json()
        assert payload["deleted_count"] == 2
        assert payload["protected_count"] == 1
        assert Message.objects.filter(pk=protected.pk).exists() is True

    def test_delete_all_messages_json_returns_exact_deleted_and_protected_counts(self, manor_with_user):
        manor, client = manor_with_user
        protected = Message.objects.create(
            manor=manor,
            kind=Message.Kind.REWARD,
            title="待领取保护消息",
            attachments={"resources": {"silver": 10}},
        )
        Message.objects.create(manor=manor, kind=Message.Kind.SYSTEM, title="普通可删除消息")

        response = client.post(reverse("gameplay:delete_all_messages"), HTTP_ACCEPT="application/json")

        assert response.status_code == 200
        payload = response.json()
        assert payload["deleted_count"] == 1
        assert payload["protected_count"] == 1
        assert Message.objects.filter(pk=protected.pk).exists() is True

    def test_messages_page_loads_external_page_script_without_inline_logic(self, manor_with_user):
        _manor, client = manor_with_user

        response = client.get(reverse("gameplay:messages"))

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert "js/messages-page.js" in body
        assert "function claimAttachment" not in body
        assert "onclick=" not in body

    def test_message_detail_page_loads_external_page_script_without_inline_logic(self, manor_with_user):
        manor, client = manor_with_user
        message = Message.objects.create(
            manor=manor,
            kind=Message.Kind.SYSTEM,
            title="详情页脚本测试",
            body="测试详情内容",
            attachments={},
        )

        response = client.get(reverse("gameplay:view_message", kwargs={"pk": message.pk}))

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert "css/message-detail.css" in body
        assert "js/message-detail-page.js" in body
        assert "delete-message-form" in body
        assert "<style>" not in body
        assert "document.getElementById('delete-message-form')" not in body
        assert "gameDialog.danger('确认删除这条消息吗？'" not in body

    def test_message_detail_get_does_not_mark_message_read(self, manor_with_user):
        manor, client = manor_with_user
        message = Message.objects.create(
            manor=manor,
            kind=Message.Kind.SYSTEM,
            title="GET 不应标记已读",
            body="测试详情内容",
            is_read=False,
        )

        response = client.get(reverse("gameplay:view_message", kwargs={"pk": message.pk}))

        assert response.status_code == 200
        message.refresh_from_db()
        assert message.is_read is False

    def test_mark_messages_read_json_marks_selected_and_returns_unread_count(self, manor_with_user):
        manor, client = manor_with_user
        selected = Message.objects.create(
            manor=manor,
            kind=Message.Kind.SYSTEM,
            title="AJAX 标记已读",
            body="测试详情内容",
            is_read=False,
        )
        Message.objects.create(
            manor=manor,
            kind=Message.Kind.SYSTEM,
            title="仍保持未读",
            body="测试详情内容",
            is_read=False,
        )

        response = client.post(
            reverse("gameplay:mark_messages_read"),
            {"message_ids": [selected.pk]},
            HTTP_ACCEPT="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )

        assert response.status_code == 200
        payload = response.json()
        assert payload["success"] is True
        assert payload["message_ids"] == [selected.pk]
        assert payload["unread_count"] == 1
        selected.refresh_from_db()
        assert selected.is_read is True

    def test_mark_all_read(self, manor_with_user):
        """标记全部已读"""
        manor, client = manor_with_user
        response = client.post(reverse("gameplay:mark_all_messages_read"))
        assert response.status_code == 302  # 重定向回消息列表

    def test_claim_attachment_handles_game_error(self, manor_with_user):
        """领取无附件消息时应优雅失败而不是500。"""
        manor, client = manor_with_user
        message = Message.objects.create(
            manor=manor,
            kind=Message.Kind.SYSTEM,
            title="无附件测试",
            attachments={},
        )

        response = client.post(reverse("gameplay:claim_attachment", kwargs={"pk": message.pk}))

        assert response.status_code == 302

    def test_claim_attachment_json_success(self, manor_with_user):
        """JSON 请求领取附件成功返回结构化结果。"""
        manor, client = manor_with_user
        ItemTemplate.objects.create(key="msg_json_item", name="测试道具")
        message = Message.objects.create(
            manor=manor,
            kind=Message.Kind.REWARD,
            title="json附件",
            attachments={"items": {"msg_json_item": 2}},
        )

        response = client.post(
            reverse("gameplay:claim_attachment", kwargs={"pk": message.pk}),
            HTTP_ACCEPT="application/json",
        )

        assert response.status_code == 200
        payload = response.json()
        assert payload["success"] is True
        assert payload["message_id"] == message.pk
        assert payload["claimed"][0]["kind"] == "item"

    def test_claim_attachment_json_error(self, manor_with_user):
        """JSON 请求领取无附件时返回400错误。"""
        manor, client = manor_with_user
        message = Message.objects.create(
            manor=manor,
            kind=Message.Kind.SYSTEM,
            title="json无附件",
            attachments={},
        )

        response = client.post(
            reverse("gameplay:claim_attachment", kwargs={"pk": message.pk}),
            HTTP_ACCEPT="application/json",
        )

        assert response.status_code == 400
        payload = response.json()
        assert payload["success"] is False
        assert payload["message_id"] == message.pk
        assert "error" in payload

    def test_view_message_json_tolerates_unread_count_database_error(self, manor_with_user, monkeypatch):
        """JSON 查看消息时 unread 计数数据库故障应降级为0而不是500。"""
        manor, client = manor_with_user
        message = Message.objects.create(
            manor=manor,
            kind=Message.Kind.SYSTEM,
            title="json unread fallback",
            attachments={},
        )

        monkeypatch.setattr(
            "gameplay.views.messages.unread_message_count",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(DatabaseError("db down")),
        )

        response = client.get(
            reverse("gameplay:view_message", kwargs={"pk": message.pk}),
            HTTP_ACCEPT="application/json",
        )

        assert response.status_code == 200
        payload = response.json()
        assert payload["success"] is True
        assert payload["message_id"] == message.pk
        assert payload["unread_count"] == 0

    def test_view_message_json_programming_error_bubbles_up(self, manor_with_user, monkeypatch):
        manor, client = manor_with_user
        message = Message.objects.create(
            manor=manor,
            kind=Message.Kind.SYSTEM,
            title="json unread runtime boom",
            attachments={},
        )

        monkeypatch.setattr(
            "gameplay.views.messages.unread_message_count",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("boom")),
        )

        with pytest.raises(RuntimeError, match="boom"):
            client.get(
                reverse("gameplay:view_message", kwargs={"pk": message.pk}),
                HTTP_ACCEPT="application/json",
            )

    def test_claim_attachment_json_error_tolerates_unread_count_database_error(self, manor_with_user, monkeypatch):
        """JSON 领取附件失败时 unread 计数数据库故障不应扩大为500。"""
        manor, client = manor_with_user
        message = Message.objects.create(
            manor=manor,
            kind=Message.Kind.SYSTEM,
            title="json claim unread fallback",
            attachments={},
        )

        monkeypatch.setattr(
            "gameplay.views.messages.unread_message_count",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(DatabaseError("db down")),
        )

        response = client.post(
            reverse("gameplay:claim_attachment", kwargs={"pk": message.pk}),
            HTTP_ACCEPT="application/json",
        )

        assert response.status_code == 400
        payload = response.json()
        assert payload["success"] is False
        assert payload["message_id"] == message.pk
        assert payload["unread_count"] == 0

    def test_claim_attachment_json_database_error_tolerates_unread_count_database_error(
        self, manor_with_user, monkeypatch
    ):
        """JSON 领取附件数据库故障时 unread 计数数据库故障也应降级返回。"""
        manor, client = manor_with_user
        message = Message.objects.create(
            manor=manor,
            kind=Message.Kind.REWARD,
            title="json claim unexpected unread fallback",
            attachments={"items": {"msg_json_item_unexpected": 1}},
        )

        monkeypatch.setattr(
            "gameplay.views.messages.claim_message_attachments",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(DatabaseError("db down")),
        )
        monkeypatch.setattr(
            "gameplay.views.messages.unread_message_count",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(DatabaseError("db down")),
        )

        response = client.post(
            reverse("gameplay:claim_attachment", kwargs={"pk": message.pk}),
            HTTP_ACCEPT="application/json",
        )

        assert response.status_code == 500
        payload = response.json()
        assert payload["success"] is False
        assert payload["message_id"] == message.pk
        assert payload["unread_count"] == 0
        assert "操作失败，请稍后再试" in payload["error"]

    def test_claim_attachment_json_error_unread_count_programming_error_bubbles_up(self, manor_with_user, monkeypatch):
        manor, client = manor_with_user
        message = Message.objects.create(
            manor=manor,
            kind=Message.Kind.SYSTEM,
            title="json claim unread runtime boom",
            attachments={},
        )

        monkeypatch.setattr(
            "gameplay.views.messages.unread_message_count",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("boom")),
        )

        with pytest.raises(RuntimeError, match="boom"):
            client.post(
                reverse("gameplay:claim_attachment", kwargs={"pk": message.pk}),
                HTTP_ACCEPT="application/json",
            )

    def test_claim_attachment_json_programming_error_bubbles_up(self, manor_with_user, monkeypatch):
        manor, client = manor_with_user
        message = Message.objects.create(
            manor=manor,
            kind=Message.Kind.REWARD,
            title="json claim runtime boom",
            attachments={"items": {"msg_json_item_runtime": 1}},
        )

        monkeypatch.setattr(
            "gameplay.views.messages.claim_message_attachments",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("boom")),
        )

        with pytest.raises(RuntimeError, match="boom"):
            client.post(
                reverse("gameplay:claim_attachment", kwargs={"pk": message.pk}),
                HTTP_ACCEPT="application/json",
            )

    def test_claim_attachment_database_error_does_not_500(self, manor_with_user, monkeypatch):
        """普通表单领取附件数据库故障时应降级为消息提示。"""
        manor, client = manor_with_user
        message = Message.objects.create(
            manor=manor,
            kind=Message.Kind.REWARD,
            title="claim unexpected fallback",
            attachments={"items": {"msg_item_unexpected": 1}},
        )

        monkeypatch.setattr(
            "gameplay.views.messages.claim_message_attachments",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(DatabaseError("db down")),
        )

        response = client.post(reverse("gameplay:claim_attachment", kwargs={"pk": message.pk}))

        assert response.status_code == 302
        assert response.url == reverse("gameplay:view_message", kwargs={"pk": message.pk})
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        assert any("操作失败，请稍后再试" in m for m in messages)

    def test_claim_attachment_programming_error_bubbles_up(self, manor_with_user, monkeypatch):
        manor, client = manor_with_user
        message = Message.objects.create(
            manor=manor,
            kind=Message.Kind.REWARD,
            title="claim runtime boom",
            attachments={"items": {"msg_item_runtime": 1}},
        )

        monkeypatch.setattr(
            "gameplay.views.messages.claim_message_attachments",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("boom")),
        )

        with pytest.raises(RuntimeError, match="boom"):
            client.post(reverse("gameplay:claim_attachment", kwargs={"pk": message.pk}))

    def test_messages_header_places_claim_all_button_next_to_mark_all_read(self, manor_with_user):
        _manor, client = manor_with_user

        response = client.get(reverse("gameplay:messages"))

        assert response.status_code == 200
        soup = BeautifulSoup(response.content.decode("utf-8"), "html.parser")
        header_buttons = [
            (form.get("action"), form.find("button").get_text(strip=True))
            for form in soup.select(".msg-header-actions form")
        ]
        assert header_buttons == [
            (reverse("gameplay:mark_all_messages_read"), "全部已读"),
            (reverse("gameplay:claim_all_attachments"), "全部领取"),
            (reverse("gameplay:delete_all_messages"), "清空全部（跳过未领附件）"),
        ]

    def test_claim_all_attachments_html_empty_and_success(self, manor_with_user):
        manor, client = manor_with_user
        initial_silver = manor.silver

        empty_resp = client.post(reverse("gameplay:claim_all_attachments"), follow=True)
        assert empty_resp.redirect_chain == [(reverse("gameplay:messages"), 302)]
        assert [str(m) for m in get_messages(empty_resp.wsgi_request)] == ["暂无可领取的附件"]

        ItemTemplate.objects.create(key="view_claim_all_item", name="一键秘籍")
        m1 = Message.objects.create(
            manor=manor,
            kind=Message.Kind.REWARD,
            title="奖励1",
            attachments={"resources": {"silver": 80}, "items": {"view_claim_all_item": 2}},
        )
        m2 = Message.objects.create(
            manor=manor,
            kind=Message.Kind.REWARD,
            title="奖励2",
            attachments={"resources": {"silver": 120}, "bound_items": {"view_claim_all_item": 1}},
        )

        resp = client.post(reverse("gameplay:claim_all_attachments"))
        assert resp.status_code == 302
        assert resp.url == reverse("gameplay:messages")
        feedback = [str(m) for m in get_messages(resp.wsgi_request)]
        assert len(feedback) == 1
        assert "已领取 2 条消息附件" in feedback[0]
        assert "银两×200" in feedback[0]
        assert "一键秘籍×2" in feedback[0]
        assert "一键秘籍（绑定）×1" in feedback[0]
        manor.refresh_from_db()
        assert manor.silver == initial_silver + 200
        m1.refresh_from_db()
        m2.refresh_from_db()
        assert m1.is_claimed is True and m2.is_claimed is True

    @pytest.mark.django_db(transaction=True)
    def test_claim_all_attachments_json_and_partial_failure(self, manor_with_user):
        manor, client = manor_with_user
        Message.objects.create(
            manor=manor,
            kind=Message.Kind.REWARD,
            title="正常附件",
            attachments={"resources": {"silver": 50}},
        )
        Message.objects.create(
            manor=manor,
            kind=Message.Kind.REWARD,
            title="异常附件",
            attachments={"items": {"missing_view_claim_all_item": 1}},
        )

        response = client.post(reverse("gameplay:claim_all_attachments"), HTTP_ACCEPT="application/json")
        assert response.status_code == 200
        payload = response.json()
        assert payload["success"] is True
        assert payload["claimed_count"] == 1
        assert payload["failed_count"] == 1
        assert "银两×50" in payload["summary"]
        assert payload["unread_count"] == 1

    def test_claim_all_attachments_database_error_and_programming_error(self, manor_with_user, monkeypatch):
        _manor, client = manor_with_user

        monkeypatch.setattr(
            "gameplay.views.messages.claim_all_message_attachments",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(DatabaseError("db down")),
        )
        html_resp = client.post(reverse("gameplay:claim_all_attachments"))
        assert html_resp.status_code == 302
        assert any("操作失败，请稍后再试" in str(m) for m in get_messages(html_resp.wsgi_request))

        json_resp = client.post(reverse("gameplay:claim_all_attachments"), HTTP_ACCEPT="application/json")
        assert json_resp.status_code == 500
        assert json_resp.json()["success"] is False

        monkeypatch.setattr(
            "gameplay.views.messages.claim_all_message_attachments",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("boom")),
        )
        with pytest.raises(RuntimeError, match="boom"):
            client.post(reverse("gameplay:claim_all_attachments"))

    @pytest.mark.parametrize("url_name", ["gameplay:delete_messages", "gameplay:mark_messages_read"])
    @pytest.mark.parametrize("bad_ids", [["abc"], ["1", "abc"], ["0"], ["-5"], ["99999999999999999999999"]])
    def test_selected_message_actions_reject_invalid_ids_cleanly(self, manor_with_user, url_name, bad_ids):
        _manor, client = manor_with_user

        json_resp = client.post(
            reverse(url_name),
            {"message_ids": bad_ids},
            HTTP_ACCEPT="application/json",
        )
        assert json_resp.status_code == 400
        assert json_resp.json()["success"] is False
        assert "无效" in json_resp.json()["error"]

        html_resp = client.post(reverse(url_name), {"message_ids": bad_ids})
        assert html_resp.status_code == 302
        assert any("无效" in str(m) for m in get_messages(html_resp.wsgi_request))

    @pytest.mark.parametrize("url_name", ["gameplay:delete_messages", "gameplay:mark_messages_read"])
    def test_selected_message_actions_deduplicate_and_enforce_batch_cap(self, manor_with_user, url_name):
        from gameplay.views.messages import MAX_SELECTED_MESSAGE_IDS

        manor, client = manor_with_user
        m1 = Message.objects.create(manor=manor, kind=Message.Kind.SYSTEM, title="去重1")
        m2 = Message.objects.create(manor=manor, kind=Message.Kind.SYSTEM, title="去重2")

        dedup_resp = client.post(
            reverse(url_name),
            {"message_ids": [str(m2.pk), str(m1.pk), str(m2.pk)]},
            HTTP_ACCEPT="application/json",
        )
        assert dedup_resp.status_code == 200
        assert dedup_resp.json()["message_ids"] == [m2.pk, m1.pk]

        oversized = [str(idx) for idx in range(1, MAX_SELECTED_MESSAGE_IDS + 2)]
        cap_resp = client.post(
            reverse(url_name),
            {"message_ids": oversized},
            HTTP_ACCEPT="application/json",
        )
        assert cap_resp.status_code == 400
        assert cap_resp.json()["success"] is False
        assert str(MAX_SELECTED_MESSAGE_IDS) in cap_resp.json()["error"]

    @pytest.mark.parametrize(
        "url_name,scope,limit",
        [
            ("gameplay:delete_messages", "message_delete_selected", 30),
            ("gameplay:delete_all_messages", "message_delete_all", 15),
            ("gameplay:mark_messages_read", "message_mark_read", 60),
            ("gameplay:mark_all_messages_read", "message_mark_all_read", 15),
        ],
    )
    def test_message_bulk_post_endpoints_enforce_rate_limit(self, manor_with_user, url_name, scope, limit):
        from django.core.cache import cache

        manor, client = manor_with_user
        cache_key = f"rl:{scope}:user:{manor.user_id}"
        cache.set(cache_key, limit, timeout=60)
        try:
            resp = client.post(reverse(url_name), HTTP_ACCEPT="application/json")
            assert resp.status_code == 429
            assert resp.json()["success"] is False
        finally:
            cache.delete(cache_key)
