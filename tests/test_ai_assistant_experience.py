import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telegram_bot import ai_assistant
from telegram_bot.handlers.start import (
    ai_assistant_answer_handler,
    enforce_ai_payment_action_line,
    get_ai_action_intent,
    get_ai_action_keyboard,
)
from telegram_bot.middlewares.captcha import start_captcha
from telegram_bot.middlewares.terms_check import get_captcha_prompt_text


class AIAssistantExperienceTests(unittest.TestCase):
    def test_bot_top_up_question_gets_only_the_matching_action(self):
        keyboard = get_ai_action_keyboard("بدي اشحن البوت")
        self.assertIsNotNone(keyboard)
        self.assertEqual(len(keyboard.inline_keyboard), 1)
        self.assertEqual(keyboard.inline_keyboard[0][0].callback_data, "deposit_bot")

    def test_ichancy_top_up_question_gets_game_action(self):
        keyboard = get_ai_action_keyboard("بدي اشحن حساب iChancy")
        self.assertEqual(keyboard.inline_keyboard[0][0].callback_data, "deposit_game_acc")

    def test_ichancy_registration_question_gets_registration_action(self):
        keyboard = get_ai_action_keyboard("بدي إنشاء حساب iChancy")
        self.assertEqual(keyboard.inline_keyboard[0][0].callback_data, "create_ichancy_account")

    def test_general_question_gets_no_action_button(self):
        self.assertIsNone(get_ai_action_keyboard("شو هي عجلة الحظ؟"))

    def test_support_contact_question_gets_support_and_home_buttons(self):
        keyboard = get_ai_action_keyboard("بدي احكي مع الدعم")
        self.assertIsNotNone(keyboard)
        self.assertEqual(len(keyboard.inline_keyboard), 2)
        self.assertEqual(keyboard.inline_keyboard[0][0].text, "تواصل مع الدعم")
        from config import settings
        self.assertEqual(keyboard.inline_keyboard[0][0].url, settings.SUPPORT_LINK)
        self.assertEqual(keyboard.inline_keyboard[1][0].text, "عرض القائمة الرئيسية")
        self.assertEqual(keyboard.inline_keyboard[1][0].callback_data, "back_to_main_menu")

    def test_service_synonyms_map_to_their_matching_actions(self):
        cases = (
            ("بدي عبّي رصيد البوت", "deposit_bot", "deposit_bot"),
            ("بدي اشحن حساب جديد", "deposit_bot", "deposit_bot"),
            ("كيف بسحب مصاري من البوت؟", "withdraw_bot", "withdraw_bot"),
            ("بدي اشحن حساب ايشانسي", "deposit_game", "deposit_game_acc"),
            ("بدي اسحب من اللعبة", "withdraw_game", "withdraw_game_acc"),
            ("كيف بعمل حساب جديد؟", "create_account", "create_ichancy_account"),
            ("بدي ابعت رصيد لصاحبي", "gift_send", "gift_send"),
            ("عندي كود هدية", "gift_redeem", "gift_redeem"),
            ("وين رابط الدعوة؟", "referrals", "referral_menu"),
            ("فرجيني سجل المعاملات", "history", "history_menu"),
            ("بدي لفة مجانية بعجلة الحظ", "wheel", "wheel_menu"),
            ("شو في مسابقات؟", "contests", "contests_menu"),
            ("في عروض أو بونص؟", "offers", "offers_menu"),
            ("مين المتصدرين هالأسبوع؟", "leaderboard", "weekly_leaderboard_menu"),
            ("وين بطاقات التوقع؟", "predictions", "prediction_cards_menu"),
            ("بدي شوف شروط الاستخدام", "terms", "show_terms_only"),
            ("بدي افتح حساب ايشانسي", "ichancy_menu", "ichancy_menu"),
        )
        for question, intent, callback_data in cases:
            with self.subTest(question=question):
                self.assertEqual(get_ai_action_intent(question), intent)
                keyboard = get_ai_action_keyboard(question)
                self.assertEqual(keyboard.inline_keyboard[0][0].callback_data, callback_data)

    def test_specific_payment_requests_map_to_provider_buttons(self):
        cases = (
            ("بدي اشحن سرياتيل كاش", "deposit_syriatel", "🔹 Syriatel Cash"),
            ("شحن شام كاش بالليرة", "deposit_sham_syp", "Sham Cash (SYP)"),
            ("شحن شام كاش بالدولار", "deposit_sham_usd", "Sham Cash (USD)"),
            ("اشحن عبر Wish Money", "deposit_wish_usd", "💸 Wish Money (USD)"),
            ("شحن USDT Polygon", "deposit_usdt_polygon", "USDT - Polygon"),
            ("بدي اشحن USDT TRC20", "deposit_usdt_trc", "USDT - TRC20"),
            ("اشحن USDT BEP20", "deposit_usdt_bep", "USDT - BEP20"),
        )
        for question, intent, label in cases:
            with self.subTest(question=question):
                self.assertEqual(get_ai_action_intent(question), intent)
                button = get_ai_action_keyboard(question).inline_keyboard[0][0]
                self.assertEqual(button.callback_data, f"ai_pay:{intent}")
                self.assertEqual(button.text, label)

    def test_unspecified_usdt_deposit_offers_network_choices_not_generic_deposit(self):
        question = "بدي اشحن usdt"
        self.assertEqual(get_ai_action_intent(question), "deposit_usdt")
        buttons = [button for row in get_ai_action_keyboard(question).inline_keyboard for button in row]
        self.assertEqual(
            [button.callback_data for button in buttons],
            ["ai_pay:deposit_usdt_polygon", "ai_pay:deposit_usdt_trc", "ai_pay:deposit_usdt_bep"],
        )
        answer = enforce_ai_payment_action_line(
            "🪙 شحن USDT\n\n👈 اضغط زر شحن رصيد البوت للمتابعة.", question
        )
        self.assertIn("اختر شبكة USDT المناسبة", answer)
        self.assertNotIn("شحن رصيد البوت", answer)

    def test_link_and_guide_requests_are_classified(self):
        cases = (
            ("افتح ألعاب iChancy", "games"),
            ("بدي فوت على الموقع الرسمي", "website"),
            ("وين رابط تحميل التطبيق؟", "app"),
            ("صفحة البوت على فيسبوك", "facebook"),
            ("علمني طريقة استخدام البوت", "guides"),
        )
        for question, intent in cases:
            with self.subTest(question=question):
                self.assertEqual(get_ai_action_intent(question), intent)

    def test_external_and_guide_intents_build_valid_buttons(self):
        from telegram_bot.handlers import start as start_handler

        with patch.object(start_handler.repo, "get_button_link", return_value="https://example.com"):
            website_button = get_ai_action_keyboard("افتح الموقع الرسمي").inline_keyboard[0][0]
            games_button = get_ai_action_keyboard("افتح ألعاب iChancy").inline_keyboard[0][0]
            facebook_button = get_ai_action_keyboard("صفحة البوت على فيسبوك").inline_keyboard[0][0]
            app_button = get_ai_action_keyboard("تحميل التطبيق").inline_keyboard[0][0]
        self.assertEqual(website_button.url, "https://example.com")
        self.assertEqual(games_button.url, "https://example.com")
        self.assertEqual(facebook_button.url, "https://example.com")
        self.assertEqual(app_button.url, "https://example.com")
        guides_button = get_ai_action_keyboard("شرح البوت").inline_keyboard[0][0]
        self.assertIsNotNone(guides_button.web_app)

    def test_captcha_prompt_has_clear_security_instructions(self):
        start_captcha("test-captcha-prompt")
        prompt = get_captcha_prompt_text("test-captcha-prompt")
        self.assertIn("التحقق الأمني", prompt)
        self.assertIn("صورة جديدة", prompt)
        self.assertNotIn("<code><code>", prompt)

    def test_captcha_secret_is_not_written_to_logs(self):
        with self.assertLogs("telegram_bot.middlewares.captcha", level="INFO") as captured:
            captcha = start_captcha("test-captcha-log")
        self.assertNotIn(captcha["code"], "\n".join(captured.output))


class AIAssistantAvailabilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_message_handler_replies_immediately_when_key_is_missing(self):
        message = SimpleNamespace(
            from_user=SimpleNamespace(id=123),
            text="بدي اشحن",
            answer=AsyncMock(),
            answer_chat_action=AsyncMock(),
        )
        state = SimpleNamespace(clear=AsyncMock())
        with patch.object(ai_assistant, "GROQ_API_KEY", ""):
            await ai_assistant_answer_handler(message, state)
        state.clear.assert_awaited_once()
        message.answer.assert_awaited_once()
        self.assertIn("شو بدك تشحن", message.answer.await_args.args[0])
        message.answer_chat_action.assert_not_awaited()

    async def test_support_request_routes_directly_even_when_ai_key_is_missing(self):
        message = SimpleNamespace(
            from_user=SimpleNamespace(id=123),
            text="بدي احكي مع الدعم",
            answer=AsyncMock(),
            answer_chat_action=AsyncMock(),
        )
        state = SimpleNamespace(clear=AsyncMock())
        with patch.object(ai_assistant, "GROQ_API_KEY", ""), \
                patch.object(ai_assistant, "ask_groq", new_callable=AsyncMock) as ask_groq:
            await ai_assistant_answer_handler(message, state)
        state.clear.assert_awaited_once()
        message.answer.assert_awaited_once()
        self.assertIn("فريق الدعم جاهز لمساعدتك", message.answer.await_args.args[0])
        self.assertEqual(len(message.answer.await_args.kwargs["reply_markup"].inline_keyboard), 2)
        ask_groq.assert_not_awaited()
        message.answer_chat_action.assert_not_awaited()

    async def test_missing_api_key_returns_unavailable_message(self):
        with patch.object(ai_assistant, "GROQ_API_KEY", ""):
            answer = await ai_assistant.ask_groq("مرحبا")
        self.assertEqual(answer, ai_assistant.AI_UNAVAILABLE_MESSAGE)

    async def test_groq_request_uses_current_model_and_completion_limit(self):
        class FakeResponse:
            status = 200

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            async def json(self):
                return {"choices": [{"message": {"content": "أهلاً"}}]}

        class FakeSession:
            def __init__(self, **kwargs):
                self.request = None

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            def post(self, url, *, json, headers):
                self.request = {"url": url, "json": json, "headers": headers}
                return FakeResponse()

        session = FakeSession()
        with patch.object(ai_assistant, "GROQ_API_KEY", "test-key"), \
                patch.object(ai_assistant, "GROQ_MODEL", "openai/gpt-oss-120b"), \
                patch.object(ai_assistant.aiohttp, "ClientSession", return_value=session):
            answer = await ai_assistant.ask_groq("مرحبا")

        self.assertEqual(answer, "أهلاً")
        self.assertEqual(session.request["json"]["model"], "openai/gpt-oss-120b")
        self.assertEqual(session.request["json"]["max_completion_tokens"], 600)
        self.assertNotIn("max_tokens", session.request["json"])

    async def test_network_failure_returns_unavailable_message(self):
        with patch.object(ai_assistant, "GROQ_API_KEY", "test-key"), \
                patch.object(ai_assistant.aiohttp, "ClientSession", side_effect=ai_assistant.aiohttp.ClientError("offline")):
            answer = await ai_assistant.ask_groq("مرحبا")
        self.assertEqual(answer, ai_assistant.AI_UNAVAILABLE_MESSAGE)


class AIAssistantSmartnessTests(unittest.TestCase):
    def test_long_numbers_are_masked_before_reaching_the_model(self):
        cleaned = ai_assistant.sanitize_user_text("رقم بطاقتي 4111 1111 1111 1111 ساعدني")
        self.assertNotIn("4111", cleaned)
        self.assertIn("[رقم محجوب]", cleaned)
        self.assertTrue(ai_assistant.has_sensitive_data("٤١١١١١١١١١١١١١١١"))
        self.assertFalse(ai_assistant.has_sensitive_data("بدي اشحن 50000"))

    def test_answer_cleaning_strips_markdown_and_think_blocks(self):
        raw = "<think>تفكير داخلي</think>## 💸 سحب\n\n**مهم:** خطوات\n- أولاً\n- ثانياً\n\n\n\n`كود`"
        cleaned = ai_assistant.clean_ai_answer(raw)
        for bad in ("<think>", "**", "##", "`", "\n\n\n"):
            self.assertNotIn(bad, cleaned)
        self.assertIn("• أولاً", cleaned)

    def test_long_answers_are_trimmed_cleanly(self):
        cleaned = ai_assistant.clean_ai_answer("جملة قصيرة. " * 400)
        self.assertLessEqual(len(cleaned), ai_assistant.AI_MAX_ANSWER_CHARS)

    def test_every_service_intent_has_a_model_hint(self):
        from telegram_bot.handlers.start import AI_ACTION_KEYWORDS
        for intent in AI_ACTION_KEYWORDS:
            if intent in {"games", "website", "app", "facebook"}:
                continue
            self.assertIsNotNone(ai_assistant.build_intent_hint(intent), intent)

    def test_rate_limit_blocks_rapid_repeat_then_allows(self):
        uid = "rate-limit-test-user"
        self.assertIsNone(ai_assistant.check_rate_limit(uid))
        self.assertEqual(ai_assistant.check_rate_limit(uid), "busy")

    def test_conversation_history_is_capped_and_isolated(self):
        uid = "history-test-user"
        ai_assistant.clear_conversation(uid)
        for i in range(25):
            ai_assistant.add_to_conversation(uid, "user", f"q{i}")
        history = ai_assistant.get_conversation(uid)
        self.assertEqual(len(history), ai_assistant.MAX_HISTORY)
        history.clear()  # تعديل النسخة لا يؤثر على الذاكرة
        self.assertEqual(len(ai_assistant.get_conversation(uid)), ai_assistant.MAX_HISTORY)
        ai_assistant.clear_conversation(uid)

    def test_system_prompt_enforces_safety_and_format(self):
        prompt = ai_assistant.SYSTEM_PROMPT
        for needle in ("لا تخترع أرقام", "لا تؤكد أبداً", "18+", "👈", "تواصل مع الدعم"):
            self.assertIn(needle, prompt)

    def test_answer_html_bolds_title_and_adds_security_footer_for_money(self):
        from telegram_bot.handlers.start import format_ai_answer_html
        text = format_ai_answer_html("💸 سحب رصيد\n\n• خطوة <1>", intent="withdraw_bot")
        self.assertTrue(text.startswith("<b>💸 سحب رصيد</b>"))
        self.assertIn("&lt;1&gt;", text)
        self.assertIn("🔒", text)
        self.assertNotIn("🔒", format_ai_answer_html("🎡 عجلة\n\nشرح", intent="wheel"))

    def test_answer_keyboard_has_action_followup_support_and_home(self):
        from telegram_bot.handlers.start import get_ai_answer_keyboard
        keyboard = get_ai_answer_keyboard("بدي اشحن البوت")
        flat = [b for row in keyboard.inline_keyboard for b in row]
        callbacks = [b.callback_data for b in flat if b.callback_data]
        self.assertEqual(keyboard.inline_keyboard[0][0].callback_data, "deposit_bot")
        self.assertIn("ai_assistant_continue", callbacks)
        self.assertIn("back_to_main_menu", callbacks)
        self.assertTrue(any(b.url for b in flat))

    def test_quick_questions_cover_welcome_buttons(self):
        from telegram_bot.handlers.start import get_ai_welcome_keyboard
        keys = {
            b.callback_data.split(":", 1)[1]
            for row in get_ai_welcome_keyboard().inline_keyboard for b in row
            if b.callback_data and b.callback_data.startswith("ai_quick:")
        }
        self.assertEqual(keys, set(ai_assistant.QUICK_QUESTIONS) - {"account"})
        self.assertIn("account", ai_assistant.QUICK_QUESTIONS)


class ButtonPaletteTests(unittest.TestCase):
    VALID = {"primary", "success", "danger"}

    def test_ai_assistant_is_first_full_width_button_with_requested_custom_emoji(self):
        from telegram_bot.keyboards import inline
        with patch.object(inline.repo, "get_button_link", return_value="https://example.com"):
            keyboard = inline.get_main_menu_keyboard(is_admin=True)
        first_row = keyboard.inline_keyboard[0]
        self.assertEqual(len(first_row), 1)
        self.assertEqual(first_row[0].text, "مساعد Jude")
        self.assertEqual(first_row[0].callback_data, "ai_assistant_open")
        self.assertEqual(first_row[0].icon_custom_emoji_id, "6192766679559185650")

    def test_every_style_is_a_valid_telegram_color(self):
        from telegram_bot.keyboards.premium import premium_button
        samples = (
            ("💸 سحب من البوت", {"callback_data": "withdraw_bot"}, "danger"),
            ("➕ شحن البوت", {"callback_data": "deposit_bot"}, "success"),
            ("🧧 إهداء رصيد", {"callback_data": "gift_send"}, "success"),
            ("🔁 السجل", {"callback_data": "history_menu"}, "primary"),
            ("🏡 العودة للقائمة الرئيسية", {"callback_data": "back_to_main_menu"}, "primary"),
            ("❌ إلغاء", {"callback_data": "reject_terms"}, "danger"),
            ("📍 الشروط", {"callback_data": "show_terms_only"}, "primary"),
            ("عنوان بلا كلمات مفتاحية", {"callback_data": "something"}, "primary"),
        )
        for text, kwargs, expected in samples:
            with self.subTest(text=text):
                self.assertEqual(premium_button(text=text, **kwargs).style, expected)

    def test_no_button_is_left_uncolored_in_main_and_ai_menus(self):
        from telegram_bot.handlers import start as start_handler
        from telegram_bot.keyboards import inline
        with patch.object(inline.repo, "get_button_link", return_value="https://example.com"):
            keyboards = [
                inline.get_main_menu_keyboard(is_admin=True),
                inline.get_terms_keyboard(),
                inline.get_ichancy_submenu(has_account=True),
                inline.get_ichancy_submenu(has_account=False),
                start_handler.get_ai_welcome_keyboard(),
                start_handler.get_ai_answer_keyboard("بدي اسحب من البوت"),
            ]
        for keyboard in keyboards:
            for row in keyboard.inline_keyboard:
                for button in row:
                    with self.subTest(button=button.text):
                        self.assertIn(button.style, self.VALID)


class AIAssistantFlowTests(unittest.IsolatedAsyncioTestCase):
    def _message(self, text="بدي اعرف عن العروض"):
        return SimpleNamespace(
            from_user=SimpleNamespace(id=987001),
            text=text,
            answer=AsyncMock(),
            answer_chat_action=AsyncMock(),
        )

    async def test_successful_answer_is_formatted_saved_and_sent_with_buttons(self):
        ai_assistant.clear_conversation("987001")
        ai_assistant._last_request.pop("987001", None)
        message, state = self._message("بدي اسحب من البوت"), SimpleNamespace(clear=AsyncMock())
        fake = AsyncMock(return_value="💸 سحب رصيد البوت\n\n• خطوة وحدة\n\n👈 اضغط «سحب من البوت».")
        with patch.object(ai_assistant, "GROQ_API_KEY", "test-key"), \
                patch.object(ai_assistant, "ask_groq", fake):
            from telegram_bot.handlers.start import _deliver_ai_answer
            await _deliver_ai_answer(message, state, "987001", message.text)
        kwargs = fake.await_args.kwargs
        self.assertIn("الزر", kwargs["intent_hint"])
        text = message.answer.await_args.args[0]
        self.assertIn("<b>💸 سحب رصيد البوت</b>", text)
        self.assertIn("🔒", text)
        markup = message.answer.await_args.kwargs["reply_markup"]
        self.assertEqual(markup.inline_keyboard[0][0].callback_data, "withdraw_bot")
        self.assertEqual(len(ai_assistant.get_conversation("987001")), 2)
        ai_assistant.clear_conversation("987001")

    async def test_unavailable_answer_still_offers_a_way_forward(self):
        ai_assistant._last_request.pop("987001", None)
        message, state = self._message("شو في عروض؟"), SimpleNamespace(clear=AsyncMock())
        with patch.object(ai_assistant, "GROQ_API_KEY", "test-key"), \
                patch.object(ai_assistant, "ask_groq", AsyncMock(return_value=ai_assistant.AI_UNAVAILABLE_MESSAGE)):
            from telegram_bot.handlers.start import _deliver_ai_answer
            await _deliver_ai_answer(message, state, "987001", message.text)
        self.assertIn("غير متاح حالياً", message.answer.await_args.args[0])
        self.assertIsNotNone(message.answer.await_args.kwargs["reply_markup"])
        self.assertEqual(ai_assistant.get_conversation("987001"), [])

    async def test_rapid_second_question_gets_busy_notice_without_calling_ai(self):
        message, state = self._message("سؤال أول"), SimpleNamespace(clear=AsyncMock())
        ai_assistant._last_request["987001"] = ai_assistant.time.monotonic()
        fake = AsyncMock(return_value="x")
        with patch.object(ai_assistant, "GROQ_API_KEY", "test-key"), \
                patch.object(ai_assistant, "ask_groq", fake):
            await ai_assistant_answer_handler(message, state)
        fake.assert_not_awaited()
        self.assertIn("لحظة", message.answer.await_args.args[0])
        state.clear.assert_not_awaited()

    async def test_payload_includes_intent_hint_history_and_masks_numbers(self):
        captured = {}

        class FakeResponse:
            status = 200
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return None
            async def json(self): return {"choices": [{"message": {"content": "**رد** نظيف"}}]}

        class FakeSession:
            def __init__(self, **kw): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return None
            def post(self, url, *, json, headers):
                captured.update(json)
                return FakeResponse()

        with patch.object(ai_assistant, "GROQ_API_KEY", "k"), \
                patch.object(ai_assistant, "GROQ_MODEL", "openai/gpt-oss-120b"), \
                patch.object(ai_assistant.aiohttp, "ClientSession", FakeSession):
            answer = await ai_assistant.ask_groq(
                "رقمي 1234567890123456",
                conversation_history=[{"role": "user", "content": "سابق"}],
                intent_hint="تلميح",
            )
        self.assertEqual(answer, "رد نظيف")
        roles = [m["role"] for m in captured["messages"]]
        self.assertEqual(roles, ["system", "system", "user", "user"])
        self.assertNotIn("1234567890123456", captured["messages"][-1]["content"])
        self.assertEqual(captured["reasoning_effort"], "low")


if __name__ == "__main__":
    unittest.main()
