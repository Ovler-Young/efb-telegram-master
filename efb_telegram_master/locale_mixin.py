# coding=utf-8

from typing import TYPE_CHECKING, Callable

if TYPE_CHECKING:
    from . import TelegramChannel


class LocaleMixin:
    channel: 'TelegramChannel'

    @property
    def _(self) -> Callable[[str], str]:
        return self.channel._

    @property
    def ngettext(self) -> Callable[[str, str, int], str]:
        return self.channel.ngettext
