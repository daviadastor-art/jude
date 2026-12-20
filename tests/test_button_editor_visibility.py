import unittest

from aiogram.types import InlineKeyboardButton

from telegram_bot import button_editor as editor


class ButtonEditorVisibilityTests(unittest.TestCase):
    def setUp(self):
        self.runtime_config = editor._RUNTIME_CONFIG
        self.seen_keyboards = dict(editor._SEEN_KEYBOARDS)
        self.seen_buttons = dict(editor._SEEN_BUTTONS)
        editor._RUNTIME_CONFIG = {"version": 1, "buttons": {}, "layouts": {}, "hidden_buttons": {}}
        editor._SEEN_KEYBOARDS.clear()
        editor._SEEN_BUTTONS.clear()

    def tearDown(self):
        editor._RUNTIME_CONFIG = self.runtime_config
        editor._SEEN_KEYBOARDS.clear()
        editor._SEEN_KEYBOARDS.update(self.seen_keyboards)
        editor._SEEN_BUTTONS.clear()
        editor._SEEN_BUTTONS.update(self.seen_buttons)

    def test_hidden_button_is_omitted_and_can_be_restored(self):
        hidden_button = InlineKeyboardButton(text="إجراء مخفي", callback_data="test_hidden")
        visible_button = InlineKeyboardButton(text="إجراء ظاهر", callback_data="test_visible")
        hidden_key = editor.button_key(callback="test_hidden")[0]
        group_id = editor._group_id([hidden_key, editor.button_key(callback="test_visible")[0]])
        hidden_item_id = f"{hidden_key}#1"

        editor._RUNTIME_CONFIG = editor._sanitize_config({
            "hidden_buttons": {group_id: [hidden_item_id]},
        })
        hidden_markup = editor.make_keyboard_markup([[hidden_button, visible_button]])
        self.assertEqual(
            [button.callback_data for row in hidden_markup.inline_keyboard for button in row],
            ["test_visible"],
        )
        catalog = editor.get_editor_catalog()
        self.assertTrue(catalog["groups"][0]["buttons"][hidden_item_id]["hidden"])

        editor._RUNTIME_CONFIG["hidden_buttons"][group_id] = []
        restored_markup = editor.make_keyboard_markup([[hidden_button, visible_button]])
        self.assertEqual(
            [button.callback_data for row in restored_markup.inline_keyboard for button in row],
            ["test_hidden", "test_visible"],
        )
        self.assertFalse(editor.get_editor_catalog()["groups"][0]["buttons"][hidden_item_id]["hidden"])

    def test_hidden_configuration_rejects_malformed_group_ids(self):
        with self.assertRaises(ValueError):
            editor._sanitize_config({"hidden_buttons": {"not-a-group-id": ["cb:test#1"]}})

    def test_legacy_config_without_visibility_settings_remains_valid(self):
        config = editor._sanitize_config({"version": 1, "buttons": {}, "layouts": {}})
        self.assertEqual(config["hidden_buttons"], {})

    def test_visibility_only_save_can_omit_all_keyboard_layouts(self):
        group_id = "a" * 20
        config = editor._sanitize_config({
            "buttons": {},
            "layouts": {},
            "hidden_buttons": {group_id: ["cb:test#1"]},
        })
        self.assertEqual(config["layouts"], {})
        self.assertEqual(config["hidden_buttons"][group_id], ["cb:test#1"])

    def test_existing_keyboard_with_more_than_sixteen_rows_is_accepted(self):
        group_id = "b" * 20
        rows = [[f"cb:button-{index}#1"] for index in range(18)]
        config = editor._sanitize_config({"layouts": {group_id: rows}})
        self.assertEqual(len(config["layouts"][group_id]), 18)


if __name__ == "__main__":
    unittest.main()
