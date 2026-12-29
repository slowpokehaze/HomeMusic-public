# HomeMusic — журнал изменений

> Зачем этот файл: по нему видно, что менялось, когда и почему, без раскопок в git-истории.
> Формат: дата — файл(ы) — что изменено и зачем — коммит.
> Операционные детали (прокси, cookies, живые проверки) — в `C:\Users\User\HANDOFF-HomeMusic.md`.

## 2026-12-29 — быстрый отказ на «мёртвом» соединении

### 1. Connect-таймаут 15 с → 8 с (все клиенты `make_client`)
- **Симптом:** лежащий источник (в этот раз `rus.hitmotop.com` молчал на TLS-фазе) стоил каждому треку
  15–30 с ожидания на кандидата: `open_stream` перебирает кандидатов по очереди, каждый висит на
  `ConnectTimeout` полный срок, и только потом берётся следующий источник. У пользователя — «трек грузится
  2 минуты» (два таймаута подряд + fallback).
- **Уточнение:** это про *тишину* (хост не отвечает вообще — ошибку поймать нельзя, есть только дедлайн).
  Активные ошибки (refused, TLS-обрыв, HTTP 4xx/5xx, HTML вместо аудио) переключали источник мгновенно и
  раньше. Read-таймаут (30 с) не тронут: медленно, но качающийся файл дотянется. Полностью «не ждать
  тишину» решается только hedged-запросами (параллельный старт следующего кандидата при молчании
  предыдущего) — на будущее.
- **Файл `hub/app/net.py`:** `make_client` — `httpx.Timeout(timeout, connect=15)` → `connect=8`.
- **Тесты:** 1172 passed, 2 skipped.
- **Коммит:** см. git (Hub: fail dead upstream connects faster).

---

## 2026-12-28 — превью-фильтры, фикс зависаний пула (hotplayer добавлялся и был вычеркнут)

### 1. Зомби-соединения в пуле httpcore — «файлы не открываются» и вечное «Загрузка…»
- **Симптом:** через некоторое время работы хаба любой файл hitmoz/hitmos_fm не открывается («Источники
  недоступны: hitmoz: файлы не открываются»), треки висят на «Загрузка…» по 60–90 с и падают 502. Помогал
  только перезапуск контейнера. В логах — `PoolTimeout('')` на `_media`-клиенте; в контейнере 53 сокета
  к прокси в `CLOSE_WAIT`.
- **Причина (воспроизведено экспериментально):** баг httpcore 1.0.9 `AsyncTunnelHTTPConnection.handle_async_request`.
  Если CONNECT через HTTP-прокси прошёл, а `start_tls` упал/отменился (таймаут `connect=…`, отмена задачи,
  `wait_for`), старое `self._connection` остаётся в пуле в состоянии ACTIVE: `is_closed()==False`, слот не
  освобождается. После `max_connections` (100 у `_media`) каждый запрос навсегда падает `PoolTimeout`.
- **Файл `hub/app/net.py`:** `_patch_httpcore_tunnel_leak()` — при импорте `app.net` заменяет
  `AsyncTunnelHTTPConnection.handle_async_request` копией логики httpcore 1.0.9, где вся фаза построения
  туннеля (CONNECT-запрос, проверка статуса, `start_tls`, создание HTTP/1.1/2-соединения) обёрнута в
  `try/except BaseException`: при любой ошибке/отмене полусобранное `self._connection` закрывается
  (`aclose()` под `AsyncShieldCancellation`) и пул видит `is_closed()` и удаляет соединение. Идемпотентно
  (флаг `_hm_tunnel_cleanup`), применяется только к httpcore 1.0.9 (проверка версии), откат к оригиналу —
  просто удалить вызов. Нельзя оборачивать оригинальный метод снаружи: при отмене задачи, ждущей
  `_connect_lock`, обёртка закрыла бы чужое соединение.
- **Файл `hub/app/listen.py`:** в `open_stream` `httpx.PoolTimeout` обрабатывается отдельно — цикл
  перебора источников завершается сразу (`break`), а не ждёт ещё 30 с на каждом следующем источнике.
- **Тесты `hub/tests/test_net.py`** (фейковые `AsyncNetworkBackend`/поток): 4 упавших CONNECT/TLS при
  `max_connections=2` не оставляют соединений в пуле, следующий запрос проходит; отмена запроса
  посреди CONNECT не отравляет пул; отмена задачи, ждущей `_connect_lock`, не закрывает соединение,
  которое строит первая задача; отказ прокси (CONNECT 403) закрывает соединение и пул восстанавливается.

### 2. Превью (30 с) больше не играют вместо песни
- **Причина:** треки SoundCloud Go+: у yt-dlp только preview-форматы (`hls_mp3_1_0_preview` и т.п.,
  30 с), а в поиске/каталоге длительность полная — скачанный сниппет играл как «вся песня».
- **Файл `hub/app/providers/ytdlp.py`:** `is_preview_format()` / `preview_only()`; в `fetch` после
  `extract_info(process=False)` — если все форматы превью, `ProviderError` (следующий источник).
- **Файл `hub/app/providers/reuploads.py`:** `SoundcloudProvider.enrich` помечает кандидата
  `extra["preview_only"]=True`, когда на странице трека только превью-форматы.
- **Файл `hub/app/matching/select.py`:** `rank_candidates` выбрасывает кандидатов с `preview_only`.
- **Файл `hub/app/listen.py`:** `_fetch_local(ref, cand, expected_s)` после скачивания локальной копии
  прогоняет `probe.probe()` (ffprobe): файл не открывается → ошибка; длительность не совпадает с
  ожидаемой (`c.duration_s` из каталога) больше допуска → ошибка и удаление копии. Превью и битые
  файлы не доходят до плеера. Обычная копия (в тестах — с моком probe) играет как раньше.
- **Тесты:** `test_ytdlp.py` (детекция превью-форматов; `fetch` отказывается качать превью),
  `test_reuploads.py` (`enrich` помечает превью; смешанные форматы — не превью), `test_select.py`
  (ранжирование выбрасывает `preview_only`), `test_listen.py` (локальная копия-превью отбраковывается,
  нечитаемый файл отбраковывается; обычная копия с моком probe играет как раньше).

### 3. Источник hotplayer.ru — добавлен и в тот же день вычеркнут
- Сначала был добавлен (провайдер `hub/app/providers/hotplayer.py`, поиск `/?s=`, страница `/?dl=<id>`
  со свежей подписанной ссылкой на полный файл, fallback поиска на artist-only, тесты + живые фикстуры;
  стоял последним в обоих списках источников — использовался, только если остальные не нашли).
- **28.12, по решению пользователя, вычеркнут полностью.** Причина: суть проекта — незацензуренные
  треки, а hotplayer не гарантирует оригинал (каверы, чужие версии, цензурированные копии) — «там хуита
  полная». Удалены провайдер, регистрация в `services.py`, `HotplayerCfg` и поле в `config.py`, секция
  и упоминания в `config.yaml`/`config.example.yaml`, тесты `test_hotplayer.py` и фикстуры. Списки
  источников вернулись к: ru `[hitmoz, soundcloud, hitmos_fm, yt_reupload, ytdlp]`,
  default `[hitmoz, soundcloud, ytdlp]`. Записи о нём в журнале и HANDOFF оставлены для истории.

### 4. Коммиты за 25.12 (для полноты истории)
- `75de0e5` Hub: survive an interrupted hitmoz domain check (KeyError('error'))
- `c74f5bb` Hub: re-pick the source when a downloads-only file cannot be fetched
- `6d5b346` Hub: match duo credits by their lead artist (Kinar vs Kinar & Custer)
- `fd2705b` Tests: keep the operator's YTDLP_COOKIES_FILE out of the suite
- `25ee8ba` Hub: fail fast when hitmos.fm domains are down
- `cbfb7cf` Hub: bound each source search in the Files tab

### Не сделано (известные хвосты)
- Cookies YouTube снова протухли (файл `D:\music\.youtube-cookies.txt` 1946 байт вместо 3545, YouTube
  просит «не робот»); из-за этого выбор источника для YouTube-треков занимает ~40 с (yt_reupload+ytdlp
  пытаются и падают). План: перевыгрузить cookies из профиля (см. HANDOFF).
