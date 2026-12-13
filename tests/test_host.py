"""Host-тесты FedyaOS на CPython (CircuitPython 10.x / Zest 10.x).

Запуск::

    FEDYALIB_PATH=/path/to/fedyalib python3 -m unittest discover -s tests -v

``fedyalib`` — реальная библиотека (не stub). Если она не установлена и не
указана в ``FEDYALIB_PATH``, тесты пропускаются, а не падают.

Тесты не пишут в репозиторий: все файловые операции выполняются во временных
каталогах. Железо не нужно; прошивка эмулируется подменой ``sys.version``-полей
и удалением ``sys.print_exception`` (как в CircuitPython 10.0+).
"""

import ast
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import types
import unittest
import unittest.mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)

_FEDYALIB_PATH = os.environ.get("FEDYALIB_PATH")
if _FEDYALIB_PATH:
    sys.path.insert(0, _FEDYALIB_PATH)
if REPO not in sys.path:
    sys.path.insert(0, REPO)

try:
    import fedyalib
except ImportError:  # pragma: no cover - зависит от окружения
    raise unittest.SkipTest(
        "fedyalib не найдена: укажите FEDYALIB_PATH или установите библиотеку"
    )

import fedyaos
from fedyaos import create_kernel, event_name, runtime_version
from fedyaos.compat import log_exception, print_exception
from fedyalib import (
    BUTTON,
    NET_CONNECTED,
    NET_STATUS,
    OtaError,
    SHUTDOWN,
    VOICE,
    ConfigManager,
    compare_versions,
)


# ---------------------------------------------------------------------------
# Вспомогательные функции
# ---------------------------------------------------------------------------

def _read(path):
    """Прочитать файл репозитория или абсолютный путь во временном каталоге."""
    if not os.path.isabs(path):
        path = os.path.join(REPO, path)
    with open(path, "r") as handle:
        return handle.read()


def _write(path, text):
    parent = os.path.dirname(path)
    if parent and not os.path.isdir(parent):
        os.makedirs(parent)
    with open(path, "w") as handle:
        handle.write(text)


def _copy_sources(root):
    """Скопировать os.json и plugins/ в тестовый корень CIRCUITPY."""
    shutil.copy(os.path.join(REPO, "os.json"), os.path.join(root, "os.json"))
    shutil.copytree(
        os.path.join(REPO, "plugins"), os.path.join(root, "plugins")
    )


@contextlib.contextmanager
def _without_sys_print_exception():
    """Эмулировать CircuitPython 10: sys.print_exception отсутствует."""
    sentinel = object()
    original = getattr(sys, "print_exception", sentinel)
    if original is not sentinel:
        del sys.print_exception
    try:
        yield
    finally:
        if original is not sentinel:
            sys.print_exception = original


class _FakeResponse(object):
    """Минимальный ответ adafruit_requests для fedyalib.download_file."""

    def __init__(self, body, headers=None, status_code=200):
        self.content = body
        self.headers = headers if headers is not None else {
            "content-length": str(len(body))
        }
        self.status_code = status_code
        self.closed = False

    def close(self):
        self.closed = True


class _FakeHttp(object):
    """Fake-клиент с контрактом fedyalib.HttpClient (без сети)."""

    def __init__(self, manifest=None, files=None):
        self.manifest = manifest
        self.files = files or {}
        self.requests = []
        self.closed = False

    def get_json(self, path, params=None, headers=None, timeout=None):
        self.requests.append(("get_json", path))
        return self.manifest

    def get_raw(self, path, params=None, headers=None, timeout=None):
        self.requests.append(("get_raw", path))
        if path not in self.files:
            raise AssertionError("неожиданный URL OTA: {}".format(path))
        return _FakeResponse(self.files[path])

    @staticmethod
    def close_response(response):
        if response is not None:
            response.close()

    def close(self):
        self.closed = True


# ---------------------------------------------------------------------------
# Манифесты, версии и документация
# ---------------------------------------------------------------------------

class ManifestTests(unittest.TestCase):
    def test_os_manifest_targets_circuitpython_10(self):
        manifest = json.loads(_read("os.json"))
        for field in ("name", "os_id", "version"):
            self.assertIsInstance(manifest[field], str)
            self.assertTrue(manifest[field].strip())
        self.assertEqual(manifest["min_zest_version"], "10.0.0")
        self.assertEqual(manifest["min_fedyalib_version"], fedyalib.__version__)
        self.assertEqual(compare_versions(manifest["version"], "0.0.0"), 1)
        self.assertTrue(
            fedyalib.is_zest_compatible(manifest, "10.0.0"),
            "os.json обязан запускаться на Zest 10.0.0",
        )
        self.assertFalse(
            fedyalib.is_zest_compatible(manifest, "9.2.9"),
            "CircuitPython 9.x больше не поддерживается",
        )

    def test_manifest_version_matches_core_version(self):
        manifest = json.loads(_read("os.json"))
        self.assertEqual(manifest["version"], fedyaos.__version__)
        self.assertEqual(manifest["os_id"], fedyaos.OS_ID)

    def test_plugin_manifest_declares_both_zest_bounds(self):
        manifest = json.loads(_read("plugins/example_hello/plugin.json"))
        self.assertEqual(manifest["min_zest"], "10.0.0")
        self.assertEqual(manifest["min_circuitpython"], "10.0.0")
        self.assertEqual(manifest["min_fedya_os"], fedyaos.__version__)
        self.assertIs(manifest["enabled_by_default"], True)

    def test_code_py_is_thin_entry_point(self):
        source = _read("code.py")
        lines = [line for line in source.splitlines() if line.strip()]
        self.assertLess(len(lines), 60, "code.py обязан оставаться тонким")
        self.assertIn("create_kernel(", source)
        self.assertIn("ctx.run(tick_period=kernel.tick_period)", source)
        self.assertIn("ctx.shutdown()", source)
        self.assertIn("kernel.close()", source)
        self.assertIn("finally:", source)
        ast.parse(source)  # синтаксис CircuitPython-совместимого подмножества

    def test_no_sys_print_exception_calls(self):
        """В CircuitPython 10 sys.print_exception удалён."""
        for name in ("code.py", "fedyaos/__init__.py", "fedyaos/kernel.py",
                     "fedyaos/plugin_manager.py", "fedyaos/updater.py",
                     "fedyaos/compat.py", "plugins/example_hello/main.py"):
            tree = ast.parse(_read(name))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                self.assertFalse(
                    isinstance(func, ast.Attribute)
                    and func.attr == "print_exception"
                    and isinstance(func.value, ast.Name)
                    and func.value.id == "sys",
                    "{}: прямой вызов sys.print_exception на CP 10 "
                    "невозможен".format(name),
                )

    def test_no_hardcoded_urls_or_secrets(self):
        import re

        pattern = re.compile(r"https?://[A-Za-z0-9_.-]+\.[A-Za-z]{2,}")
        files = [
            "code.py",
            "os.json",
            "config.example.toml",
            "fedyaos/__init__.py",
            "fedyaos/kernel.py",
            "fedyaos/plugin_manager.py",
            "fedyaos/updater.py",
            "fedyaos/compat.py",
            "plugins/example_hello/main.py",
            "plugins/example_hello/plugin.json",
        ]
        for name in files:
            source = _read(name)
            self.assertIsNone(
                pattern.search(source), "{}: найден зашитый URL".format(name)
            )
            lowered = source.lower()
            for secret in ("device_token = \"", "api_base_url = \"http",
                           "claim_code = \"", "password = \"real"):
                self.assertNotIn(secret, lowered, "{}: похоже на секрет".format(name))

    def test_protected_files_are_not_written_directly(self):
        import re

        reserved = ("settings.toml", "user_config.json",
                    "plugins_state.json", "state.json")
        for name in ("code.py", "fedyaos/kernel.py",
                     "fedyaos/plugin_manager.py", "fedyaos/updater.py",
                     "fedyaos/compat.py", "fedyaos/__init__.py"):
            source = _read(name)
            for line in source.splitlines():
                for target in reserved:
                    if target not in line:
                        continue
                    self.assertIsNone(
                        re.search(r"open\([^)]*[\"'](w|a|wb|ab)[\"']", line),
                        "{}: прямая запись {}".format(name, target),
                    )
                    self.assertIsNone(
                        re.search(r"os\.remove\([^)]*" + re.escape(target), line),
                        "{}: удаление {}".format(name, target),
                    )

    def test_docs_target_circuitpython_10(self):
        readme = _read("README.md")
        guide = _read("FEDYAOS_DEV_GUIDE.md")
        config = _read("config.example.toml")
        for name, text in (("README.md", readme), ("FEDYAOS_DEV_GUIDE.md", guide)):
            self.assertIn("CircuitPython 10", text, name)
            self.assertNotIn("CircuitPython 9.x", text, name)
            self.assertNotIn("CircuitPython 9.0", text, name)
            self.assertIn("10.0.0", text, name)
        self.assertIn("10.x", config)
        self.assertNotIn("9.0.0", config.split("zest_version")[0][-200:])


# ---------------------------------------------------------------------------
# Совместимость с CircuitPython 10 (traceback вместо sys.print_exception)
# ---------------------------------------------------------------------------

class CircuitPython10CompatTests(unittest.TestCase):
    def test_runtime_version_is_none_outside_circuitpython(self):
        # На CPython нет sys.implementation.name == "circuitpython".
        self.assertIsNone(runtime_version())

    def test_runtime_version_reads_sys_implementation(self):
        original = sys.implementation
        sys.implementation = types.SimpleNamespace(
            name="circuitpython", version=(10, 0, 3), cache_tag=original.cache_tag
        )
        try:
            self.assertEqual(runtime_version(), "10.0.3")
        finally:
            sys.implementation = original

    def test_print_exception_falls_back_to_traceback(self):
        try:
            raise ValueError("boom")
        except ValueError as caught:
            error = caught  # CPython удаляет имя из except после блока
        buffer = io.StringIO()
        with _without_sys_print_exception():
            with contextlib.redirect_stderr(buffer):
                print_exception(error)
        self.assertIn("Traceback", buffer.getvalue())
        self.assertIn("boom", buffer.getvalue())

    def test_log_exception_prints_traceback_when_sys_helper_is_missing(self):
        logger = fedyalib.get_logger("fedyaos.test-compat")
        buffer = io.StringIO()
        try:
            raise RuntimeError("bad")
        except RuntimeError as caught:
            error = caught  # имя из except в CPython удаляется после блока
        with _without_sys_print_exception():
            with contextlib.redirect_stderr(buffer):
                log_exception(logger, "Плагин {}: ошибка", error, "demo")
        records = "\n".join(logger.records())
        self.assertIn("Плагин demo: ошибка", records)
        self.assertIn("bad", records)
        self.assertIn("Traceback", buffer.getvalue())
        logger.clear()


# ---------------------------------------------------------------------------
# Жизненный цикл ядра и изоляция плагинов
# ---------------------------------------------------------------------------

class KernelLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="fedya-host-")
        _copy_sources(self.root)
        self.kernel = None

    def tearDown(self):
        if self.kernel is not None:
            self.kernel.close()
        shutil.rmtree(self.root, ignore_errors=True)

    def test_boot_run_shutdown(self):
        seen = {}
        self.kernel = create_kernel(base_dir=self.root, zest_version="10.0.0")
        ctx = self.kernel.ctx

        def on_shutdown(event):
            seen["shutdown"] = True

        ctx.on(SHUTDOWN, on_shutdown)
        self.kernel.start()
        self.assertIn("example_hello", self.kernel.plugins.loaded_plugins())
        self.kernel.run(tick_period=0.01, max_ticks=3)
        self.assertTrue(seen.get("shutdown"), "SHUTDOWN обязан дойти до плагинов")
        self.assertFalse(ctx.running)
        # Системные подписки ядра сняты; собственная подписка теста осталась
        # (kernel.close() не имеет права снимать чужие обработчики).
        handlers = ctx.handlers(SHUTDOWN)
        self.assertIn(on_shutdown, handlers)
        self.assertEqual(
            len(handlers), 1, "после close() должны остаться только чужие подписки"
        )
        self.assertEqual(self.kernel.plugins.loaded_plugins(), ())

        state = json.loads(_read(os.path.join(self.root, "plugins_state.json")))
        self.assertEqual(state["example_hello_status"], "loaded")
        self.assertIs(state["example_hello_enabled"], True)
        self.assertEqual(state["example_hello_failures"], 0)
        # user_config.json / settings.toml ОС сама не создаёт.
        self.assertFalse(
            os.path.exists(os.path.join(self.root, "user_config.json"))
        )
        self.assertFalse(os.path.exists(os.path.join(self.root, "settings.toml")))

    def test_standard_event_bridges_validate_payloads(self):
        self.kernel = create_kernel(base_dir=self.root, zest_version="10.0.0")
        ctx = self.kernel.ctx
        captured = []
        ctx.on(BUTTON, lambda event: captured.append(("button", event.data)))
        ctx.on(VOICE, lambda event: captured.append(("voice", event.data)))
        ctx.on(NET_STATUS, lambda event: captured.append(("net", event.data)))

        self.kernel.emit_button("press", button="main")
        self.kernel.emit_voice("listening")
        self.kernel.emit_net_status(NET_CONNECTED)
        self.assertEqual(
            captured,
            [
                ("button", {"action": "press", "button": "main"}),
                ("voice", {"state": "listening"}),
                ("net", {"state": "connected"}),
            ],
        )
        # Состояние сети обновляется ядром во время run() (диспетчеризация),
        # здесь проверяем прежде всего саму валидацию payload.
        with self.assertRaises(ValueError):
            self.kernel.emit_button("tap")
        with self.assertRaises(ValueError):
            self.kernel.emit_voice("dancing")
        with self.assertRaises(ValueError):
            self.kernel.emit_net_status("offline")

    def test_event_name_is_prefixed_by_os_id(self):
        self.assertEqual(event_name("fedyaos", "update_check"), "fedyaos:update_check")
        self.assertEqual(event_name("my-os", ":x"), "my-os:x")
        with self.assertRaises(ValueError):
            event_name("fedyaos", "  ")

    def test_broken_plugin_is_disabled_on_next_boot(self):
        marker = os.path.join(self.root, "plugin_imported.marker")
        plugin = os.path.join(self.root, "plugins", "broken_demo")
        _write(
            os.path.join(plugin, "plugin.json"),
            json.dumps({
                "id": "broken_demo",
                "name": "Broken",
                "version": "0.1.0",
                "enabled_by_default": True,
            }),
        )
        _write(
            os.path.join(plugin, "main.py"),
            "with open({!r}, 'w') as handle:\n"
            "    handle.write('imported')\n"
            "raise RuntimeError('boom at import')\n".format(marker),
        )

        self.kernel = create_kernel(base_dir=self.root, zest_version="10.0.0")
        self.kernel.start()
        state = json.loads(_read(os.path.join(self.root, "plugins_state.json")))
        self.assertEqual(state["broken_demo_status"], "broken")
        self.assertIs(state["broken_demo_enabled"], False)
        self.assertIn("boom", state["broken_demo_error"])
        self.assertTrue(os.path.exists(marker))
        self.kernel.close()

        # Второй старт: выключенный плагин не импортируется повторно.
        os.remove(marker)
        self.kernel = create_kernel(base_dir=self.root, zest_version="10.0.0")
        self.kernel.start()
        self.assertFalse(os.path.exists(marker), "broken-плагин не должен импортироваться")
        self.assertEqual(self.kernel.plugins.get_state("broken_demo")["status"], "broken")

    def test_incompatible_plugin_keeps_user_wish(self):
        plugin = os.path.join(self.root, "plugins", "future_demo")
        _write(
            os.path.join(plugin, "plugin.json"),
            json.dumps({
                "id": "future_demo",
                "name": "Future",
                "version": "0.1.0",
                "min_zest": "99.0.0",
                "enabled_by_default": True,
            }),
        )
        _write(
            os.path.join(plugin, "main.py"),
            "raise AssertionError('не должен импортироваться')\n",
        )
        self.kernel = create_kernel(base_dir=self.root, zest_version="10.0.0")
        self.kernel.start()
        state = self.kernel.plugins.get_state("future_demo")
        self.assertEqual(state["status"], "incompatible")
        self.assertIs(state["enabled"], True)
        self.assertIn("99.0.0", state["error"])

    def test_min_circuitpython_field_is_enforced(self):
        plugin = os.path.join(self.root, "plugins", "cp_future")
        _write(
            os.path.join(plugin, "plugin.json"),
            json.dumps({
                "id": "cp_future",
                "name": "CP Future",
                "version": "0.1.0",
                "min_circuitpython": "10.1.0",
                "enabled_by_default": True,
            }),
        )
        _write(os.path.join(plugin, "main.py"), "def setup(ctx):\n    pass\n")
        self.kernel = create_kernel(base_dir=self.root, zest_version="10.0.0")
        self.kernel.start()
        state = self.kernel.plugins.get_state("cp_future")
        self.assertEqual(state["status"], "incompatible")
        self.assertIn("10.1.0", state["error"])

    def test_unknown_plugin_state_keys_are_preserved(self):
        _write(
            os.path.join(self.root, "plugins_state.json"),
            json.dumps({"third_party_flag": "keep-me"}),
        )
        self.kernel = create_kernel(base_dir=self.root, zest_version="10.0.0")
        self.kernel.start()
        self.kernel.close()
        state = json.loads(_read(os.path.join(self.root, "plugins_state.json")))
        self.assertEqual(state["third_party_flag"], "keep-me")
        self.assertEqual(state["example_hello_status"], "loaded")

    def test_cleanup_removes_tmp_but_keeps_bak(self):
        tmp_files = [
            os.path.join(self.root, "code.py.tmp"),
            os.path.join(self.root, "fedyaos", "kernel.py.tmp"),
            os.path.join(self.root, "plugins", "example_hello", "main.py.tmp"),
        ]
        bak_file = os.path.join(self.root, "code.py.bak")
        for path in tmp_files:
            _write(path, "stale")
        _write(bak_file, "backup")

        self.kernel = create_kernel(base_dir=self.root, zest_version="10.0.0")
        for path in tmp_files:
            self.assertFalse(os.path.exists(path), "tmp не удалён: " + path)
        self.assertTrue(os.path.exists(bak_file), ".bak трогать нельзя")


# ---------------------------------------------------------------------------
# OTA: манифесты, защита путей, двухфазная установка
# ---------------------------------------------------------------------------

class OtaTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="fedya-ota-")
        _copy_sources(self.root)
        shutil.copy(os.path.join(REPO, "code.py"), os.path.join(self.root, "code.py"))
        _write(
            os.path.join(self.root, "settings.toml"),
            'api_base_url = "https://example.invalid/api"\n',
        )
        self.kernel = create_kernel(base_dir=self.root, zest_version="10.0.0")
        self.kernel.start()
        self.updater = self.kernel.updater
        self.updater._configure()

    def tearDown(self):
        self.kernel.close()
        shutil.rmtree(self.root, ignore_errors=True)

    def _manifest(self, **overrides):
        manifest = {
            "name": "FedyaOS",
            "os_id": "fedyaos",
            "author": "OpenLemon",
            "version": "0.3.0",
            "description": "OTA host-тест",
            "min_zest_version": "10.0.0",
            "min_fedyalib_version": "0.1.0",
            "files": [
                {"url": "rel/code.py", "path": "code.py"},
                {"url": "rel/os.json", "path": "os.json"},
            ],
        }
        manifest.update(overrides)
        return manifest

    def test_reserved_targets_are_rejected_before_download(self):
        for path in (
            "settings.toml",
            "SETTINGS.TOML",
            "plugins/x/user_config.json",
            "state.json",
            "plugins_state.json",
        ):
            manifest = self._manifest(files=[{"url": "rel/os.json", "path": path}])
            with self.assertRaises(OtaError):
                self.updater._prepare_files(manifest["files"])

    def test_unsafe_paths_and_duplicates_are_rejected(self):
        bad_paths = ("../code.py", "/code.py", "fedyaos/../code.py",
                     "code.py.tmp", "a\\\\b.py", "os.json ")
        for path in bad_paths:
            with self.assertRaises(OtaError, msg=path):
                self.updater._prepare_files(
                    [{"url": "rel/os.json", "path": path}]
                )
        with self.assertRaises(OtaError):
            self.updater._prepare_files([
                {"url": "a", "path": "code.py"},
                {"url": "b", "path": "CODE.PY"},
            ])

    def test_package_must_contain_os_json_last(self):
        entries = self.updater._prepare_files([
            {"url": "rel/os.json", "path": "os.json"},
            {"url": "rel/code.py", "path": "code.py"},
        ])
        self.assertEqual(entries[-1], ("rel/os.json", "os.json"))

    def test_wrong_os_id_is_rejected(self):
        manifest = self._manifest(os_id="another-os")
        with self.assertRaises(OtaError):
            self.updater._inspect_remote(manifest)

    def test_not_configured_does_not_touch_http(self):
        # Новый root без api_base_url: ctx.http не должен создаваться.
        root = tempfile.mkdtemp(prefix="fedya-ota-bare-")
        try:
            _copy_sources(root)
            kernel = create_kernel(base_dir=root, zest_version="10.0.0")
            kernel.start()
            result = kernel.updater.check_for_update()
            self.assertEqual(result["reason"], "not_configured")
            self.assertIsNone(
                kernel.ctx._http,
                "без api_base_url ленивый ctx.http не создаётся",
            )
            kernel.close()
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_full_install_replaces_files_and_keeps_protected(self):
        settings_before = _read(os.path.join(self.root, "settings.toml"))
        new_code = b"# new code.py\n"
        new_manifest = json.dumps({
            "name": "FedyaOS",
            "os_id": "fedyaos",
            "version": "0.3.0",
        }).encode()
        fake = _FakeHttp(files={"rel/code.py": new_code, "rel/os.json": new_manifest})
        self.kernel.ctx._http = fake

        applied = []
        self.kernel.ctx.on(
            self.updater.applied_event, lambda event: applied.append(event.data)
        )
        count = self.updater.install(self._manifest())

        self.assertEqual(count, 2)
        with open(os.path.join(self.root, "code.py"), "rb") as handle:
            self.assertEqual(handle.read(), new_code)
        installed = json.loads(_read(os.path.join(self.root, "os.json")))
        self.assertEqual(installed["version"], "0.3.0")
        self.assertEqual(applied[0]["latest"], "0.3.0")
        self.assertTrue(applied[0]["restart_required"])
        self.assertEqual(applied[0]["files"], 2)
        # Защищённый settings.toml не тронут, .bak и .tmp вычищены.
        self.assertEqual(_read(os.path.join(self.root, "settings.toml")), settings_before)
        for name in ("code.py.bak", "code.py.tmp", "os.json.bak", "os.json.tmp"):
            self.assertFalse(os.path.exists(os.path.join(self.root, name)), name)
        # Повторная установка до перезагрузки запрещена.
        with self.assertRaises(OtaError):
            self.updater.install(self._manifest())

    def test_install_failure_keeps_original_files(self):
        manifest = self._manifest()
        # Один файл скачивается, второй рвётся: первый *.tmp должен исчезнуть,
        # а рабочие оригиналы — остаться нетронутыми.
        fake = _FakeHttp(files={"rel/code.py": b"# new code.py\n"})
        self.kernel.ctx._http = fake
        original = _read(os.path.join(self.root, "code.py"))
        # download_file оборачивает любую ошибку загрузки в OtaError.
        with self.assertRaises(OtaError):
            self.updater.install(manifest)
        self.assertEqual(_read(os.path.join(self.root, "code.py")), original)
        self.assertFalse(os.path.exists(os.path.join(self.root, "code.py.tmp")))
        with open(os.path.join(self.root, "os.json"), "r") as handle:
            self.assertEqual(json.load(handle)["version"], fedyaos.__version__)

    def test_config_changed_refreshes_cache(self):
        ctx = self.kernel.ctx
        self.assertEqual(ctx.config.get("log_level", "INFO"), "INFO")
        _write(
            os.path.join(self.root, "settings.toml"),
            'api_base_url = "https://example.invalid/api"\nlog_level = "DEBUG"\n',
        )
        ctx.emit(
            fedyalib.CONFIG_CHANGED,
            {"file": "settings.toml", "keys": ["log_level"]},
            source=ctx.os_id,
        )
        self.assertEqual(ctx.config.get("log_level", "INFO"), "DEBUG")


# ---------------------------------------------------------------------------
# Конфигурация и защита пользовательских данных
# ---------------------------------------------------------------------------

class ConfigProtectionTests(unittest.TestCase):
    def test_config_manager_owns_protected_writes(self):
        root = tempfile.mkdtemp(prefix="fedya-cfg-")
        try:
            settings_path = os.path.join(root, "settings.toml")
            _write(settings_path, 'hello_timer_interval = 30\n')
            cfg = ConfigManager(base_dir=root)
            self.assertEqual(cfg.get("hello_timer_interval"), 30)
            cfg.set_user("hello_timer_mode", "quiet")
            cfg.merge_user({"hello_timer_mode": "loud", "only_once": True})
            user = json.loads(_read(os.path.join(root, "user_config.json")))
            self.assertEqual(user["hello_timer_mode"], "quiet")
            self.assertIs(user["only_once"], True)
            self.assertEqual(_read(settings_path), 'hello_timer_interval = 30\n')
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_reserved_files_cover_four_names(self):
        for name in ("settings.toml", "user_config.json", "plugins_state.json"):
            self.assertTrue(fedyalib.is_protected(name))
        self.assertTrue(fedyalib.is_reserved("state.json"))
        self.assertFalse(fedyalib.is_reserved("code.py"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
