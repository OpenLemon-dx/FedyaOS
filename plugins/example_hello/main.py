"""Минимальный безопасный плагин FedyaOS: приветствие и двойное нажатие."""

from fedyalib import (
    ACTION_DOUBLE_PRESS,
    BUTTON,
    PLUGIN_MESSAGE,
    READY,
    SHUTDOWN,
)
from fedyaos.plugin_manager import get_plugin_manager

PLUGIN_ID = "example_hello"

# Глобальные ссылки необходимы для точной отписки. Все они очищаются в
# teardown(), чтобы после выгрузки не удерживать ctx и модули в RAM.
_ctx = None
_manager = None
_ready_subscription = None
_button_subscription = None
_shutdown_subscription = None


def _announce(trigger):
    ctx = _ctx
    if ctx is None:
        return
    configured = ctx.config.get("example_hello_message", "Привет от ФЕДИ!")
    # Настройка пользователя может быть большой; ограничиваем RAM/лог/сообщение.
    message = str(configured or "Привет от ФЕДИ!")[:200]
    ctx.log.info("example_hello ({}): {}", trigger, message)
    ctx.emit(
        PLUGIN_MESSAGE,
        {
            "plugin": PLUGIN_ID,
            "kind": "greeting",
            "trigger": trigger,
            "text": message,
        },
        source=PLUGIN_ID,
    )


def _on_ready(_event):
    # ctx.call сам перехватит и залогирует непредвиденную ошибку.
    if _ctx is not None:
        _ctx.call(_announce, "ready")


def _on_button(event):
    if event.get("action") == ACTION_DOUBLE_PRESS:
        _announce("double_press")


def _on_shutdown(_event):
    if _ctx is not None:
        _ctx.log.debug("example_hello получил shutdown")


def setup(ctx):
    """Подписать плагин на события; сеть и TICK здесь не используются."""
    global _ctx
    global _manager
    global _ready_subscription
    global _button_subscription
    global _shutdown_subscription

    if _ctx is not None:
        raise RuntimeError("example_hello уже инициализирован")
    _ctx = ctx
    _manager = get_plugin_manager(ctx)

    # once() возвращает wrapper: сохраняем именно его для последующего off().
    _ready_subscription = ctx.once(READY, _on_ready)
    # guard() дополнительно ведёт счётчик runtime-сбоев этого плагина.
    _button_subscription = ctx.on(
        BUTTON, _manager.guard(PLUGIN_ID, _on_button)
    )
    _shutdown_subscription = ctx.on(SHUTDOWN, _on_shutdown)


def teardown(ctx):
    """Отписаться и освободить ссылки; безопасно даже после частичного setup."""
    global _ctx
    global _manager
    global _ready_subscription
    global _button_subscription
    global _shutdown_subscription

    if _ready_subscription is not None:
        ctx.off(READY, _ready_subscription)
    if _button_subscription is not None:
        ctx.off(BUTTON, _button_subscription)
    if _shutdown_subscription is not None:
        ctx.off(SHUTDOWN, _shutdown_subscription)

    _ready_subscription = None
    _button_subscription = None
    _shutdown_subscription = None
    _manager = None
    _ctx = None
