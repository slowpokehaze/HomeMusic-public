# HomeMusic — журнал изменений

> Зачем этот файл: по нему видно, что менялось, когда и почему, без раскопок в git-истории.
> Формат: дата — файл(ы) — что изменено и зачем — коммит.
> Операционные детали (прокси, cookies, живые проверки) — в `C:\Users\User\HANDOFF-HomeMusic.md`.

## 2026-12-28 — превью-фильтры, источник hotplayer, фикс зависаний пула (готовится к коммиту)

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
  файлов не доходят до плеера. Обычная копия (в тестах — с моком probe) играет как раньше.
- **Тесты:** `test_ytdlp.py` (детекция превью-форматов; `fetch` отказывается качать превью),
  `test_reuploads.py` (`enrich` помечает превью; смешанные форматы — не превью), `test_select.py`
  (ранжирование выбрасывает `preview_only`), `test_listen.py` (локальная копия-превью отбраковывается,
  нечитаемый файл отбраковывается; обычная копия с моком probe проходит иPlayed).

### 3. Новый источник hotplayer.ru (полные файлы, работает без прокси)
- **Файл `hub/app/providers/hotplayer.py` (новый):** поиск `/?s=<query>` (40 строк на страницу),
  разбор `li.track`; страница `/?dl=<id>` (`a.dl-card__btn--download`) — свежая подписанная ссылка на
  полный файл (на деле m4a/audio-mp4); `fetch` через `hitmoz.download_audio`, `stream` отдаёт прямую
  ссылку, `streams=True`. Поиск: сначала `artist title [version]`; если среди результатов нет пары
  artist+title (по `artist_sim`/`title_sim` ≥ 0.85) — fallback на artist-only; дедуп по `provider_id`,
  совпадения ставятся первыми. Сайт ищет «свободно»: «Кино Группа крови» заваливают «группа Кино»
  других исполнителей — потому fallback.
- **hotplayer — строго последний источник:** стоит в конце обоих списков (`ru`/`default`), и выбор
  источника везде идёт по порядку — префетч и тап берут первый источник по списку, у которого файл
  нашёлся (и открылся, если это префетч/повторный выбор), скачивание пробует источники по очереди до
  успеха. Позже в списке источник никогда не предпочитается более раннему: hotplayer используется,
  только если все остальные не нашли (напр. YouTube просит «не робот»).
- **Файл `hub/app/config.py`:** `HotplayerCfg` (base_url, rate_per_sec), поле `hotplayer` в `AppConfig`;
  дефолты `SourcesCfg.ru/default` приведены к фактическому порядку из `config.yaml` (ru: hitmoz,
  soundcloud, hitmos_fm, yt_reupload, ytdlp + hotplayer; default: hitmoz, soundcloud, ytdlp + hotplayer).
- **Файл `hub/app/services.py`:** регистрация `"hotplayer": HotplayerProvider(cfg.hotplayer)`.
- **Файлы `config.example.yaml` / `config.yaml` (корень репо):** секция `hotplayer`, hotplayer в конец
  обоих списков источников (относительный порядок прежних не менялся).
- **Тесты `hub/tests/test_hotplayer.py` (новый)** + фикстуры `hub/tests/fixtures/hotplayer/*.html`
  (живые страницы, снятые 28.12): разбор поиска/страницы, fallback-логика, дедуп, `enrich`.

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
  пытаются и падают). План: перевыгрузить cookies из профиля (см. HANDOFF) — тогда hotplayer останется
  запасным источником, а не основным для YouTube-треков.
