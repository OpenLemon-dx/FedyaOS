"""Загрузчик и изолятор плагинов FedyaOS в ``/plugins/<plugin_id>/``.

Плагин поставляется с ``plugin.json`` и ``main.py``, экспортирующим
``setup(ctx)``. Отключённые плагины не импортируются и даже их манифест не
читается, если решение об отключении уже записано в ``plugins_state.json``.
"""

import gc
import json
import os
import sys

from fedyalib import (
    PLUGINS_STATE_FILE,
    STANDARD_EVENTS,
    compare_versions,
    is_compatible,
    is_zest_compatible,
)

from . import DEFAULT_PLUGINS_DIR
from . import __version__ as FEDYAOS_VERSION
from . import _as_bool, _error_text, _join_path
from .compat import log_exception

PLUGIN_MANIFEST_FILE = "plugin.json"
PLUGIN_ENTRY_FILE = "main.py"

STATUS_LOADED = "loaded"
STATUS_DISABLED = "disabled"
STATUS_BROKEN = "broken"
STATUS_INCOMPATIBLE = "incompatible"

PLUGIN_STATUSES = (
    STATUS_LOADED,
    STATUS_DISABLED,
    STATUS_BROKEN,
    STATUS_INCOMPATIBLE,
)

MAX_PLUGIN_ID_LENGTH = 48
MAX_MANIFEST_BYTES = 16384
MAX_ENTRY_BYTES = 262144
DEFAULT_FAILURE_FLUSH_INTERVAL = 10

_REQUIRED_FIELDS = ("id", "name", "version")
_MISSING = object()

# Обычно на устройстве существует один менеджер. Реестр нужен только для
# необязательного helper'а get_plugin_manager(ctx) и очищается в close().
_MANAGERS = []


class PluginError(Exception):
    """Ошибка манифеста, загрузки или жизненного цикла плагина."""


class _PluginRecord(object):
    """Компактная запись только о загруженном плагине."""

    __slots__ = ("plugin_id", "path", "manifest", "module", "subscriptions")

    def __init__(self, plugin_id, path, manifest, module):
        self.plugin_id = plugin_id
        self.path = path
        self.manifest = manifest
        self.module = module
        self.subscriptions = ()


def get_plugin_manager(ctx):
    """Вернуть активный ``PluginManager`` для ``ctx``.

    Плагину обычно достаточно публичного API ``ctx``. Эта функция нужна лишь
    для необязательной обёртки ``manager.guard(plugin_id, handler)``, которая
    дополнительно считает runtime-сбои конкретного плагина.
    """
    found = None
    for registered_ctx, manager in _MANAGERS:
        if registered_ctx is ctx:
            found = manager
    if found is None:
        raise PluginError("для ctx не зарегистрирован активный PluginManager")
    return found


def is_valid_plugin_id(plugin_id):
    """Проверить безопасный flat/lower_snake_case идентификатор плагина."""
    if not isinstance(plugin_id, str):
        return False
    if not plugin_id or len(plugin_id) > MAX_PLUGIN_ID_LENGTH:
        return False
    first = plugin_id[0]
    if first < "a" or first > "z":
        return False
    for char in plugin_id:
        if not ("a" <= char <= "z" or "0" <= char <= "9" or char == "_"):
            return False
    return True


def _is_directory(path):
    try:
        return bool(os.stat(path)[0] & 0x4000)
    except OSError:
        return False


class PluginManager(object):
    """Управление состоянием, загрузкой и выгрузкой плагинов FedyaOS.

    :param ctx: ``FedyaContext`` текущей ОС
    :param base_dir: корень CIRCUITPY (``""`` по умолчанию)
    :param plugins_dir: имя каталога плагинов относительно ``base_dir``
    :param zest_version: версия Zest или ``None``, если она неизвестна
    :param tracked_events: дополнительные события ОС, подписки на которые
        нужно автоматически снимать при выгрузке/сбое ``setup``
    :param failure_flush_interval: как часто сбрасывать счётчики runtime-сбоев
        на flash; ``0`` — только при явном ``flush()``/``close()``
    """

    def __init__(
        self,
        ctx,
        base_dir="",
        plugins_dir=DEFAULT_PLUGINS_DIR,
        zest_version=None,
        tracked_events=None,
        failure_flush_interval=DEFAULT_FAILURE_FLUSH_INTERVAL,
    ):
        for registered_ctx, _manager in _MANAGERS:
            if registered_ctx is ctx:
                raise PluginError("для ctx уже существует PluginManager")

        self.ctx = ctx
        self.base_dir = str(base_dir).rstrip("/") if base_dir else ""
        self.plugins_path = _join_path(self.base_dir, plugins_dir)
        self.zest_version = str(zest_version).strip() if zest_version else None

        events = list(STANDARD_EVENTS)
        for name in tracked_events or ():
            if name not in events:
                events.append(name)
        self._tracked_events = tuple(events)

        try:
            self.failure_flush_interval = int(failure_flush_interval)
        except (TypeError, ValueError):
            self.failure_flush_interval = DEFAULT_FAILURE_FLUSH_INTERVAL
        if self.failure_flush_interval < 0:
            self.failure_flush_interval = 0

        self._loaded = {}
        self._state = {}
        self._pending = {}
        self._state_loaded = False
        self._closed = False
        _MANAGERS.append((ctx, self))

    # ------------------------------------------------------------------
    # Плоское состояние plugins_state.json
    # ------------------------------------------------------------------

    @staticmethod
    def _key(plugin_id, field):
        return "{}_{}".format(plugin_id, field)

    def _ensure_state(self):
        if self._state_loaded:
            return
        data = self.ctx.config.read_json(PLUGINS_STATE_FILE, {})
        if not isinstance(data, dict):
            self.ctx.log.warning("{} не является JSON-объектом", PLUGINS_STATE_FILE)
            data = {}
        self._state = data
        self._state_loaded = True

    def _failures(self, plugin_id):
        self._ensure_state()
        value = self._state.get(self._key(plugin_id, "failures"), 0)
        try:
            count = int(value)
        except (TypeError, ValueError):
            count = 0
        return count if count > 0 else 0

    def _change_state(
        self,
        plugin_id,
        enabled=None,
        status=None,
        failures=None,
        error=None,
        save=True,
    ):
        """Изменить только ключи одного плагина и при необходимости сохранить."""
        self._ensure_state()
        values = (
            ("enabled", enabled),
            ("status", status),
            ("failures", failures),
            ("error", error),
        )
        changed = False
        for field, value in values:
            if value is None:
                continue
            key = self._key(plugin_id, field)
            if self._state.get(key, _MISSING) != value:
                self._state[key] = value
                self._pending[key] = value
                changed = True
        if save and changed:
            self.flush()

    def flush(self):
        """Атомарно записать накопленные поля через ``ConfigManager``."""
        self._ensure_state()
        if not self._pending:
            return True
        try:
            saved = self.ctx.config.update_json(PLUGINS_STATE_FILE, self._pending)
        except Exception as error:  # запись на flash не должна ронять цикл
            log_exception(
                self.ctx.log,
                "Не удалось сохранить {}",
                error,
                PLUGINS_STATE_FILE,
            )
            return False
        if isinstance(saved, dict):
            self._state = saved
        self._pending.clear()
        return True

    def get_state(self, plugin_id):
        """Вернуть копию состояния плагина в удобном для чтения виде."""
        if not is_valid_plugin_id(plugin_id):
            raise PluginError("недопустимый plugin_id: {!r}".format(plugin_id))
        self._ensure_state()
        enabled_value = self._state.get(self._key(plugin_id, "enabled"), False)
        status = self._state.get(self._key(plugin_id, "status"), STATUS_DISABLED)
        if status not in PLUGIN_STATUSES:
            status = STATUS_DISABLED
        return {
            "enabled": _as_bool(enabled_value, False),
            "status": status,
            "failures": self._failures(plugin_id),
            "error": str(self._state.get(self._key(plugin_id, "error"), "")),
        }

    # ------------------------------------------------------------------
    # Манифест и совместимость
    # ------------------------------------------------------------------

    def _plugin_path(self, plugin_id):
        return self.plugins_path + "/" + plugin_id

    def _read_manifest(self, plugin_id):
        plugin_path = self._plugin_path(plugin_id)
        manifest_path = plugin_path + "/" + PLUGIN_MANIFEST_FILE
        try:
            size = os.stat(manifest_path)[6]
        except OSError as error:
            raise PluginError(
                "нет {}: {}".format(PLUGIN_MANIFEST_FILE, error)
            )
        if size > MAX_MANIFEST_BYTES:
            raise PluginError(
                "{} превышает {} байт".format(PLUGIN_MANIFEST_FILE, MAX_MANIFEST_BYTES)
            )
        try:
            with open(manifest_path, "r") as handle:
                manifest = json.load(handle)
        except OSError as error:
            raise PluginError("не читается plugin.json: {}".format(error))
        except ValueError as error:
            raise PluginError("невалидный plugin.json: {}".format(error))

        if not isinstance(manifest, dict):
            raise PluginError("plugin.json должен быть JSON-объектом")
        for field in _REQUIRED_FIELDS:
            value = manifest.get(field)
            if not isinstance(value, str) or not value.strip():
                raise PluginError(
                    "plugin.json: поле {!r} должно быть непустой строкой".format(field)
                )
        if manifest["id"] != plugin_id:
            raise PluginError(
                "id {!r} не совпадает с каталогом {!r}".format(
                    manifest["id"], plugin_id
                )
            )
        if "enabled_by_default" in manifest and not isinstance(
            manifest["enabled_by_default"], bool
        ):
            raise PluginError("enabled_by_default должен быть true/false")
        for field in (
            "min_fedya_os",
            "min_zest",
            "min_circuitpython",
            "min_fedyalib_version",
        ):
            if field in manifest:
                value = manifest[field]
                if not isinstance(value, str) or not value.strip():
                    raise PluginError("{} должен быть непустой строкой".format(field))
        return manifest

    def _compatibility_error(self, manifest):
        required_os = manifest.get("min_fedya_os")
        if required_os and compare_versions(required_os, FEDYAOS_VERSION) > 0:
            return "требуется FedyaOS >= {} (ядро {})".format(
                required_os, FEDYAOS_VERSION
            )
        if not is_compatible(manifest):
            return "требуется более новая fedyalib"
        # Zest — форк CircuitPython, поэтому плагин может объявить нижнюю
        # границу как ``min_zest`` (рекомендуется), так и ``min_circuitpython``.
        # Оба поля проверяются одним контрактом fedyalib.
        for field in ("min_zest", "min_circuitpython"):
            required_zest = manifest.get(field)
            if not required_zest:
                continue
            zest_manifest = {"min_zest_version": required_zest}
            if not is_zest_compatible(zest_manifest, self.zest_version):
                return "требуется Zest/CircuitPython >= {} (текущая {})".format(
                    required_zest, self.zest_version
                )
        return ""

    # ------------------------------------------------------------------
    # Импорт main.py и отслеживание подписок
    # ------------------------------------------------------------------

    def _import_main(self, plugin_id):
        plugin_path = self._plugin_path(plugin_id)
        entry_path = plugin_path + "/" + PLUGIN_ENTRY_FILE
        try:
            stat_result = os.stat(entry_path)
        except OSError as error:
            raise PluginError("нет main.py: {}".format(error))
        if stat_result[0] & 0x4000:
            raise PluginError("main.py является каталогом")
        if stat_result[6] > MAX_ENTRY_BYTES:
            raise PluginError(
                "main.py превышает {} байт".format(MAX_ENTRY_BYTES)
            )

        # В CircuitPython каталог без __init__.py не гарантированно является
        # namespace package. Поэтому main.py импортируется через временный
        # sys.path, а общее имя "main" всегда восстанавливается/удаляется.
        old_path = sys.path[:]
        previous_main = sys.modules.get("main", _MISSING)
        if previous_main is not _MISSING:
            try:
                del sys.modules["main"]
            except KeyError:
                pass
        sys.path.insert(0, plugin_path)
        try:
            module = __import__("main")
            actual = str(getattr(module, "__file__", "")).replace("\\", "/")
            expected = entry_path.replace("\\", "/")
            if not actual or (
                actual != expected
                and not actual.endswith("/" + expected.lstrip("/"))
            ):
                raise PluginError(
                    "импортирован чужой main.py: {}".format(actual or "<frozen>")
                )
            return module
        finally:
            sys.path[:] = old_path
            try:
                del sys.modules["main"]
            except KeyError:
                pass
            if previous_main is not _MISSING:
                sys.modules["main"] = previous_main

    def _snapshot_handlers(self):
        snapshot = {}
        for name in self._tracked_events:
            handlers = self.ctx.handlers(name)
            if handlers:
                snapshot[name] = handlers
        return snapshot

    def _new_handlers(self, snapshot):
        added = []
        for name in self._tracked_events:
            previous = snapshot.get(name, ())
            for handler in self.ctx.handlers(name):
                if handler not in previous:
                    added.append((name, handler))
        return tuple(added)

    def _release_record(self, record, call_teardown=True):
        module = record.module
        if call_teardown and module is not None:
            teardown = getattr(module, "teardown", None)
            if callable(teardown):
                # ctx.call логирует traceback и возвращает False; выгрузка всё
                # равно продолжится, включая снятие известных подписок.
                self.ctx.call(teardown, self.ctx)
        for name, handler in record.subscriptions:
            try:
                self.ctx.off(name, handler)
            except Exception as error:
                log_exception(
                    self.ctx.log,
                    "Плагин {}: не удалось отписать {}",
                    error,
                    record.plugin_id,
                    name,
                )
        record.subscriptions = ()
        record.module = None
        record.manifest = None

    # ------------------------------------------------------------------
    # Загрузка/выгрузка
    # ------------------------------------------------------------------

    def load_all(self):
        """Загрузить все разрешённые плагины в алфавитном порядке каталогов.

        :return: dict со списками id по статусам ``loaded``, ``disabled``,
            ``broken`` и ``incompatible``
        """
        report = {
            STATUS_LOADED: [],
            STATUS_DISABLED: [],
            STATUS_BROKEN: [],
            STATUS_INCOMPATIBLE: [],
        }
        if self._closed:
            raise PluginError("PluginManager уже закрыт")
        self._ensure_state()
        try:
            entries = sorted(os.listdir(self.plugins_path or "/"))
        except OSError:
            self.ctx.log.info("Каталог плагинов не найден: {}", self.plugins_path)
            return report

        for entry in entries:
            if entry.startswith("."):
                continue
            plugin_path = self.plugins_path + "/" + entry
            if not _is_directory(plugin_path):
                continue
            if not is_valid_plugin_id(entry):
                self.ctx.log.error(
                    "Плагин {} пропущен: id должен быть lower_snake_case", entry
                )
                report[STATUS_BROKEN].append(entry)
                continue
            status = self._load_one(entry)
            report[status].append(entry)
        gc.collect()
        return report

    def _load_one(self, plugin_id):
        if plugin_id in self._loaded:
            return STATUS_LOADED
        if self._closed:
            raise PluginError("PluginManager уже закрыт")
        self._ensure_state()

        enabled_key = self._key(plugin_id, "enabled")
        explicit_enabled = None
        if enabled_key in self._state:
            explicit_enabled = _as_bool(self._state[enabled_key], False)

        # Явно выключенный код не импортируется и его файлы не читаются.
        if explicit_enabled is False:
            previous_status = self._state.get(
                self._key(plugin_id, "status"), STATUS_DISABLED
            )
            if previous_status == STATUS_BROKEN:
                self._change_state(plugin_id, enabled=False)
                return STATUS_BROKEN
            self._change_state(
                plugin_id,
                enabled=False,
                status=STATUS_DISABLED,
                failures=self._failures(plugin_id),
                error="",
            )
            self.ctx.log.info("Плагин {} выключен", plugin_id)
            return STATUS_DISABLED

        record = None
        snapshot = None
        try:
            manifest = self._read_manifest(plugin_id)
            enabled = (
                explicit_enabled
                if explicit_enabled is not None
                else _as_bool(manifest.get("enabled_by_default"), False)
            )
            if not enabled:
                self._change_state(
                    plugin_id,
                    enabled=False,
                    status=STATUS_DISABLED,
                    failures=self._failures(plugin_id),
                    error="",
                )
                self.ctx.log.info("Плагин {} выключен манифестом", plugin_id)
                return STATUS_DISABLED

            incompatible = self._compatibility_error(manifest)
            if incompatible:
                # Сохраняем пожелание enabled=True: после обновления ОС/Zest
                # плагин сможет загрузиться без ручного включения заново.
                self._change_state(
                    plugin_id,
                    enabled=True,
                    status=STATUS_INCOMPATIBLE,
                    failures=self._failures(plugin_id),
                    error=incompatible,
                )
                self.ctx.log.warning(
                    "Плагин {} несовместим: {}", plugin_id, incompatible
                )
                return STATUS_INCOMPATIBLE

            gc.collect()
            module = self._import_main(plugin_id)
            setup = getattr(module, "setup", None)
            if not callable(setup):
                raise PluginError("main.py не содержит callable setup(ctx)")

            record = _PluginRecord(
                plugin_id, self._plugin_path(plugin_id), manifest, module
            )
            snapshot = self._snapshot_handlers()
            try:
                # Прямой вызов пользовательского кода разрешён только внутри
                # такой изолирующей пары try/except (а не ctx.call, чтобы
                # сохранить сам объект ошибки для plugins_state.json).
                setup(self.ctx)
            except Exception:
                record.subscriptions = self._new_handlers(snapshot)
                self._release_record(record)
                record = None
                raise

            record.subscriptions = self._new_handlers(snapshot)
            self._loaded[plugin_id] = record
            self._change_state(
                plugin_id,
                enabled=True,
                status=STATUS_LOADED,
                failures=self._failures(plugin_id),
                error="",
            )
            self.ctx.log.info(
                "Плагин {} v{} загружен", plugin_id, manifest.get("version")
            )
            return STATUS_LOADED
        except Exception as error:
            if record is not None:
                if snapshot is not None:
                    record.subscriptions = self._new_handlers(snapshot)
                self._release_record(record)
                record = None
            log_exception(
                self.ctx.log,
                "Плагин {} сломан при старте и будет отключён",
                error,
                plugin_id,
            )
            self._change_state(
                plugin_id,
                enabled=False,
                status=STATUS_BROKEN,
                failures=self._failures(plugin_id) + 1,
                error=_error_text(error),
            )
            return STATUS_BROKEN
        finally:
            record = None
            snapshot = None
            gc.collect()

    def load_plugin(self, plugin_id):
        """Загрузить один плагин; вернуть ``True`` только при успехе."""
        if not is_valid_plugin_id(plugin_id):
            self.ctx.log.error("Недопустимый plugin_id: {!r}", plugin_id)
            return False
        return self._load_one(plugin_id) == STATUS_LOADED

    def _unload(self, plugin_id):
        record = self._loaded.pop(plugin_id, None)
        if record is None:
            return False
        self._release_record(record)
        gc.collect()
        return True

    def unload(self, plugin_id, disable=True):
        """Выгрузить плагин и по умолчанию сохранить его выключенным."""
        if not is_valid_plugin_id(plugin_id):
            raise PluginError("недопустимый plugin_id: {!r}".format(plugin_id))
        unloaded = self._unload(plugin_id)
        if disable:
            self._change_state(
                plugin_id,
                enabled=False,
                status=STATUS_DISABLED,
                error="",
            )
        else:
            self.flush()
        return unloaded

    def set_enabled(self, plugin_id, enabled):
        """Включить/выключить плагин без прямой правки защищённого JSON."""
        if not is_valid_plugin_id(plugin_id):
            raise PluginError("недопустимый plugin_id: {!r}".format(plugin_id))
        if self._closed:
            raise PluginError("PluginManager уже закрыт")
        if not enabled:
            self._unload(plugin_id)
            self._change_state(
                plugin_id,
                enabled=False,
                status=STATUS_DISABLED,
                error="",
            )
            return True
        if plugin_id in self._loaded:
            return True
        # Явное повторное включение — новая попытка с чистого счётчика.
        self._change_state(
            plugin_id,
            enabled=True,
            status=STATUS_DISABLED,
            failures=0,
            error="",
        )
        return self._load_one(plugin_id) == STATUS_LOADED

    def enable(self, plugin_id):
        return self.set_enabled(plugin_id, True)

    def disable(self, plugin_id):
        return self.set_enabled(plugin_id, False)

    def is_loaded(self, plugin_id):
        return plugin_id in self._loaded

    def loaded_plugins(self):
        """Вернуть tuple id загруженных плагинов (без хранения лишней копии)."""
        return tuple(self._loaded.keys())

    # ------------------------------------------------------------------
    # Runtime-сбои (необязательная обёртка поверх изоляции fedyalib)
    # ------------------------------------------------------------------

    def record_failure(self, plugin_id, error=None, save=False):
        """Увеличить счётчик сбоев плагина и вернуть новое значение.

        Обычная запись откладывается до N-го сбоя или ``close()``, чтобы не
        изнашивать flash на каждом ошибочном событии. Статус загруженного
        плагина из-за runtime-ошибки автоматически не меняется.
        """
        if not is_valid_plugin_id(plugin_id):
            raise PluginError("недопустимый plugin_id: {!r}".format(plugin_id))
        count = self._failures(plugin_id) + 1
        message = _error_text(error) if error is not None else None
        self._change_state(
            plugin_id,
            failures=count,
            error=message,
            save=False,
        )
        should_flush = save or (
            self.failure_flush_interval > 0
            and count % self.failure_flush_interval == 0
        )
        if should_flush:
            self.flush()
        return count

    def guard(self, plugin_id, handler):
        """Обернуть ``handler(event)`` для логирования и учёта его сбоев.

        ``fedyalib`` сама изолирует обработчики, зарегистрированные напрямую
        через ``ctx.on``, но не сообщает ОС, какому плагину принадлежал код.
        Эта добровольная обёртка добавляет атрибуцию и счётчик, не меняя API
        ``FedyaContext``.
        """
        if not is_valid_plugin_id(plugin_id):
            raise PluginError("недопустимый plugin_id: {!r}".format(plugin_id))
        if not callable(handler):
            raise TypeError("handler должен быть callable")
        manager = self

        def _guarded(event):
            try:
                handler(event)
            except Exception as error:
                manager.record_failure(plugin_id, error)
                log_exception(
                    manager.ctx.log,
                    "Плагин {}: ошибка обработчика события {}",
                    error,
                    plugin_id,
                    event.name,
                )

        return _guarded

    def close(self):
        """Выгрузить все модули, сохранить счётчики и освободить ссылки.

        Вызывать **после** ``ctx.shutdown()``: тогда плагины сначала получат
        стандартное событие ``shutdown``, а затем их ``teardown(ctx)``.
        Пользовательское решение ``enabled`` при штатном завершении не меняется.
        """
        if self._closed:
            return
        for plugin_id in list(self._loaded.keys()):
            self._unload(plugin_id)
        self.flush()
        for index in range(len(_MANAGERS) - 1, -1, -1):
            if _MANAGERS[index][1] is self:
                del _MANAGERS[index]
        self._closed = True
        gc.collect()
