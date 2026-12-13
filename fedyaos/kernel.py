"""Инициализация, системные хуки и жизненный цикл FedyaOS."""

import gc

from fedyalib import (
    BUTTON,
    BUTTON_ACTIONS,
    CONFIG_CHANGED,
    MANIFEST_FILE,
    NET_STATUS,
    NET_STATES,
    READY,
    SETTINGS_FILE,
    SHUTDOWN,
    USER_CONFIG_FILE,
    VOICE,
    VOICE_STATES,
    OtaError,
    create_context,
    get_logger,
    is_compatible,
    is_zest_compatible,
    level_value,
    load_manifest,
)

from . import (
    DEFAULT_TICK_PERIOD,
    FEDYAOS_VERSION,
    _join_path,
    resolve_zest_version,
)
from .compat import log_exception
from .plugin_manager import PluginManager
from .updater import Updater, cleanup_temporaries


def _validated_manifest(manifest):
    for field in ("name", "os_id", "version"):
        value = manifest.get(field)
        if not isinstance(value, str) or not value.strip():
            raise OtaError(
                "os.json: {} должно быть непустой строкой".format(field)
            )
    os_id = manifest["os_id"]
    if ":" in os_id or "/" in os_id or "\\" in os_id:
        raise OtaError("os_id содержит недопустимый разделитель: {!r}".format(os_id))
    for char in os_id:
        if char.isspace():
            raise OtaError("os_id не должен содержать пробелы")
    return manifest


def _tick_period(value):
    try:
        period = float(value)
    except (TypeError, ValueError):
        return DEFAULT_TICK_PERIOD
    if period != period or period < 0.05 or period > 60.0:
        return DEFAULT_TICK_PERIOD
    return period


class FedyaOS(object):
    """Экземпляр ядра FedyaOS для одного ``FedyaContext``.

    ``start()`` регистрирует системные хуки и загружает плагины, но не
    запускает блокирующий цикл. ``run()`` удобен форкам; корневой ``code.py``
    выполняет тот же ``ctx.run``/``ctx.shutdown`` явно.
    """

    __slots__ = (
        "ctx",
        "manifest",
        "base_dir",
        "zest_version",
        "tick_period",
        "updater",
        "plugins",
        "_subscriptions",
        "_started",
        "_closed",
        "_network_state",
    )

    def __init__(self, ctx, manifest, base_dir="", zest_version=None):
        manifest = _validated_manifest(manifest)
        if manifest["os_id"] != ctx.os_id:
            raise ValueError("os_id контекста не совпадает с os.json")
        if manifest["version"] != ctx.os_version:
            raise ValueError("version контекста не совпадает с os.json")

        self.ctx = ctx
        self.manifest = manifest
        self.base_dir = str(base_dir).rstrip("/") if base_dir else ""
        self.zest_version = str(zest_version).strip() if zest_version else None
        self.tick_period = _tick_period(
            ctx.config.get("tick_period", DEFAULT_TICK_PERIOD)
        )
        self._subscriptions = []
        self._started = False
        self._closed = False
        self._network_state = None

        self.updater = Updater(
            ctx,
            base_dir=base_dir,
            zest_version=self.zest_version,
        )
        tracked_events = (
            self.updater.check_event,
            self.updater.install_event,
            self.updater.applied_event,
            self.updater.error_event,
        )
        self.plugins = PluginManager(
            ctx,
            base_dir=base_dir,
            zest_version=self.zest_version,
            tracked_events=tracked_events,
        )

    @property
    def network_state(self):
        """Последнее объявленное состояние сети или ``None``."""
        return self._network_state

    def _subscribe(self, name, handler):
        registered = self.ctx.on(name, handler)
        self._subscriptions.append((name, registered))

    def start(self):
        """Инициализировать ОС и загрузить плагины; возвращает ``ctx``."""
        if self._closed:
            raise RuntimeError("закрытый экземпляр FedyaOS нельзя запустить снова")
        if self._started:
            return self.ctx
        self._started = True

        self._subscribe(READY, self._on_ready)
        self._subscribe(BUTTON, self._on_button)
        self._subscribe(VOICE, self._on_voice)
        self._subscribe(NET_STATUS, self._on_net_status)
        self._subscribe(CONFIG_CHANGED, self._on_config_changed)
        self._subscribe(SHUTDOWN, self._on_shutdown)

        # Некорректная необязательная OTA-настройка не должна мешать запуску
        # остальной системы. Сама сетевая операция всегда изолирована в Updater.
        try:
            self.updater.start()
        except Exception as error:
            log_exception(
                self.ctx.log,
                "OTA не инициализировано; остальная ОС продолжает старт",
                error,
            )
            self.updater.enabled = False
            self.updater.close()

        report = self.plugins.load_all()
        self.ctx.log.info(
            "Плагины: загружено={}, выключено={}, сломано={}, несовместимо={}",
            len(report["loaded"]),
            len(report["disabled"]),
            len(report["broken"]),
            len(report["incompatible"]),
        )
        gc.collect()
        return self.ctx

    def run(self, tick_period=None, max_ticks=None):
        """Запустить главный цикл и гарантированно выполнить shutdown/close."""
        if not self._started:
            self.start()
        period = self.tick_period if tick_period is None else _tick_period(tick_period)
        try:
            self.ctx.run(tick_period=period, max_ticks=max_ticks)
        finally:
            try:
                self.ctx.shutdown()
            finally:
                self.close()

    def stop(self):
        """Попросить ``ctx.run()`` завершиться после текущего события."""
        self.ctx.stop()

    def shutdown(self):
        """Явно завершить ОС в правильном порядке; повторный вызов безопасен."""
        if self._closed:
            return
        try:
            self.ctx.shutdown()
        finally:
            self.close()

    def close(self):
        """Освободить модули и подписки после отправки ``SHUTDOWN``."""
        if self._closed:
            return
        self.ctx.stop()
        # Сначала прекращаем OTA-таймеры, затем даём плагинам teardown и лишь
        # потом снимаем собственные системные хуки.
        self.updater.close()
        self.plugins.close()
        for name, handler in self._subscriptions:
            self.ctx.off(name, handler)
        self._subscriptions = []
        self._started = False
        self._closed = True
        gc.collect()

    # ------------------------------------------------------------------
    # Мост аппаратного/речевого слоя к стандартным событиям fedyalib
    # ------------------------------------------------------------------

    def emit_button(self, action, button="main"):
        """Опубликовать валидное событие ``BUTTON`` из драйвера кнопки."""
        if action not in BUTTON_ACTIONS:
            raise ValueError("неизвестное действие кнопки: {!r}".format(action))
        if not isinstance(button, str) or not button:
            raise ValueError("button должен быть непустой строкой")
        return self.ctx.emit(
            BUTTON, {"action": action, "button": button}, source=self.ctx.os_id
        )

    def emit_voice(self, state, text=None):
        """Опубликовать состояние речевого конвейера без логирования текста."""
        if state not in VOICE_STATES:
            raise ValueError("неизвестное состояние voice: {!r}".format(state))
        data = {"state": state}
        if text is not None:
            data["text"] = str(text)
        return self.ctx.emit(VOICE, data, source=self.ctx.os_id)

    def emit_net_status(self, state):
        """Опубликовать валидное состояние сети ``NET_STATUS``."""
        if state not in NET_STATES:
            raise ValueError("неизвестное состояние net_status: {!r}".format(state))
        return self.ctx.emit(
            NET_STATUS, {"state": state}, source=self.ctx.os_id
        )

    # ------------------------------------------------------------------
    # Базовые системные обработчики
    # ------------------------------------------------------------------

    def _on_ready(self, _event):
        self.ctx.log.info(
            "{} v{} готова; ядро FedyaOS {}, плагинов активно={}",
            self.ctx.os_id,
            self.ctx.os_version,
            FEDYAOS_VERSION,
            len(self.plugins.loaded_plugins()),
        )

    def _on_button(self, event):
        # Полезная нагрузка небольшая и не содержит секретов; в INFO не спамим.
        self.ctx.log.debug(
            "Кнопка {}: {}", event.get("button", "?"), event.get("action", "?")
        )

    def _on_voice(self, event):
        # Намеренно не логируем text: распознанная речь — приватные данные.
        self.ctx.log.debug("Состояние voice: {}", event.get("state", "?"))

    def _on_net_status(self, event):
        state = event.get("state")
        if state not in NET_STATES:
            self.ctx.log.warning("Неизвестное состояние net_status: {!r}", state)
            return
        if state != self._network_state:
            self._network_state = state
            self.ctx.log.info("Сеть: {}", state)

    def _on_config_changed(self, event):
        file_name = str(event.get("file", "")).replace("\\", "/").split("/")[-1]
        try:
            if file_name == SETTINGS_FILE:
                self.ctx.config.load_settings(force=True)
            elif file_name == USER_CONFIG_FILE:
                self.ctx.config.load_user_config(force=True)
            else:
                return
            # Не логируем keys/values: среди ключей может быть device_token.
            self.ctx.log.debug("Кэш конфигурации обновлён: {}", file_name)
        except Exception as error:
            log_exception(
                self.ctx.log,
                "Не удалось перечитать конфигурацию {}",
                error,
                file_name,
            )

    def _on_shutdown(self, _event):
        self.ctx.log.info("{} завершает работу", self.ctx.os_id)


def create_kernel(
    manifest_path=MANIFEST_FILE,
    base_dir="",
    zest_version=None,
    logger=None,
    config=None,
):
    """Прочитать ``os.json``, создать ``ctx``, очистить tmp и собрать ядро.

    Плагины здесь ещё не загружаются: вызывающий код получает ``kernel`` и
    ``kernel.ctx``, может добавить свои хуки и затем вызвать ``kernel.start()``.
    """
    boot_log = logger or get_logger("fedyaos.boot")
    path = _join_path(base_dir, manifest_path)
    manifest = _validated_manifest(load_manifest(path, logger=boot_log))
    if not is_compatible(manifest):
        raise OtaError(
            "{} требует fedyalib >= {}".format(
                path, manifest.get("min_fedyalib_version")
            )
        )

    ctx = create_context(
        os_id=manifest["os_id"],
        os_version=manifest["version"],
        logger=logger,
        config=config,
        base_dir=base_dir,
    )
    ctx.log.set_level(level_value(ctx.config.get("log_level", "INFO")))

    # Версия Zest: аргумент → settings.toml/user_config.json → env →
    # sys.implementation.version (CircuitPython 10.x = Zest 10.x).
    zest_version = resolve_zest_version(zest_version, ctx.config)
    if not is_zest_compatible(manifest, zest_version):
        raise OtaError(
            "{} требует Zest/CircuitPython >= {} (текущая {}); "
            "FedyaOS {} рассчитана на CircuitPython 10.x".format(
                path,
                manifest.get("min_zest_version"),
                zest_version,
                FEDYAOS_VERSION,
            )
        )

    try:
        removed = cleanup_temporaries(base_dir=base_dir, logger=ctx.log)
        if removed:
            ctx.log.debug("Очистка завершена: {} tmp-файлов", removed)
    except Exception as error:
        # Очистка best-effort не должна препятствовать загрузке.
        log_exception(ctx.log, "Не удалось полностью очистить .tmp", error)

    return FedyaOS(
        ctx, manifest=manifest, base_dir=base_dir, zest_version=zest_version
    )


def boot(
    manifest_path=MANIFEST_FILE,
    base_dir="",
    zest_version=None,
    logger=None,
    config=None,
):
    """Создать и запустить инициализацию ядра (без входа в ``ctx.run``)."""
    kernel = create_kernel(
        manifest_path=manifest_path,
        base_dir=base_dir,
        zest_version=zest_version,
        logger=logger,
        config=config,
    )
    try:
        kernel.start()
    except Exception:
        try:
            kernel.ctx.shutdown()
        finally:
            kernel.close()
        raise
    return kernel
