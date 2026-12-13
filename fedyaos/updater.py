"""Высокоуровневая OTA-политика FedyaOS поверх примитивов ``fedyalib.ota``.

Удалённый ``update.json`` — это поля ``os.json`` плюс список ``files`` вида
``[{"url": "...", "path": "fedyaos/kernel.py"}, ...]``. Пакет обязан
содержать новый ``os.json``; он применяется последним как маркер версии.
"""

import gc
import os
import time

from fedyalib import (
    MANIFEST_FILE,
    NET_CONNECTED,
    NET_CONNECTING,
    NET_DISCONNECTED,
    NET_STATES,
    NET_STATUS,
    RESERVED_FILES,
    TICK,
    UPDATE_AVAILABLE,
    OtaError,
    apply_staged,
    check_update,
    cleanup_stale_tmp,
    fetch_remote_manifest,
    is_compatible,
    is_reserved,
    is_zest_compatible,
    load_manifest,
    stage_files,
)

from .compat import log_exception
from . import (
    EVENT_UPDATE_APPLIED_SUFFIX,
    EVENT_UPDATE_CHECK_SUFFIX,
    EVENT_UPDATE_ERROR_SUFFIX,
    EVENT_UPDATE_INSTALL_SUFFIX,
    _as_bool,
    _error_text,
    _join_path,
    event_name,
    resolve_zest_version,
)

DEFAULT_MANIFEST_PATH = "update.json"
DEFAULT_UPDATE_INTERVAL = 21600.0
DEFAULT_RETRY_INTERVAL = 900.0
DEFAULT_MAX_FILE_BYTES = 1048576
DEFAULT_MAX_TOTAL_BYTES = 4194304
MAX_UPDATE_FILES = 128
MAX_URL_LENGTH = 2048
MAX_DEST_LENGTH = 240
MAX_DESCRIPTION_LENGTH = 512

_REQUIRED_MANIFEST_FIELDS = ("name", "os_id", "version")
# ``~`` запрещён дополнительно: на FAT короткое 8.3-имя вида SETTIN~1.TOM
# не должно обходить защиту длинного имени settings.toml.
_FORBIDDEN_PATH_CHARS = '<>"|?*~'
_RESERVED_LOWER = tuple(name.lower() for name in RESERVED_FILES)


def _is_directory(path):
    try:
        return bool(os.stat(path)[0] & 0x4000)
    except OSError:
        return False


def _is_absolute_url(value):
    return value.startswith("https://") or value.startswith("http://")


def _float_setting(value, default, minimum=0.0):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    # NaN не равно самому себе; бесконечность отсекается верхней проверкой
    # только там, где у настройки есть естественный разумный предел.
    if number != number or number == float("inf") or number < minimum:
        return default
    return number


def _int_setting(value, default):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def _safe_relative_path(path):
    """Проверить путь назначения OTA до любого обращения к сети/диску."""
    if not isinstance(path, str) or not path or path != path.strip():
        raise OtaError("OTA path должен быть непустой относительной строкой")
    if len(path) > MAX_DEST_LENGTH:
        raise OtaError("OTA path слишком длинный: {}".format(path))
    if path.startswith("/") or "\\" in path or ":" in path:
        raise OtaError("OTA path должен быть относительным POSIX-путём: {}".format(path))
    lowered_path = path.lower()
    if lowered_path.endswith(".tmp") or lowered_path.endswith(".bak"):
        raise OtaError("OTA path не должен вести в .tmp/.bak: {}".format(path))
    for char in path:
        if ord(char) < 32 or char in _FORBIDDEN_PATH_CHARS:
            raise OtaError("Недопустимый символ в OTA path: {}".format(path))

    parts = path.split("/")
    for part in parts:
        if not part or part in (".", ".."):
            raise OtaError("Обход каталога в OTA path запрещён: {}".format(path))
        if len(part) > 255 or part.endswith(" ") or part.endswith("."):
            raise OtaError("Некорректный сегмент OTA path: {}".format(path))
        # FAT case-insensitive: SETTINGS.TOML указывает на тот же файл, что и
        # settings.toml. Проверяем каждый сегмент также в нижнем регистре.
        if part in RESERVED_FILES or part.lower() in _RESERVED_LOWER:
            raise OtaError("Зарезервированный файл в OTA path: {}".format(path))
    if is_reserved(path):
        raise OtaError("Зарезервированный файл в OTA path: {}".format(path))
    return path


def _ensure_parent_dirs(path):
    """Создать отсутствующие родительские каталоги для нового файла пакета."""
    absolute = path.startswith("/")
    parts = path.split("/")
    prefix = "/" if absolute else ""
    for part in parts[:-1]:
        if not part:
            continue
        if prefix and prefix != "/":
            prefix = prefix + "/" + part
        elif prefix == "/":
            prefix = "/" + part
        else:
            prefix = part
        if _is_directory(prefix):
            continue
        try:
            os.mkdir(prefix)
        except OSError as error:
            if not _is_directory(prefix):
                raise OtaError(
                    "не удалось создать каталог {}: {}".format(prefix, error)
                )


def _remove_staged(staged):
    """Best-effort удаление только проверенных временных OTA-файлов."""
    for tmp, _dest in staged:
        try:
            os.remove(tmp)
        except OSError:
            pass


def cleanup_temporaries(base_dir="", logger=None):
    """Удалить осиротевшие ``*.tmp`` в корне и рабочих каталогах ОС.

    Используется только публичный ``fedyalib.cleanup_stale_tmp``. Файлы
    ``*.bak`` намеренно сохраняются для ручного восстановления после потери
    питания в короткой фазе применения обновления.

    :return: общее число удалённых временных файлов
    """
    directories = [
        str(base_dir).rstrip("/") if base_dir else "",
        _join_path(base_dir, "fedyaos"),
        _join_path(base_dir, "plugins"),
    ]
    plugins_path = directories[2]
    try:
        entries = os.listdir(plugins_path or "/")
    except OSError:
        entries = ()
    for entry in entries:
        if entry.startswith("."):
            continue
        path = plugins_path + "/" + entry if plugins_path else entry
        if _is_directory(path):
            directories.append(path)

    removed_count = 0
    for directory in directories:
        removed = cleanup_stale_tmp(base_dir=directory, logger=logger)
        removed_count += len(removed)
    return removed_count


class Updater(object):
    """Проверка, публикация и двухфазная установка обновлений FedyaOS.

    Публичные ``check_for_update()`` и ``install()`` бросают ``OtaError`` /
    ``NetworkError`` вызывающему коду. Обработчики событий используют безопасные
    обёртки, логируют traceback и публикуют ``<os_id>:update_error``.
    """

    __slots__ = (
        "ctx",
        "base_dir",
        "zest_version",
        "manifest_path",
        "max_file_bytes",
        "max_total_bytes",
        "enabled",
        "check_on_start",
        "interval",
        "retry_interval",
        "auto_install",
        "check_event",
        "install_event",
        "applied_event",
        "error_event",
        "_configured",
        "_subscriptions",
        "_busy",
        "_network_state",
        "_next_check",
        "_last_check",
        "_last_result",
        "_pending_manifest",
        "_pending_files",
        "_announced_version",
        "_installed_version",
    )

    def __init__(
        self,
        ctx,
        base_dir="",
        zest_version=None,
        manifest_path=None,
        enabled=None,
        check_on_start=None,
        interval=None,
        retry_interval=None,
        auto_install=None,
        max_file_bytes=None,
        max_total_bytes=None,
    ):
        self.ctx = ctx
        self.base_dir = str(base_dir).rstrip("/") if base_dir else ""
        self.zest_version = str(zest_version).strip() if zest_version else None
        self.manifest_path = manifest_path
        self.enabled = enabled
        self.check_on_start = check_on_start
        self.interval = interval
        self.retry_interval = retry_interval
        self.auto_install = auto_install
        self.max_file_bytes = max_file_bytes
        self.max_total_bytes = max_total_bytes

        self.check_event = event_name(ctx.os_id, EVENT_UPDATE_CHECK_SUFFIX)
        self.install_event = event_name(ctx.os_id, EVENT_UPDATE_INSTALL_SUFFIX)
        self.applied_event = event_name(ctx.os_id, EVENT_UPDATE_APPLIED_SUFFIX)
        self.error_event = event_name(ctx.os_id, EVENT_UPDATE_ERROR_SUFFIX)

        self._configured = False
        self._subscriptions = []
        self._busy = False
        self._network_state = None
        self._next_check = None
        self._last_check = None
        self._last_result = None
        self._pending_manifest = None
        self._pending_files = None
        self._announced_version = None
        self._installed_version = None

    @property
    def busy(self):
        return self._busy

    @property
    def installed_version(self):
        """Версия, применённая в этом запуске и ожидающая перезагрузки."""
        return self._installed_version

    @property
    def last_result(self):
        """Копия последнего результата проверки или ``None``."""
        return dict(self._last_result) if self._last_result is not None else None

    def _configure(self):
        if self._configured:
            return
        cfg = self.ctx.config

        if self.zest_version is None:
            # settings.toml/user_config.json → env → sys.implementation.version.
            self.zest_version = resolve_zest_version(None, cfg)
        if self.manifest_path is None:
            self.manifest_path = cfg.get(
                "update_manifest_path", DEFAULT_MANIFEST_PATH
            )
        self.manifest_path = str(
            self.manifest_path or DEFAULT_MANIFEST_PATH
        ).strip()
        for char in self.manifest_path:
            if ord(char) < 32 or char.isspace():
                raise OtaError("update_manifest_path содержит пробел/символ")
        if (
            "://" in self.manifest_path
            and not _is_absolute_url(self.manifest_path)
        ):
            raise OtaError("update_manifest_path поддерживает только HTTP(S)")

        if self.enabled is None:
            self.enabled = _as_bool(cfg.get("update_enabled", False), False)
        else:
            self.enabled = _as_bool(self.enabled, False)
        if self.check_on_start is None:
            self.check_on_start = _as_bool(
                cfg.get("update_check_on_start", True), True
            )
        else:
            self.check_on_start = _as_bool(self.check_on_start, True)
        if self.auto_install is None:
            self.auto_install = _as_bool(
                cfg.get("update_auto_install", False), False
            )
        else:
            self.auto_install = _as_bool(self.auto_install, False)

        if self.interval is None:
            self.interval = _float_setting(
                cfg.get("update_interval", DEFAULT_UPDATE_INTERVAL),
                DEFAULT_UPDATE_INTERVAL,
            )
        else:
            self.interval = _float_setting(
                self.interval, DEFAULT_UPDATE_INTERVAL
            )
        if self.interval > 0 and self.interval < 1.0:
            self.interval = 1.0

        if self.retry_interval is None:
            self.retry_interval = _float_setting(
                cfg.get("update_retry_interval", DEFAULT_RETRY_INTERVAL),
                DEFAULT_RETRY_INTERVAL,
                minimum=1.0,
            )
        else:
            self.retry_interval = _float_setting(
                self.retry_interval, DEFAULT_RETRY_INTERVAL, minimum=1.0
            )

        if self.max_file_bytes is None:
            self.max_file_bytes = _int_setting(
                cfg.get("update_max_file_bytes", DEFAULT_MAX_FILE_BYTES),
                DEFAULT_MAX_FILE_BYTES,
            )
        else:
            self.max_file_bytes = _int_setting(
                self.max_file_bytes, DEFAULT_MAX_FILE_BYTES
            )
        if self.max_total_bytes is None:
            self.max_total_bytes = _int_setting(
                cfg.get("update_max_total_bytes", DEFAULT_MAX_TOTAL_BYTES),
                DEFAULT_MAX_TOTAL_BYTES,
            )
        else:
            self.max_total_bytes = _int_setting(
                self.max_total_bytes, DEFAULT_MAX_TOTAL_BYTES
            )
        self._configured = True

    # ------------------------------------------------------------------
    # События и расписание
    # ------------------------------------------------------------------

    def _subscribe(self, name, handler):
        registered = self.ctx.on(name, handler)
        self._subscriptions.append((name, registered))

    def start(self):
        """Зарегистрировать системные OTA-хуки без немедленного HTTP-запроса."""
        self._configure()
        if self._subscriptions:
            return
        self._subscribe(TICK, self._on_tick)
        self._subscribe(NET_STATUS, self._on_net_status)
        self._subscribe(self.check_event, self._on_check_event)
        self._subscribe(self.install_event, self._on_install_event)

        if self.enabled and self.check_on_start and self._last_check is None:
            self._next_check = 0.0
        elif self.enabled and self.interval > 0:
            self._next_check = time.monotonic() + self.interval
        else:
            self._next_check = None

        if (
            self.enabled
            and not _is_absolute_url(self.manifest_path)
            and not self.ctx.config.api_base_url
        ):
            self.ctx.log.warning(
                "OTA включено, но api_base_url не настроен; HTTP ожидает конфигурации"
            )

    def close(self):
        """Снять OTA-подписки и освободить кэш удалённого манифеста."""
        for name, handler in self._subscriptions:
            self.ctx.off(name, handler)
        self._subscriptions = []
        self._next_check = None
        self._pending_manifest = None
        self._pending_files = None

    def _on_net_status(self, event):
        state = event.get("state")
        self._network_state = state if state in NET_STATES else None
        if (
            state == NET_CONNECTED
            and self.enabled
            and self.check_on_start
            and self._last_check is None
            and self._installed_version is None
        ):
            self._next_check = 0.0

    def _on_tick(self, event):
        if (
            not self.enabled
            or self._busy
            or self._next_check is None
            or self._installed_version is not None
        ):
            return
        now = event.get("monotonic")
        if now is None:
            now = time.monotonic()
        if now < self._next_check:
            return
        if self._network_state in (NET_DISCONNECTED, NET_CONNECTING):
            return

        # Снимаем расписание до блокирующего HTTP, чтобы реентерабельный tick
        # не мог запустить вторую проверку.
        self._next_check = None
        result = self._safe_check(install=self.auto_install)
        if not self.enabled or self._installed_version is not None:
            return
        successful = result is not None and result.get("reason") != "not_configured"
        if successful:
            delay = self.interval
        elif self.interval > 0:
            delay = self.retry_interval
        else:
            # interval=0 — строго одноразовая стартовая проверка + ручные
            # команды, без скрытого периодического retry после ошибки.
            delay = 0
        if delay > 0:
            self._next_check = time.monotonic() + delay

    def _on_check_event(self, event):
        requested_install = _as_bool(event.get("install", False), False)
        self._safe_check(install=requested_install or self.auto_install)

    def _on_install_event(self, _event):
        try:
            self.install()
        except Exception as error:
            self._report_error("install", error)

    def _report_error(self, operation, error):
        log_exception(self.ctx.log, "Ошибка OTA, операция {}", error, operation)
        self.ctx.emit(
            self.error_event,
            {"operation": operation, "error": _error_text(error)},
            source=self.ctx.os_id,
        )

    def _safe_check(self, install=False):
        try:
            result = self.check_for_update()
        except Exception as error:
            self._report_error("check", error)
            return None
        if (
            install
            and result.get("available")
            and self._installed_version is None
        ):
            try:
                self.install()
            except Exception as error:
                self._report_error("install", error)
                return None
        return result

    # ------------------------------------------------------------------
    # Манифест и проверка обновления
    # ------------------------------------------------------------------

    def _base_result(self, reason, latest=None):
        current = str(self.ctx.os_version)
        return {
            "available": False,
            "compatible": True,
            "zest_compatible": True,
            "current": current,
            "latest": current if latest is None else str(latest),
            "description": "",
            "reason": reason,
            "restart_required": self._installed_version is not None,
        }

    def _clear_pending(self):
        self._pending_manifest = None
        self._pending_files = None

    def _check_now(self):
        if self._installed_version is not None:
            result = self._base_result(
                "restart_required", latest=self._installed_version
            )
            self._clear_pending()
            self._last_result = dict(result)
            return result, False

        if (
            not _is_absolute_url(self.manifest_path)
            and not self.ctx.config.api_base_url
        ):
            # Не обращаемся даже к ленивому ctx.http без пользовательского URL.
            result = self._base_result("not_configured")
            self._clear_pending()
            self._announced_version = None
            self._last_result = dict(result)
            self.ctx.log.debug("OTA пропущено: api_base_url не настроен")
            return result, False

        remote = fetch_remote_manifest(self.ctx.http, path=self.manifest_path)
        result, files = self._inspect_remote(remote)
        announce = False
        if result["available"]:
            self._pending_manifest = self._slim_manifest(remote)
            self._pending_files = files
            latest = result["latest"]
            if latest != self._announced_version:
                self._announced_version = latest
                announce = True
        else:
            self._clear_pending()
            self._announced_version = None
        self._last_result = dict(result)
        return result, announce

    def check_for_update(self):
        """Проверить ``update.json`` и при новой версии отправить событие.

        Стандартное ``UPDATE_AVAILABLE`` отправляется один раз для каждой
        новой версии. Метод не бросает ошибку при просто отсутствующем
        ``api_base_url``: возвращает результат с ``reason='not_configured'``.
        """
        self._configure()
        if self._busy:
            raise OtaError("другая OTA-операция уже выполняется")
        self._busy = True
        try:
            result, announce = self._check_now()
        finally:
            self._busy = False
            self._last_check = time.monotonic()
            gc.collect()

        # Событие отправляется после снятия _busy: обработчик UPDATE_AVAILABLE
        # вправе немедленно запросить install() без ложной ошибки реентерабельности.
        if announce:
            self.ctx.emit(
                UPDATE_AVAILABLE,
                {
                    "current": result["current"],
                    "latest": result["latest"],
                    "description": result["description"],
                },
                source=self.ctx.os_id,
            )
        return result

    def _validate_remote(self, manifest):
        if not isinstance(manifest, dict):
            raise OtaError("удалённый манифест должен быть JSON-объектом")
        for field in _REQUIRED_MANIFEST_FIELDS:
            value = manifest.get(field)
            if not isinstance(value, str) or not value.strip():
                raise OtaError(
                    "удалённый манифест: {} должно быть непустой строкой".format(field)
                )
        if manifest["os_id"] != self.ctx.os_id:
            raise OtaError(
                "os_id обновления {!r} не совпадает с текущей ОС {!r}".format(
                    manifest["os_id"], self.ctx.os_id
                )
            )

    @staticmethod
    def _slim_manifest(manifest):
        """Оставить в RAM только небольшие поля, нужные для установки."""
        slim = {
            "name": manifest["name"],
            "os_id": manifest["os_id"],
            "version": manifest["version"],
            "description": str(manifest.get("description", "") or "")[
                :MAX_DESCRIPTION_LENGTH
            ],
        }
        for field in ("min_zest_version", "min_fedyalib_version"):
            if manifest.get(field):
                slim[field] = str(manifest[field])
        return slim

    def _inspect_remote(self, manifest):
        self._validate_remote(manifest)
        result = check_update(manifest, self.ctx.os_version)
        result["description"] = result["description"][:MAX_DESCRIPTION_LENGTH]
        zest_ok = is_zest_compatible(manifest, self.zest_version)
        result["zest_compatible"] = zest_ok
        result["restart_required"] = False
        if not zest_ok:
            result["compatible"] = False
            result["available"] = False

        files = ()
        if result["available"]:
            # До публикации UPDATE_AVAILABLE проверяем, что пакет вообще
            # пригоден к безопасной установке.
            files = self._prepare_files(manifest.get("files"))
            result["reason"] = "update_available"
        elif not result["compatible"]:
            result["reason"] = "incompatible"
        else:
            result["reason"] = "up_to_date"
        return result, files

    def _prepare_files(self, files):
        if not isinstance(files, (list, tuple)) or not files:
            raise OtaError("манифест обновления должен содержать непустой files")
        if len(files) > MAX_UPDATE_FILES:
            raise OtaError(
                "слишком много файлов OTA: {} > {}".format(
                    len(files), MAX_UPDATE_FILES
                )
            )

        prepared = []
        manifest_entry = None
        seen = set()
        has_base_url = bool(self.ctx.config.api_base_url)
        for item in files:
            if isinstance(item, dict):
                url = item.get("url")
                dest = item.get("path")
            elif isinstance(item, (list, tuple)) and len(item) == 2:
                url, dest = item[0], item[1]
            else:
                raise OtaError("запись files должна содержать url и path")
            if (
                not isinstance(url, str)
                or not url.strip()
                or url != url.strip()
            ):
                raise OtaError("URL файла OTA не должен быть пустым/с пробелами")
            if len(url) > MAX_URL_LENGTH:
                raise OtaError("URL файла OTA слишком длинный")
            for char in url:
                if ord(char) < 32 or char.isspace():
                    raise OtaError("Недопустимый пробел/символ в URL OTA")
            if "://" in url and not _is_absolute_url(url):
                raise OtaError("Файлы OTA поддерживают только HTTP(S) URL")
            if not _is_absolute_url(url) and not has_base_url:
                raise OtaError(
                    "для относительного URL файла OTA нужен api_base_url"
                )

            relative = _safe_relative_path(dest)
            # FAT не различает регистр: Code.py и code.py — одна цель.
            folded = relative.lower()
            if folded in seen:
                raise OtaError("повторяющаяся цель OTA: {}".format(relative))
            seen.add(folded)
            entry = (url, relative)
            if relative == MANIFEST_FILE:
                manifest_entry = entry
            else:
                prepared.append(entry)

        if manifest_entry is None:
            raise OtaError("OTA-пакет обязан содержать новый os.json")
        # os.json — маркер завершённой версии, поэтому применяем его последним.
        prepared.append(manifest_entry)
        return prepared

    # ------------------------------------------------------------------
    # Двухфазная установка
    # ------------------------------------------------------------------

    def _local_files(self, entries):
        local = []
        for url, relative in entries:
            destination = _join_path(self.base_dir, relative)
            if is_reserved(destination):
                raise OtaError("зарезервированная цель OTA: {}".format(relative))
            local.append({"url": url, "path": destination})
        return local

    def _validate_staged(self, staged, entries, remote):
        total_bytes = 0
        manifest_tmp = None
        for index in range(len(staged)):
            tmp, _dest = staged[index]
            relative = entries[index][1]
            try:
                size = os.stat(tmp)[6]
            except OSError as error:
                raise OtaError("не читается staged-файл {}: {}".format(tmp, error))
            # Дополнительная проверка нужна, если сервер не прислал
            # Content-Length (fedyalib проверяет max_bytes по этому заголовку).
            if size > self.max_file_bytes:
                raise OtaError(
                    "staged-файл {} превышает {} байт".format(
                        relative, self.max_file_bytes
                    )
                )
            total_bytes += size
            if total_bytes > self.max_total_bytes:
                raise OtaError(
                    "OTA-пакет превышает суммарный лимит {} байт".format(
                        self.max_total_bytes
                    )
                )
            if relative == MANIFEST_FILE:
                manifest_tmp = tmp

        if manifest_tmp is None:
            raise OtaError("в staged-наборе отсутствует os.json")
        staged_manifest = load_manifest(manifest_tmp, logger=self.ctx.log)
        if staged_manifest["os_id"] != remote["os_id"]:
            raise OtaError("os_id в скачанном os.json не совпадает с update.json")
        if staged_manifest["version"] != remote["version"]:
            raise OtaError("version в скачанном os.json не совпадает с update.json")
        if not is_compatible(staged_manifest):
            raise OtaError("скачанный os.json требует более новую fedyalib")
        if not is_zest_compatible(staged_manifest, self.zest_version):
            raise OtaError("скачанный os.json требует более новый Zest")

    def install(self, remote_manifest=None):
        """Скачать, проверить и атомарно применить доступное обновление.

        :param remote_manifest: необязательный явный манифест; без него
            используется кэш последней проверки либо выполняется новая проверка
        :return: число применённых файлов; после возврата нужна перезагрузка
        """
        self._configure()
        if self._installed_version is not None:
            raise OtaError(
                "обновление {} уже применено; требуется перезагрузка".format(
                    self._installed_version
                )
            )
        if self._busy:
            raise OtaError("другая OTA-операция уже выполняется")

        if remote_manifest is not None:
            result, entries = self._inspect_remote(remote_manifest)
            remote = self._slim_manifest(remote_manifest)
        else:
            if self._pending_manifest is None or self._pending_files is None:
                self.check_for_update()
            result = self._last_result
            remote = self._pending_manifest
            entries = self._pending_files

        if not result or not result.get("available") or not remote or not entries:
            raise OtaError("нет доступного совместимого обновления для установки")

        local_files = self._local_files(entries)
        for item in local_files:
            _ensure_parent_dirs(item["path"])

        staged = []
        applied = False
        self._busy = True
        try:
            staged = stage_files(
                self.ctx.http,
                local_files,
                logger=self.ctx.log,
                max_bytes=self.max_file_bytes,
            )
            self._validate_staged(staged, entries, remote)
            count = apply_staged(staged, logger=self.ctx.log)
            applied = True
        finally:
            if not applied:
                _remove_staged(staged)
            self._busy = False
            gc.collect()

        latest = str(remote["version"])
        self._installed_version = latest
        self._clear_pending()
        self._next_check = None
        installed_result = self._base_result("restart_required", latest=latest)
        installed_result["installed"] = True
        self._last_result = installed_result
        self.ctx.log.info(
            "FedyaOS обновлена {} → {}; перезагрузите устройство",
            self.ctx.os_version,
            latest,
        )
        self.ctx.emit(
            self.applied_event,
            {
                "current": str(self.ctx.os_version),
                "latest": latest,
                "files": count,
                "restart_required": True,
            },
            source=self.ctx.os_id,
        )
        return count
