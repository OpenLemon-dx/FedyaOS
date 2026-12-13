# FedyaOS — руководство разработчика плагинов и форков

Документ описывает практические правила разработки поверх **Zest 10.x + fedyalib 0.1.0 + FedyaOS 0.2.0** (CircuitPython 10.x). Пользовательская архитектура и формат обновлений приведены в [README.md](README.md). При любом расхождении с описанием SDK источником истины является `FEDYALIB_SPEC.md` из репозитория `fedyalib`.

---

## 1. Главные контракты

1. **`fedyalib` — фундамент, а не часть вашего форка.** Не копируйте `FedyaContext`, события, HTTP, конфиг или OTA в свой проект и не меняйте файлы `/lib/fedyalib/` ради прикладной функции.
2. **Только публичный API спецификации.** Не используйте внутренние `_handlers`, `_http`, `_session` и другие приватные поля SDK. Если нужного публичного метода нет, сначала изменяют спецификацию и версию SDK.
3. **Один `ctx` на запуск ОС.** Его создаёт `fedyalib.create_context()` внутри `fedyaos.create_kernel()`.
4. **Плагин входит через `setup(ctx)`**, обработчики принимают ровно один `event`, завершение проходит через `SHUTDOWN` и необязательный `teardown(ctx)`.
5. **Секреты и backend URL не входят в репозиторий.** `api_base_url`, `device_token`, Wi-Fi-пароль и claim code приходят из пользовательской конфигурации/параметров provisioning.
6. **Четыре зарезервированных файла неизменны для OTA:** `settings.toml`, `user_config.json`, `plugins_state.json`, `state.json`. Владельцы пишут их только через `ConfigManager`.
7. **Свои события начинаются с `os_id + ":"`.** Стандартные события не переопределяются и не эмитируются плагином от имени ядра.
8. **Исключение не должно останавливать колонку.** Используйте события `ctx`, `ctx.call()`, `PluginManager.guard()` или собственный узкий `try/except Exception`.

---

## 2. Совместимость с CircuitPython 10.x / Zest 10.x

### Разрешённая модель исполнения

FedyaOS использует синхронный кооперативный цикл `ctx.run()`:

- `READY` отправляется один раз перед циклом;
- `TICK` отправляется каждые `tick_period` секунд;
- `gc.collect()` выполняется каждые 16 тиков;
- обработчик должен быстро вернуть управление;
- длительную работу разбивают на состояния, продвигаемые по нескольким тикам;
- HTTP в `fedyalib` синхронный: запрос задерживает текущий тик до ответа/таймаута.

Не используйте в runtime-коде устройства:

- `typing`, аннотации типов и `dataclasses`;
- `asyncio` (в CircuitPython 10 из `_asyncio` удалены `push_head`/`push_sorted`/`pop_head`), `threading`, `subprocess`, `multiprocessing`;
- `urllib`, `pathlib`, CPython `requests`, CPython `logging`;
- `sys.print_exception` — **в CircuitPython 10.0 функция удалена** (см. ниже);
- deprecated-биндинги `displayio`, удалённые в 10.x (`displayio.Display`, `displayio.FourWire` и др.);
- API `io`/`os.path`, которых может не быть в конкретной сборке CircuitPython;
- неограниченные циклы ожидания внутри обработчика.

Обычно достаточно `json`, `os`, `sys`, `gc`, `time`, `math`, `random`, `struct`, `binascii`, `traceback` (только для диагностики) и модулей железа CircuitPython, API `fedyalib` и `fedyaos.compat`. Типы документируйте в docstring, а не аннотациях. Для путей используйте явное соединение через `"/"` и проверку сегментов.

### Изменения CircuitPython 10, которые касаются кода

**`sys.print_exception()` удалён.** Используйте `traceback.print_exception(error)` — на Zest 10 это единственная поддерживаемая форма. `fedyalib.Logger.exception()` вызывает `sys.print_exception` внутри `try/except`, поэтому на 10.x текст ошибки попадёт в журнал, а traceback — нет. В FedyaOS для этого есть готовая обёртка:

```python
from fedyaos import log_exception

try:
    risky()
except Exception as error:
    # ERROR в кольцевой лог + traceback через traceback.print_exception
    # (на Zest 9 функция sys.print_exception по-прежнему используется).
    log_exception(ctx.log, "Плагин {}: сбой", error, "hello_timer")
```

`from fedyaos.compat import print_exception` доступен и отдельно, если нужно напечатать traceback без записи в лог.

**Версия прошивки.** `sys.implementation.name` на Zest/CircuitPython равен `"circuitpython"`, `sys.implementation.version` — `(10, 0, 3)` и т. п. FedyaOS считает это версией Zest (см. `FEDYALIB_SPEC` §7.2) и проверяет по ней `min_zest_version` и `min_zest`/`min_circuitpython`. В плагине версию можно получить так:

```python
from fedyaos import runtime_version

zest = runtime_version()  # "10.0.3" на Zest 10.x; None на CPython-host
```

**`os.stat()`** возвращает tuple `st_mode, ..., st_size` (индекс `0` — тип, `6` — размер). FedyaOS использует именно индексы, поэтому код одинаково работает на 9.x и 10.x.

**Бандлы библиотек.** HTTP-зависимости (`adafruit_requests`, `adafruit_connection_manager`) берите из `10.x` бандла Adafruit. Формат `.mpy` меняется между мажорными версиями: файл из 9.x-бандла может не загрузиться на 10.x. FedyaOS поставляется в `.py`, поэтому от формата `.mpy` не зависит.

### Мини-TOML и JSON

`ConfigManager` поддерживает плоские настройки:

```toml
my_plugin_enabled = true
my_plugin_interval = 30
my_plugin_label = "Федя"

[my_plugin]
# Такой ключ превращается в "my_plugin.timeout" (точка, не вложенный dict).
timeout = 5
```

Для переносимости плагинам рекомендуется плоский префиксованный ключ (`my_plugin_interval`). Массивы TOML и вложенные таблицы мини-парсером не поддерживаются.

В `user_config.json` и `plugins_state.json` ключи — **плоские `lower_snake_case`**, без вложенных объектов состояния. Начинайте ключ плагина с его `plugin_id`, например `hello_timer_label`, чтобы не конфликтовать с другими компонентами.

### Память кода

На устройстве можно распространять `.py`, а для уменьшения времени компиляции и расхода heap — заранее собранные `.mpy`, совместимые с конкретной версией Zest/CircuitPython. Проверяйте релиз на реальной N16R8: наличие 8 МБ PSRAM не означает, что большой одновременный буфер или фрагментация безопасны.

---

## 3. Правильная работа с `ctx`

### События

```python
from fedyalib import READY, TICK


def setup(ctx):
    @ctx.on(TICK)
    def on_tick(event):
        ticks = event.get("ticks", 0)
        now = event.get("monotonic")
        ctx.log.debug("Тик {} в {}", ticks, now)

    @ctx.once(READY)
    def on_ready(event):
        ctx.log.debug("ОС {} готова", event.get("os_id"))
```

Пример выше показывает синтаксис декоратора, но для реального плагина есть важное правило: **сохраняйте возвращённый handler**, чтобы снять именно его. Особенно у `once()`:

```python
_once_wrapper = None


def _on_ready(event):
    pass


def setup(ctx):
    global _once_wrapper
    # _on_ready и фактически зарегистрированный wrapper — разные объекты.
    _once_wrapper = ctx.once(READY, _on_ready)


def teardown(ctx):
    global _once_wrapper
    if _once_wrapper is not None:
        ctx.off(READY, _once_wrapper)
        _once_wrapper = None
```

После срабатывания wrapper сам отписывается; повторный `off()` безопасно вернёт `False`.

Правила подписок:

- `ctx.on(name, handler)` игнорирует точный дубликат и возвращает `handler`;
- `ctx.once(name, handler)` возвращает **wrapper**;
- всегда вызывайте `ctx.off(name, handler)` с конкретным обработчиком;
- **не вызывайте** `ctx.off(name)` из плагина: по контракту это удаляет вообще все обработчики события, включая системные и чужие;
- не изменяйте подписки других плагинов;
- обработчики одного события вызываются в порядке регистрации, но бизнес-логика не должна зависеть от того, выполнится ли чужой плагин раньше вас;
- `ctx.handlers(name)` возвращает tuple-копию — её удобно использовать в тестах, а не хранить постоянно.

### Стандартные и собственные события

Плагин **слушает** стандартные события, но не должен сам генерировать `READY`, `TICK` или `SHUTDOWN`: их владелец — `FedyaContext`. Аппаратные события `BUTTON`, `VOICE`, `NET_STATUS` публикует соответствующий системный слой, а не произвольный плагин.

Для общения плагинов используйте `PLUGIN_MESSAGE`:

```python
from fedyalib import PLUGIN_MESSAGE

ctx.emit(
    PLUGIN_MESSAGE,
    {
        "plugin": "hello_timer",   # обязательный идентификатор отправителя
        "kind": "reminder",
        "text": "Пора сделать перерыв",
    },
    source="hello_timer",
)
```

Если OS-зависимому плагину действительно нужно отдельное имя события, используйте префикс текущей ОС и уникальный suffix:

```python
from fedyaos import event_name

HELLO_EVENT = event_name(ctx.os_id, "hello_timer_reminder")
# Для официальной ОС: "fedyaos:hello_timer_reminder".
ctx.emit(HELLO_EVENT, {"text": "..."}, source="hello_timer")
```

Документируйте схему `data`, не передавайте большие байтовые буферы и не меняйте смысл стандартных событий.

### `ctx.call()` и исключения

`ctx.call(fn, *args, **kwargs)` безопасно вызывает функцию, логирует traceback и возвращает **только `True`/`False`**, а не результат `fn`:

```python
ok = ctx.call(refresh_small_status, device_id)
if not ok:
    # Уже записан ERROR + traceback; выберите безопасное состояние UI.
    pass
```

Если нужен возвращаемый результат или сам объект ошибки, используйте локальный `try/except Exception`:

```python
try:
    value = parse_small_packet(packet)
except (ValueError, KeyError) as error:
    ctx.log.exception("hello_timer: неверный пакет", error)
    value = None
```

Не перехватывайте `BaseException` ради «надёжности»: `KeyboardInterrupt` и `SystemExit` должны сохранить системную семантику. Не вызывайте `sys.exit()` из плагина.

### `Logger.exception()`

Сигнатура: `ctx.log.exception(message, error, *args)`. Плейсхолдеры `{}` в `message` заполняются только из `*args`; сам `error` метод автоматически добавляет в конец и передаёт в `sys.print_exception()`:

```python
# Правильно: один {} и один дополнительный аргумент plugin_id.
ctx.log.exception("Плагин {}: обработчик не выполнен", error, plugin_id)

# Правильно без дополнительных аргументов:
ctx.log.exception("Ошибка чтения короткого статуса", error)
```

Не добавляйте лишний `{}` «под exception» — при ошибке форматирования логгер перейдёт к запасной конкатенации, и сообщение будет труднее читать. В лог не помещайте токены, Authorization-заголовки, Wi-Fi-пароли и текст приватной речи.

### Конфигурация и привязка

Чтение:

```python
api_url = ctx.config.api_base_url       # str или None, без '/' на конце
token = ctx.config.device_token         # str или None; не логировать!
claimed = ctx.config.is_claimed         # bool
interval = ctx.config.get("my_plugin_interval", 30)
```

Приоритет `get()`: `user_config.json` → `settings.toml` → `os.getenv(key)` / `os.getenv(key.upper())` → default.

Запись небольших пользовательских значений:

```python
from fedyalib import CONFIG_CHANGED, USER_CONFIG_FILE

ctx.config.set_user("my_plugin_mode", "quiet")
ctx.emit(
    CONFIG_CHANGED,
    {"file": USER_CONFIG_FILE, "keys": ["my_plugin_mode"]},
    source="my_plugin",
)
```

Для первоначальных значений без затирания пользовательских используйте `merge_user(defaults)`: он возвращает список действительно добавленных ключей. Если список пуст, событие `CONFIG_CHANGED` отправлять не нужно.

`state.json` принадлежит только `fedyalib`; не используйте его как хранилище бизнес-данных плагина. Claim выполняется через `ctx.http.claim(claim_code)` с кодом, полученным от пользователя; не сохраняйте claim code и не зашивайте его в плагин.

---

## 4. Бережная работа с RAM, PSRAM и Flash

### RAM / PSRAM

1. **Не создавайте глобальные большие буферы.** Аудио, HTTP body и длинные JSON должны иметь короткое время жизни и явный лимит.
2. **Не читайте файлы целиком без проверки размера.** Для манифестов менеджер уже задал лимиты 16 КиБ (`plugin.json`) и 256 КиБ (`main.py`).
3. **Ограничивайте пользовательские строки.** Например, перед `PLUGIN_MESSAGE` обрежьте подпись до разумной длины.
4. **Не копируйте `event.data` на каждом `TICK`.** Читайте нужные поля через `event.get()`.
5. **Избегайте утечек замыканий.** Обработчик, захвативший `ctx` или большой объект, живёт, пока зарегистрирован. В `teardown()` отпишите его и обнулите глобальные ссылки.
6. **`gc.collect()` — не на каждом тике.** Цикл SDK уже делает это каждые 16 тиков. Дополнительный вызов уместен после редкой тяжёлой операции (загрузка/выгрузка плагина, OTA).
7. **Кольцевой логгер ограничен.** Не используйте лог как временное хранилище больших данных; по умолчанию буфер — 64 записи.
8. **HTTP/OTA:** `fedyalib.download_file()` в версии 0.1.0 читает тело одного файла в RAM. Требуйте `Content-Length`, задавайте `max_bytes`, не упаковывайте в OTA большие аудиофайлы.

### Flash

1. Flash изнашивается записью: не пишите конфиг на каждом `TICK` или изменении громкости с высокой частотой. Накапливайте небольшое состояние и сохраняйте редко/при завершении.
2. Изменяйте защищённые JSON только через `ConfigManager`: его запись атомарна через `.tmp` → rename и сохраняет соседние поля.
3. Не удаляйте `.bak` автоматически: после потери питания во время OTA это может быть единственная копия предыдущего файла.
4. Гарантированно защищены от OTA только четыре зарезервированных имени. Любые собственные файлы плагина переживают обычный пакет ОС, если сервер их не перечислил, но резервная копия всё равно обязательна для важных данных.

### Особенности загрузчика `main.py` в FedyaOS 0.1

CircuitPython не гарантирует CPython namespace packages без `__init__.py`. Поэтому менеджер временно добавляет `/plugins/<id>/` в `sys.path`, импортирует `main`, затем восстанавливает `sys.path` и удаляет/восстанавливает общий ключ `sys.modules["main"]`.

Из этого следуют правила текущего контракта:

- официальный формат плагина — **один самодостаточный `main.py`** плюс `plugin.json` и read-only ресурсы;
- не делайте `import main` внутри обработчика, ожидая получить собственный модуль: после загрузки это имя специально не остаётся в `sys.modules`;
- не импортируйте sibling-файлы с generic-именами (`utils.py`, `config.py`): они могут остаться в кэше интерпретатора и конфликтовать с другим плагином;
- если код слишком велик для одного файла, перенесите переиспользуемый uniquely-named компонент в состав форка/библиотеки с отдельным жизненным циклом либо сначала расширьте спецификацию загрузчика;
- импорт всех плагинов происходит последовательно, отключённые плагины в `sys.path` не попадают.

---

## 5. Практикум: свой плагин `hello_timer`

Создадим плагин, который после готовности ОС периодически публикует короткое напоминание через `PLUGIN_MESSAGE`. Он не обращается к сети, не хранит очередь сообщений и не пишет Flash на тиках.

### Шаг 1. Каталог и манифест

Создайте `/plugins/hello_timer/plugin.json`:

```json
{
  "id": "hello_timer",
  "name": "Hello Timer",
  "version": "0.1.0",
  "author": "your_nickname",
  "min_fedya_os": "0.2.0",
  "min_zest": "10.0.0",
  "min_circuitpython": "10.0.0",
  "enabled_by_default": false
}
```

`enabled_by_default=false` означает, что после копирования плагин будет обнаружен и записан как `disabled`, но его `main.py` не импортируется до явного включения.

### Шаг 2. Полный `main.py`

Создайте `/plugins/hello_timer/main.py`:

```python
"""Периодическое короткое напоминание через PLUGIN_MESSAGE."""

import time

from fedyalib import PLUGIN_MESSAGE, READY, SHUTDOWN, TICK
from fedyaos.plugin_manager import get_plugin_manager

PLUGIN_ID = "hello_timer"
DEFAULT_INTERVAL = 60.0
MAX_TEXT_LENGTH = 160

_ctx = None
_manager = None
_interval = DEFAULT_INTERVAL
_next_at = None
_ready_subscription = None
_tick_subscription = None
_shutdown_subscription = None


def _read_interval(ctx):
    raw = ctx.config.get("hello_timer_interval", DEFAULT_INTERVAL)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_INTERVAL
    if value != value or value < 5.0 or value > 3600.0:
        return DEFAULT_INTERVAL
    return value


def _on_ready(_event):
    global _next_at
    if _ctx is not None:
        _next_at = time.monotonic() + _interval
        _ctx.log.info("hello_timer запущен, интервал={} c", _interval)


def _on_tick(event):
    global _next_at
    ctx = _ctx
    if ctx is None or _next_at is None:
        return
    now = event.get("monotonic")
    if now is None:
        now = time.monotonic()
    if now < _next_at:
        return

    # Планируем следующий запуск от текущего времени: пропущенные во время
    # блокирующей операции периоды не превращаются в очередь сообщений.
    _next_at = now + _interval
    text = str(ctx.config.get("hello_timer_text", "Привет от ФЕДИ!"))
    text = text[:MAX_TEXT_LENGTH]
    ctx.emit(
        PLUGIN_MESSAGE,
        {
            "plugin": PLUGIN_ID,
            "kind": "reminder",
            "text": text,
        },
        source=PLUGIN_ID,
    )


def _on_shutdown(_event):
    global _next_at
    _next_at = None


def setup(ctx):
    global _ctx
    global _manager
    global _interval
    global _next_at
    global _ready_subscription
    global _tick_subscription
    global _shutdown_subscription

    if _ctx is not None:
        raise RuntimeError("hello_timer уже инициализирован")
    _ctx = ctx
    _manager = get_plugin_manager(ctx)
    _interval = _read_interval(ctx)
    _next_at = None

    _ready_subscription = ctx.once(READY, _on_ready)
    # fedyalib изолирует любой handler; guard дополнительно связывает ошибку
    # с hello_timer и увеличивает hello_timer_failures.
    _tick_subscription = ctx.on(
        TICK, _manager.guard(PLUGIN_ID, _on_tick)
    )
    _shutdown_subscription = ctx.on(SHUTDOWN, _on_shutdown)


def teardown(ctx):
    global _ctx
    global _manager
    global _next_at
    global _ready_subscription
    global _tick_subscription
    global _shutdown_subscription

    # Метод должен переносить и частично выполненный setup: менеджер вызовет
    # его при откате после исключения.
    if _ready_subscription is not None:
        ctx.off(READY, _ready_subscription)
    if _tick_subscription is not None:
        ctx.off(TICK, _tick_subscription)
    if _shutdown_subscription is not None:
        ctx.off(SHUTDOWN, _shutdown_subscription)

    _ready_subscription = None
    _tick_subscription = None
    _shutdown_subscription = None
    _next_at = None
    _manager = None
    _ctx = None
```

### Шаг 3. Настройка и включение

В локальном `settings.toml`:

```toml
hello_timer_interval = 60
hello_timer_text = "Небольшое напоминание от Феди"
```

Если устройство выключено, создайте/дополните `plugins_state.json`, сохранив все существующие ключи других плагинов:

```json
{
  "example_hello_enabled": true,
  "example_hello_status": "loaded",
  "example_hello_failures": 0,
  "example_hello_error": "",
  "hello_timer_enabled": true,
  "hello_timer_status": "disabled",
  "hello_timer_failures": 0,
  "hello_timer_error": ""
}
```

В работающем форке предпочтительнее вызвать владельца состояния:

```python
if kernel.plugins.enable("hello_timer"):
    kernel.ctx.log.info("hello_timer включён")
else:
    kernel.ctx.log.warning(
        "hello_timer не запущен: {}",
        kernel.plugins.get_state("hello_timer")["error"],
    )
```

### Шаг 4. Потребление сообщения

Системный речевой плагин может безопасно отфильтровать сообщения:

```python
from fedyalib import PLUGIN_MESSAGE


def _on_plugin_message(event):
    if event.source != "hello_timer":
        return
    if event.get("kind") != "reminder":
        return
    text = event.get("text", "")
    if text:
        # Передать небольшую строку в неблокирующую очередь своего TTS-слоя.
        enqueue_short_speech(text)


def setup(ctx):
    ctx.on(PLUGIN_MESSAGE, _on_plugin_message)


def teardown(ctx):
    ctx.off(PLUGIN_MESSAGE, _on_plugin_message)
```

`enqueue_short_speech()` здесь — функция вашего речевого компонента, а не API `fedyalib`; реализация зависит от форка/аудиодрайвера.

---

## 6. Диагностика и политика сбоев плагина

### Что посмотреть в первую очередь

1. `ctx.log.last(10)` / `ctx.log.records()` — кольцевой журнал и сообщения ERROR.
2. `<plugin_id>_status` и `<plugin_id>_error` в `plugins_state.json`.
3. Совпадают ли имя каталога и `id` в `plugin.json`.
4. Есть ли callable `setup(ctx)`, не превышены ли лимиты файлов.
5. Не ниже ли `fedyaos.__version__`, `fedyalib.__version__` или известный `zest_version` требований манифеста.
6. Не остался ли обработчик после выгрузки: сравните `ctx.handlers(name)` до и после.

### Старт и runtime — разные политики

- Падение при старте опасно циклом перезагрузок, поэтому менеджер сразу ставит `broken` + `enabled=false` и сохраняет это решение.
- Единичная ошибка при обработке события не обязана отключать весь плагин: `fedyalib` продолжает цикл, а `guard()` накапливает `failures`.
- `record_failure()` по умолчанию откладывает Flash-запись; каждый десятый суммарный сбой и штатный `close()` сбрасывают счётчик на диск. При внезапном отключении питания последние незаписанные runtime-счётчики могут быть потеряны — это сознательный компромисс ради ресурса Flash.
- Если форк хочет отключать плагин после N runtime-сбоев, делайте это в отдельном системном наблюдателе, а не внутри диспетчера `emit()`. Перед отключением проверьте, что ресурсы плагина действительно освобождаются в `teardown()`.

### Ограничения автоматического отката подписок

Публичный `FedyaContext` позволяет запросить обработчики по имени (`handlers(name)`), но не перечислить все имена. Поэтому менеджер автоматически сравнивает подписки для `STANDARD_EVENTS` и четырёх событий OTA.

При `setup()`/`teardown()` плагина действуют дополнительные требования:

- любые подписки на собственные имена событий отписывайте в `teardown()` сами;
- подписки, создаваемые динамически после `setup`, храните и тоже снимайте сами;
- `teardown()` должен быть идемпотентным и безопасным после частичного `setup`;
- не удаляйте чужие handlers вызовом `off(name)` без второго аргумента.

Форк со своим постоянным набором событий может передать их в `PluginManager(..., tracked_events=(...))`, чтобы менеджер также отслеживал их автоматически.

---

## 7. Практикум: собственный форк Custom OS

### Шаг 1. Определите идентичность и границы

Скопируйте репозиторий и обновите `os.json`:

```json
{
  "name": "NurseryFedyaOS",
  "os_id": "nursery-fedya-os",
  "author": "your_nickname",
  "version": "0.1.0",
  "description": "Форк FedyaOS для детской комнаты с ночным режимом.",
  "min_zest_version": "10.0.0",
  "min_fedyalib_version": "0.1.0"
}
```

`os_id` должен быть стабильным, непустым, без пробелов, `/`, `\\` и `:`. Смена `os_id` у уже выпущенного продукта означает новый канал совместимости и OTA.

Различайте две версии:

| Версия | Где | Для чего |
|---|---|---|
| Версия продукта форка | `os.json["version"]` / `ctx.os_version` | Пользовательский релиз и проверка OTA |
| Версия ядра/совместимости | `fedyaos.__version__` | Проверка `plugin.json["min_fedya_os"]` |

Если форк лишь добавляет драйверы и не меняет контракт ядра, можно сохранить совместимую версию ядра. Если вы меняете публичный контракт FedyaOS для плагинов, версионируйте это явно и не объявляйте несовместимое ядро совместимым `0.1.x`.

### Шаг 2. Полный `code.py` форка

Добавим собственное событие ночного режима, сохранив штатную загрузку плагинов и порядок завершения:

```python
"""Точка входа NurseryFedyaOS."""

from fedyalib import BUTTON, ACTION_LONG_PRESS, get_logger
from fedyaos import create_kernel, event_name

boot_log = get_logger("nursery-fedya-os.boot")
kernel = None
ctx = None
night_mode_event = None


def _on_button(event):
    if event.get("action") != ACTION_LONG_PRESS:
        return
    if event.get("button") != "action":
        return
    # Собственное имя строго с префиксом os_id форка.
    ctx.emit(
        night_mode_event,
        {"enabled": True},
        source=ctx.os_id,
    )


def setup_fork(context):
    global night_mode_event
    night_mode_event = event_name(context.os_id, "night_mode")
    context.on(BUTTON, _on_button)
    # Инициализацию аудио/пинов форк выполняет здесь, в отдельных небольших
    # функциях с собственным try/except и явным освобождением ниже.


def shutdown_fork(context):
    context.off(BUTTON, _on_button)
    # Закройте PWM/аудио/файлы форка. Не удаляйте пользовательские конфиги.


try:
    kernel = create_kernel()
    ctx = kernel.ctx
    setup_fork(ctx)
    kernel.start()
    ctx.run(tick_period=kernel.tick_period)
except KeyboardInterrupt:
    pass
except Exception as error:
    boot_log.exception("NurseryFedyaOS остановлена", error)
finally:
    try:
        if ctx is not None:
            ctx.shutdown()
            shutdown_fork(ctx)
    finally:
        if kernel is not None:
            kernel.close()
```

В этом примере `_on_button` вызывается через `ctx.emit()`, поэтому исключение внутри не остановит цикл. Если аппаратная инициализация может не завершиться, храните состояние и делайте `shutdown_fork()` идемпотентным.

Можно упростить запуск через `kernel.run()` — он сам выполняет `ctx.shutdown()` и `kernel.close()`. Но если у форка есть собственный `shutdown_fork`, явный `try/finally` выше нагляднее и сохраняет точный порядок освобождения ресурсов.

### Шаг 3. Подключите аппаратные события

Драйвер кнопки не должен знать о каждом плагине; он публикует стандартный контракт:

```python
from fedyalib import ACTION_PRESS

# Вызов из обработчика реального GPIO-драйвера после debounce:
kernel.emit_button(ACTION_PRESS, button="action")
```

Речевой конвейер публикует только допустимые состояния:

```python
from fedyalib import VOICE_LISTENING, VOICE_SPEAKING, VOICE_IDLE

kernel.emit_voice(VOICE_LISTENING)
kernel.emit_voice(VOICE_SPEAKING, text="Короткий ответ")
kernel.emit_voice(VOICE_IDLE)
```

Текст передаётся подписчикам, но системный хук FedyaOS его не логирует. Не отправляйте `text` там, где достаточно состояния.

Сетевой монитор сообщает фактическое состояние, а не желаемое:

```python
from fedyalib import NET_CONNECTED, NET_DISCONNECTED

# После реального подключения Wi-Fi:
kernel.emit_net_status(NET_CONNECTED)
# После реального обрыва:
kernel.emit_net_status(NET_DISCONNECTED)
```

Если отдельный `NET_STATUS` не отправляется, `HttpClient` всё равно проверяет `wifi.radio.connected`; OTA в состоянии `None` может проверить сеть через SDK.

### Шаг 4. Своя политика поверх ядра

Полезные точки расширения:

- `kernel.ctx` — публичный контекст SDK;
- `kernel.plugins` — включение, выгрузка, диагностика плагинов;
- `kernel.updater` — ручная проверка/установка, `last_result`, `installed_version`;
- `kernel.emit_button()` / `emit_voice()` / `emit_net_status()` — валидация стандартных событий;
- `PluginManager(..., tracked_events=(...))` — при создании собственной компоновки ядра, если нужно автоматически отслеживать дополнительные имена.

Не добавляйте неофициальные методы или поля в объекты `fedyalib` (`ctx.register`, `ctx.os` и т. п.). Публичные сервисы форка держите в собственных классах/модулях и передавайте их явно системным компонентам; обычный плагин должен обходиться контрактом `ctx` и документированным API FedyaOS.

### Шаг 5. Подготовьте канал OTA форка

Пользователь задаёт собственный `api_base_url`. Сервер форка возвращает `update.json` с **его** `os_id`:

```json
{
  "name": "NurseryFedyaOS",
  "os_id": "nursery-fedya-os",
  "author": "your_nickname",
  "version": "0.2.0",
  "description": "Плавный ночной режим и исправление кнопки",
  "min_zest_version": "10.0.0",
  "min_fedyalib_version": "0.1.0",
  "files": [
    {
      "url": "nursery-fedya-os/0.2.0/code.py",
      "path": "code.py"
    },
    {
      "url": "nursery-fedya-os/0.2.0/nursery.py",
      "path": "nursery.py"
    },
    {
      "url": "nursery-fedya-os/0.2.0/os.json",
      "path": "os.json"
    }
  ]
}
```

Все URL в примере относительные к пользовательскому `api_base_url`; конкретный домен в код не вшивается. Используйте HTTPS, отдавайте корректный `Content-Length`, храните артефакты неизменяемыми после публикации версии. Никогда не добавляйте в `files` пользовательские четыре зарезервированных файла — ни в корне, ни в подкаталогах, ни в другом регистре.

После установки дождитесь безопасного момента (например, `VOICE_IDLE`, отсутствие записи/воспроизведения) и только тогда инициируйте перезагрузку своим системным компонентом. Само ядро намеренно не перезагружает устройство.

---

## 8. Тестирование без риска для устройства

### Host-тесты на CPython

Импортируемое подмножество FedyaOS можно тестировать на CPython вместе с исходниками реальной `fedyalib`, подменяя только сеть/железо. Это не заменяет запуск на Zest, но быстро находит ошибки жизненного цикла и OTA.

Пример ограниченного цикла без бесконечного ожидания:

```python
import tempfile

from fedyaos import create_kernel

root = tempfile.mkdtemp(prefix="fedya-host-")
# Скопируйте в root тестовые os.json/plugins перед этим вызовом.
kernel = create_kernel(base_dir=root, zest_version="10.0.0")
kernel.start()
kernel.run(tick_period=0.01, max_ticks=2)
assert not kernel.ctx.running
```

Готовый набор тестов лежит в `tests/test_host.py`; запуск:

```bash
FEDYALIB_PATH=/path/to/fedyalib python3 -m unittest discover -s tests -v
```

В host-окружении у `sys` нет CircuitPython-функции `print_exception` — как и на Zest 10. Это позволяет эмулировать прошивку: тесты проверяют, что `fedyaos.log_exception()` печатает traceback через `traceback.print_exception`, а внутри `fedyalib` ошибка не теряется. В runtime-коде плагина импортируйте `traceback` только внутри ветки диагностики (`fedyaos.compat` делает это лениво), чтобы не тратить RAM на импорт при старте.

Для OTA используйте fake HTTP с тем же контрактом `HttpClient`:

- `get_json(path, timeout=None)`;
- `get_raw(url)` → response с `headers`, `content`, `close()`;
- `close_response(response)`;
- `close()`.

Обязательно покройте тестами:

1. отсутствует `api_base_url` — нет обращения к `ctx.http`;
2. совпадение/расхождение `os_id`;
3. старую, текущую, новую и несовместимую версии;
4. защищённый путь в корне, подкаталоге и верхнем регистре;
5. `../`, абсолютный путь, дубликат целей, отсутствие `os.json`;
6. несовпадение staged `os.json` с `update.json`;
7. отсутствие/неверный `Content-Length` и превышение лимита;
8. исключение на втором/последнем `rename` — все предыдущие файлы откатились;
9. плагин, бросающий исключение до и после `ctx.on()` в `setup()`;
10. `SHUTDOWN` получен раньше `teardown()`, после `close()` ссылок/подписок нет.

### Проверка на Zest / ESP32-S3 N16R8

1. Сначала тестируйте на отдельном устройстве с резервной копией всего `CIRCUITPY`; прошивка — Zest 10.x, HTTP-зависимости — из `10.x` bundle.
2. Проверьте холодный старт без Wi-Fi, с Wi-Fi и с пустым `api_base_url`.
3. Проверьте serial-лог, свободную память до/после загрузки плагинов и после нескольких сотен тиков.
4. Включите сломанный тестовый плагин, перезагрузите дважды: после первого старта он должен быть `broken`/`enabled=false`, второй старт не должен его импортировать.
5. Выполните OTA на тестовый релиз, затем перезагрузите и убедитесь, что `os.json["version"]` изменился, а четыре защищённых файла побайтно сохранились.
6. Отдельно проверяйте отключение питания на стадии скачивания и на стадии применения на **тестовом** стенде; сохранённые `.bak` не удаляйте до восстановления.

### Чек-лист проверки на Zest 10.x

- [ ] `fedyalib.__version__ == "0.1.0"`, `fedyaos.runtime_version()` возвращает `10.x.y`.
- [ ] `os.json` с `min_zest_version = "10.0.0"` проходит `create_kernel()` без предупреждений.
- [ ] Падение плагина при `setup()` печатает traceback на консоль (проверка `log_exception` на 10.x).
- [ ] `example_hello` в `plugins_state.json` имеет `status = "loaded"`, повторный старт не импортирует `broken`.
- [ ] `settings.toml`, `user_config.json`, `plugins_state.json`, `state.json` после OTA побайтно не изменились.
- [ ] Свободная память (`gc.mem_free()`) после загрузки плагинов и после 500 тиков не деградирует.

---

## 9. Чек-листы перед публикацией

### Плагин

- [ ] Каталог и `id` совпадают, соответствуют `lower_snake_case` и лимиту 48 символов.
- [ ] `plugin.json` валиден; указаны реальные `min_fedya_os` / `min_zest` (для Zest 10.x — `10.0.0`).
- [ ] `main.py` самодостаточен, имеет синхронный `setup(ctx)`, не делает работу при простом импорте без необходимости.
- [ ] Нет запрещённых CPython-модулей, runtime-аннотаций, секретов и backend URL.
- [ ] Нет вызовов `sys.print_exception`; диагностика идёт через `fedyaos.log_exception`/`traceback.print_exception`.
- [ ] Сохранены точные handlers/wrappers; `teardown(ctx)` снимает все подписки, включая динамические и собственные события.
- [ ] Нет `ctx.off(name)` без handler, `sys.exit()`, записи Flash на каждом тике и логирования приватных данных.
- [ ] Строки/файлы ограничены, долгие операции разбиты, глобальные ссылки очищаются.
- [ ] Проверены падение `setup()`, падение handler, повторное включение и штатное завершение.

### Форк

- [ ] В `os.json` заполнены все поля и изменён стабильный `os_id`.
- [ ] Версия продукта и версия совместимости ядра различимы и обновлены корректно.
- [ ] Сохранён публичный контракт `fedyalib`; приватные поля SDK не используются.
- [ ] Собственные события имеют префикс `ctx.os_id + ":"`.
- [ ] `code.py` гарантирует `ctx.shutdown()` в `finally` и освобождает ресурсы форка.
- [ ] GPIO/аудио/TTS не блокируют цикл бесконечно и корректно закрываются.
- [ ] Канал OTA выдаёт только ваш `os_id`; нет секретов и URL сервера по умолчанию.

### OTA-релиз

- [ ] `version` выше предыдущей по `compare_versions()`, `os_id` неизменен для канала.
- [ ] Все изменённые файлы перечислены ровно один раз; корневой `os.json` присутствует.
- [ ] Скачанный `os.json` совпадает с `update.json` по `os_id` и `version`.
- [ ] Нет `settings.toml`, `user_config.json`, `plugins_state.json`, `state.json` в любом регистре/каталоге; нет `..`, абсолютных и `.tmp`/`.bak` целей.
- [ ] Каждый файл и весь пакет укладываются в лимиты RAM/Flash; сервер отправляет `Content-Length`.
- [ ] Используется HTTPS; артефакты версии immutable; секреты не передаются в URL.
- [ ] Проверены успешная установка, сетевая ошибка, битый пакет, откат `rename` и перезагрузка после `update_applied`.
