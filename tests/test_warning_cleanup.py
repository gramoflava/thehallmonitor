import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

import bot
from telegram import Update
from telegram.ext import Application
from telegram.error import BadRequest


def test_edits_reach_cleanup_not_new_message(monkeypatch):
    apps = []
    monkeypatch.setattr(Application, 'run_polling', lambda self, **kw: apps.append(self))
    bot.main()
    update = Update.de_json({'update_id': 1, 'edited_message': {
        'message_id': 10, 'date': 1794900000,
        'chat': {'id': -100123, 'type': 'supergroup'},
        'text': 'https://aviationweek.com/article'}}, None)
    handlers = apps[0].handlers[0]
    first = next(h for h in handlers if h.check_update(update))
    assert first.callback is bot.handle_edited_message


def test_reaction_rechecks_current_original(monkeypatch):
    bot._active_warnings.clear()
    bot._warning_to_original.clear()
    bot._active_warnings[(-100123, 10)] = 11
    bot._warning_to_original[(-100123, 11)] = 10
    fresh = NS(message_id=99, text='https://aviationweek.com/article', caption=None, forward_origin=None)
    api = NS(forward_message=AsyncMock(return_value=fresh),
             copy_message=AsyncMock(return_value=NS(message_id=99)),
             delete_message=AsyncMock())
    check = AsyncMock(return_value=[])
    monkeypatch.setattr(bot, '_check_content', check)
    monkeypatch.setattr(bot, '_remove_warning', lambda c,m: bot._active_warnings.pop((c,m),None))
    update = NS(message_reaction=NS(chat=NS(id=-100123), message_id=11))
    asyncio.run(bot.handle_reaction_on_warning(update, NS(bot=api)))
    check.assert_awaited_once_with(fresh.text)
    api.delete_message.assert_any_await(-100123, 99)
    api.delete_message.assert_any_await(-100123, 11)


def test_reaction_permission_error_keeps_warning(monkeypatch):
    bot._warning_to_original[(-100123, 11)] = 10
    api = NS(forward_message=AsyncMock(side_effect=BadRequest('not enough rights')),
             copy_message=AsyncMock(side_effect=BadRequest('not enough rights')),
             delete_message=AsyncMock())
    remove = Mock()
    monkeypatch.setattr(bot, '_remove_warning', remove)
    update = NS(message_reaction=NS(chat=NS(id=-100123),message_id=11))
    asyncio.run(bot.handle_reaction_on_warning(update, NS(bot=api)))
    remove.assert_not_called()
    api.delete_message.assert_not_awaited()


@pytest.mark.parametrize('case', ['violating', 'deleted', 'network_error'])
def test_reaction_preserves_or_cleans_as_verified(monkeypatch, case):
    bot._warning_to_original[(-100123, 11)] = 10
    fresh = NS(message_id=99, text='https://bbc.com/news', caption=None, forward_origin=None)
    api = NS(forward_message=AsyncMock(return_value=fresh), delete_message=AsyncMock())
    if case == 'deleted':
        api.forward_message.side_effect = BadRequest('Message to forward not found')
    elif case == 'network_error':
        from telegram.error import NetworkError
        api.forward_message.side_effect = NetworkError('timeout')
    monkeypatch.setattr(bot, '_check_content', AsyncMock(return_value=[object()]))
    remove = Mock()
    monkeypatch.setattr(bot, '_remove_warning', remove)
    update = NS(message_reaction=NS(chat=NS(id=-100123), message_id=11))
    asyncio.run(bot.handle_reaction_on_warning(update, NS(bot=api)))
    if case == 'deleted':
        api.delete_message.assert_awaited_once_with(-100123, 11)
        remove.assert_called_once_with(-100123, 10)
    else:
        remove.assert_not_called()
        assert not any(call.args == (-100123, 11) for call in api.delete_message.await_args_list)
        if case == 'violating':
            api.delete_message.assert_awaited_once_with(-100123, 99)
