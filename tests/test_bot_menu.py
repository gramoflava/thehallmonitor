from bot import _group_bot_commands, _private_bot_commands


def _names(commands):
    return [cmd.command for cmd in commands]


def test_private_bot_menu_has_settings():
    assert _names(_private_bot_commands()) == ["settings", "start"]


def test_group_bot_menu_has_public_commands_and_settings_hint():
    assert _names(_group_bot_commands()) == ["status", "stats", "rules", "settings"]


def test_bot_command_descriptions_fit_telegram_limit():
    for cmd in _private_bot_commands() + _group_bot_commands():
        assert len(cmd.command) <= 32
        assert 3 <= len(cmd.description) <= 256
