# Share: рабочий апрув в Telegram, живой revoke/pause и сериализация relay

## Контекст

На ревью модуля P2P-обмена `src/session_recall/share/` (ветка `neon/share-approval`)
выявились три дефекта на границах безопасности и доставки:

1. **Апрув в Telegram не срабатывал на реальной ветке MarkdownV2.**
   `NotifyLoop._say_preview()` (`share/notify.py`) сначала отправляет превью через
   `approval.preview(cand, markdown=True)` с `parse_mode="MarkdownV2"`. В
   Markdown-формате (`share/approval.py`) в заголовке отсутствовал идентификатор
   `[id vверсия]`, который ищет `notify._cand_ref()` по regex `^\[id vверсия\]` в
   `reply_to_message.text`. Существующий тест `tests/test_share_approval.py`
   проходил случайно: заглушка `FakeApi.send_message()` не принимала аргумент
   `parse_mode`, бросала `TypeError`, и `except Exception:` молча уводил тест в
   резервную текстовую ветку. Кроме того, `_handle()` игнорировал версию из
   цитируемого превью (`_preview_version`), а `_cand_ref()` не отличал сообщение
   бота от ответа на чужое/пользовательское сообщение.
2. **`share pause` и `share revoke` не действовали на уже запущенный процесс.**
   `TrustStore` (`share/trust.py`) читал `trust.json` один раз в `__init__`.
   Долгоживущие демоны `share serve` и `share notify` держат один экземпляр
   `TrustStore`, поэтому отзыв контакта или пауза из другого терминала не
   применялись до перезапуска процесса — контакт продолжал получать ответы.
   Дополнительно `_save()` писал в общий фиксированный файл `trust.tmp` без
   блокировки, из-за чего два одновременных процесса-писателя роняли друг друга
   с `FileNotFoundError` и перезаписывали чужие изменения.
3. **Гонка и потеря сообщений при двух получателях одной очереди в `relay.py`.**
   `relay.serve()` использует `ThreadingHTTPServer`, но `RelayStore.consume_mail()`
   (`share/relay.py`) не синхронизирован: два одновременных `GET /mail/<address>`
   делают общий `d.iterdir()`, затем `read_bytes()` + `unlink()`. Второй поток
   падает с `FileNotFoundError` (`RemoteDisconnected`), а сообщения, уже удалённые
   им до падения, теряются навсегда.

## Решение

1. **Единый якорь `[id vверсия]` в MarkdownV2-превью и строгая привязка ответа
   (`share/approval.py`, `share/notify.py`).**
   - `approval.preview(..., markdown=True)` начинает первую строку с code-span
     `` `[{cand.id} v{cand.version}]` `` до любого недоверенного текста
     (`peer_name`, `question`, фрагменты). Telegram рендерит этот code-span в
     `[id vверсия]` в начале `reply_to_message.text` — в той же позиции и формате,
     что и в plain-text ветке.
   - `_REF_RE` в `notify.py` принимает как отрендеренный Telegram-ом `[id vver]`,
     так и сырой `` `[id vver]` `` в позиции `^`.
   - `_cand_ref()` отклоняет ответы на сообщения, где `reply_to_message.from.is_bot`
     явно `False` (не ломая старые тесты без поля `from`).
   - Ветка `/ok` в `NotifyLoop._handle()` сверяет набранный хеш версии и с версией
     в цитируемом превью (`parts[1] == preview_version`), и с актуальной версией
     кандидата на диске (`approval.approve`).
2. **Живая перечитка, fail-closed и блокировка записи в `TrustStore` (`share/trust.py`).**
   - Каждая читающая операция (`peers`, `get_by_address`, `get`, `inbox_addresses`,
     `allowed_projects`, `projects_for`, `paused`) перечитывает `trust.json` с диска
     через `_reload()`. Изменения `revoke`, `pause`, `resume`, `allow` из другого
     процесса вступают в силу на следующем же запросе и при `dispatch`/`own_message`.
   - Если `trust.json` удалён (`FileNotFoundError`) — возвращается пустое состояние
     (ни одного доверенного пира и проекта, все запросы отклоняются).
   - Если `trust.json` битый, усечённый или не проходит проверку схемы — `_reload()`
     не падает и не откатывается к устаревшему кешу в памяти, а переходит в
     fail-closed состояние `_State(peers=[], allowed_projects=[], paused=True)`:
     доступ закрыт всем, а `poll_once` не забирает и не теряет почту из relay до
     восстановления файла.
   - Все мутирующие методы (`add`, `revoke`, `allow_project`, `disallow_project`,
     `set_paused`) выполняют read-modify-write под `fcntl.flock(LOCK_EX)` на
     `.trust.json.lock`, строго парсят существующий файл (не перезатирая битый
     файл пустым состоянием) и сохраняют через уникальный временный файл
     `.trust.json.<pid>.<rand>.tmp` с `0600`, `fsync` и атомарным `os.replace`.
3. **Сериализация и атомарная запись в `RelayStore` (`share/relay.py`).**
   - `RelayStore` защищён `threading.Lock`: `consume_mail`, `post_mail`,
     `put_slot`, `get_slot`, `check_fetch` сериализованы.
   - `post_mail`, `put_slot` и `check_fetch` (`addrs.json`) пишут во временный
     dot-файл и публикуют его через `os.replace`; `_prune`, `post_mail` и
     `consume_mail` игнорируют dot-файлы и безопасно переживают исчезновение файла.
   - Протокол HTTP-relay не менялся.

## Почему

- **Якорь в нулевом байте сообщения (`^`)** гарантирует, что никакой недоверенный
  текст (даже legacy `peer.name` или цитата вопроса/сниппета) не может подделать
  ссылку на кандидата; code-span в MarkdownV2 не требует экранирования скобок
  снаружи и рендерится Telegram-ом ровно в `[id vверсия]`.
- **Двойная сверка версии (`preview_version` + `cand.version`)** закрывает
  TOCTOU-щель: ответ на устаревшее превью `v1` не одобрит пересобранную версию
  `v2`, даже если человек скопировал хеш `v2` в reply к старому сообщению.
- **Перечитка `trust.json` без stat-кеша** надёжнее кеширования по `mtime`:
  файл крошечный (~1 КБ, в page cache — микросекунды), зато нет гонки одинаковых
  меток времени или переиспользованных inode; а `_State(paused=True)` при битом
  файле одновременно закрывает доступ и бережёт почту в relay.
- **Блокировка в `RelayStore`** минимально и без смены протокола устраняет гонку
  внутри `ThreadingHTTPServer`. Более глубокая проблема — деструктивный `GET` без
  ACK и общий ящик для `req` и `resp` (где `share notify` и `share fetch` мешают
  друг другу) — требует уже изменения протокола relay (peek + ACK) или локального
  диспетчера/разделения ящиков и вынесена за рамки этого фикса.

## Что протестировали

- `tests/test_share_approval.py`: реалистичная заглушка `TelegramFakeApi`,
  валидирующая и рендерящая MarkdownV2 в `reply_to_message.text`; проверены
  `/ok`, `/no`, ответ владельца текстом по Markdown-ветке; fallback на plain text;
  ответ на чужое/не-бот/не-превью сообщение и чужой чат; две версии одного
  кандидата (ответ на старое превью с хешем `v1` и с хешем `v2`); повторный ответ;
  истёкший кандидат.
- `tests/test_share_preview_format.py`: обновлён ожидаемый заголовок в
  `test_peer_name_is_an_inert_code_span`, сохранена проверка отсутствия
  неэкранированных спецсимволов MarkdownV2.
- `tests/test_share_contacts.py`: живой `revoke` (включая отмену уже одобренного
  `dispatch`) и живые `pause`/`resume` из другого экземпляра `TrustStore`;
  удалённый `trust.json`; 8 вариантов битого/недописанного `trust.json` и
  восстановление после починки файла; отказ перезатирать битый файл записью;
  два реальных OS-процесса, одновременно пишущих в `trust.json`, при
  параллельном потоке-читателе.
- `tests/test_share_relay.py`: конкурентный `consume_mail` в `RelayStore` (10
  раундов по 25 сообщений) и два HTTP-клиента `HttpRelayTransport` поверх
  `ThreadingHTTPServer` на одном ящике (30 сообщений) — ноль ошибок, потерь и
  дублей.
- Полный прогон `pytest -q`: `1 failed, 704 passed, 3 deselected, 2 warnings`
  (единственное падение — известный нестабильный на `main` тест
  `tests/test_hub_http.py::test_two_pushes_from_one_member_at_once_never_get_a_500`).

## Отвергли

- **Хранение `message_id -> cand_id` в памяти `NotifyLoop`** — терялось бы при
  перезапуске демона (противоречит инварианту `notify.py`: привязка в самом
  тексте превью).
- **Кеширование `TrustStore` по `st_mtime_ns` или сохранение старого состояния
  при битом файле** — при битом файле возврат старого кеша оставил бы доступ
  отозванному контакту (fail-open).
- **Переход relay на протокол peek + explicit ACK в рамках этого фикса** —
  меняет API relay и всех клиентов (`HttpRelayTransport`); для устранения гонки
  в `relay.py:84–93` достаточно локальной сериализации `RelayStore`.

---
12.12.2026 · ветка `neon/share-approval`
