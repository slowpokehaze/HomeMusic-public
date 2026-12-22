import { useCallback, useEffect, useState } from 'react';
import { api, exportFileUrl, libraryCoverUrl, withQuery } from '../api/client';
import type { ExportOut, LibAlbumOut, ReleaseType } from '../api/types';
import { Icon, type IconName } from '../components/Icon';
import { Button, Cover, Empty, ErrorState, Field, IconButton, Loading, Notice, ProgressBar, SectionTitle, Sheet, SkeletonRows, Spinner } from '../components/ui';
import { STANDALONE } from '../lib/embedded';
import { useHubEvent } from '../lib/events';
import { fmtSize, fmtWhen, recordTypeLabel, toIntOrNull, tracksWord } from '../lib/format';
import { useAsync, useDebounced } from '../lib/hooks';
import { Link, navigate } from '../lib/router';
import { attempt } from '../lib/ui';

const PAGE = 50;

export function LibraryPage({ initialQuery }: { initialQuery: string }) {
  const [q, setQ] = useState(initialQuery);
  const dq = useDebounced(q.trim(), 350);
  const [extra, setExtra] = useState<LibAlbumOut[]>([]);
  const [more, setMore] = useState<{ busy: boolean; done: boolean }>({ busy: false, done: false });
  const [createOpen, setCreateOpen] = useState(false);
  const [exportOpen, setExportOpen] = useState(false);
  const [exp, setExp] = useState<ExportOut | undefined>(undefined);
  const [exportBusy, setExportBusy] = useState(false);
  const res = useAsync((s) => api.libAlbums(dq, 0, PAGE, s), [dq]);
  // «Перенести музыку» lives here too: the app has no «Ещё»; the banner shows until the first import
  const imports = useAsync((s) => api.imports(s), []);
  const offerImport = imports.data?.length === 0 && !dq;

  useEffect(() => {
    setExtra([]);
    setMore({ busy: false, done: false });
    const target = withQuery('/library', { q: dq });
    if (window.location.hash !== '#' + target) navigate(target, { replace: true });
  }, [dq]);

  useHubEvent('library', () => res.reload(true));

  const loadExport = useCallback(async () => {
    try {
      setExp(await api.exportStatus());
    } catch {
      /* keep what the sheet already shows */
    }
  }, []);

  useEffect(() => {
    void loadExport();
  }, [loadExport]);

  // the export runs in the background: poll while it is building the archive
  const exportRunning = !!exp?.running;
  useEffect(() => {
    if (!exportRunning) return;
    const t = window.setInterval(() => void loadExport(), 2000);
    return () => window.clearInterval(t);
  }, [exportRunning, loadExport]);

  const startExport = async () => {
    setExportBusy(true);
    const r = await attempt(() => api.exportStart(), 'Экспорт запущен');
    setExportBusy(false);
    if (r) setExp({ ...r, running: true }); // the background task may not have flipped the flag yet
    else void loadExport(); // 409 «Экспорт уже идёт»: show the export that is actually running
  };

  const openExport = () => {
    setExportOpen(true);
    void loadExport();
  };

  const albums = [...(res.data ?? []), ...extra];
  const canMore = !more.done && (res.data?.length ?? 0) >= PAGE;

  const loadMore = async () => {
    setMore({ busy: true, done: false });
    const next = await attempt(() => api.libAlbums(dq, albums.length, PAGE));
    setExtra((x) => [...x, ...(next ?? [])]);
    setMore({ busy: false, done: !next || next.length < PAGE });
  };

  return (
    <div>
      <header className="pt-safe sticky top-0 z-20 bg-bg/95 px-4 pb-3 backdrop-blur">
        <div className="flex items-center justify-between pb-3 pt-4">
          <h1 className="text-2xl font-bold">Библиотека</h1>
          <div className="flex gap-1">
            <IconButton icon="transfer" label="Перенести музыку из другого сервиса" onClick={() => navigate('/import')} />
            <IconButton icon="upload" label="Загрузить файлы" onClick={() => navigate('/upload')} />
            <IconButton icon="download" label="Экспортировать музыку аккаунта" onClick={openExport} className="bg-fg !text-bg hover:!bg-fg/90" />
            <IconButton icon="plus" label="Создать свой альбом" onClick={() => setCreateOpen(true)} />
          </div>
        </div>
        <div className="relative">
          <Icon name="search" size={18} className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-dim" />
          <input className="input pl-10" type="search" placeholder="Поиск по альбомам" aria-label="Поиск по альбомам" value={q} onChange={(e) => setQ(e.target.value)} />
        </div>
      </header>

      {exp?.running && (
        <div className="mx-4 mb-4">
          <button type="button" className="card block w-full p-3 text-left hover:bg-hover" onClick={openExport}>
            <span className="flex items-center gap-3">
              <Spinner size={18} className="shrink-0 text-accent" />
              <span className="min-w-0 flex-1">
                <span className="block text-sm font-semibold">Экспорт музыки{exp.username ? ` (${exp.username})` : ''}</span>
                <span className="block text-xs text-muted">{exp.done} из {exp.total} треков</span>
              </span>
            </span>
            <ProgressBar value={exp.total ? exp.done / exp.total : 0} className="mt-2" />
          </button>
        </div>
      )}

      {STANDALONE && !dq && (
        // a browser has no app around it: the Navidrome library a player shows, then the files the Hub keeps
        <>
          <ul className="mx-4 mb-2 overflow-hidden rounded-xl bg-surface">
            <LibraryLink to="/liked" icon="heart" title="Понравившиеся" />
            <LibraryLink to="/playlists" icon="playlist" title="Плейлисты" />
            <LibraryLink to="/artists" icon="user" title="Исполнители" />
            <LibraryLink to="/lib/albums" icon="disc" title="Все альбомы" />
          </ul>
          <SectionTitle>Мои файлы</SectionTitle>
        </>
      )}
      {offerImport && (
        <Link to="/import" className="card mx-4 mb-4 flex items-center gap-3 p-3 hover:bg-hover">
          <Icon name="transfer" size={22} className="shrink-0 text-accent" />
          <span className="min-w-0 flex-1">
            <span className="block text-sm font-semibold">Перенести музыку из Яндекс Музыки</span>
            <span className="block text-xs text-muted">♥, плейлисты, любимые альбомы и исполнители</span>
          </span>
          <Icon name="chevron" size={18} className="shrink-0 text-dim" />
        </Link>
      )}
      {res.loading ? (
        <SkeletonRows />
      ) : res.error ? (
        <ErrorState text={res.error} onRetry={() => res.reload()} />
      ) : albums.length === 0 ? (
        dq ? (
          <Empty icon="search" title="Ничего не найдено" />
        ) : (
          <Empty icon="library" title="Библиотека пуста" text="Скачайте музыку через поиск или загрузите свои файлы.">
            <div className="mt-2 flex gap-2">
              <Button small variant="primary" icon="search" onClick={() => navigate('/search')}>
                Поиск
              </Button>
              <Button small icon="upload" onClick={() => navigate('/upload')}>
                Загрузить
              </Button>
            </div>
          </Empty>
        )
      ) : (
        <>
          <div className="grid grid-cols-2 gap-x-4 gap-y-5 px-4 pt-1 min-[520px]:grid-cols-3">
            {albums.map((a) => (
              <Link key={a.id} to={`/library/album/${a.id}`} className="min-w-0">
                <Cover src={a.has_cover ? libraryCoverUrl(a.id, 300) : null} alt={a.title} className="aspect-square w-full" icon="disc" />
                <div className="mt-2 truncate text-sm font-medium">{a.title}</div>
                <div className="truncate text-xs text-muted">{[a.album_artist, a.year].filter(Boolean).join(' · ')}</div>
                <div className="truncate text-xs text-dim">{[recordTypeLabel(a.release_type), tracksWord(a.track_count)].filter(Boolean).join(' · ')}</div>
              </Link>
            ))}
          </div>
          {canMore && (
            <div className="flex justify-center py-5">
              <Button busy={more.busy} onClick={loadMore}>
                Показать ещё
              </Button>
            </div>
          )}
        </>
      )}

      <CreateAlbumSheet open={createOpen} onClose={() => setCreateOpen(false)} />
      <ExportSheet open={exportOpen} onClose={() => setExportOpen(false)} exp={exp} busy={exportBusy} onStart={startExport} />
    </div>
  );
}

function ExportSheet({ open, onClose, exp, busy, onStart }: {
  open: boolean;
  onClose: () => void;
  exp: ExportOut | undefined;
  busy: boolean;
  onStart: () => void;
}) {
  const running = !!exp?.running;
  const files = exp?.files ?? [];
  const empty = !exp || exp.track_count === 0;
  return (
    <Sheet
      open={open}
      onClose={onClose}
      title="Экспорт музыки"
      footer={
        <Button variant="primary" block icon="download" busy={busy} disabled={running || empty} onClick={onStart}>
          {running ? 'Экспорт идёт…' : files.length ? 'Экспортировать ещё раз' : 'Экспортировать музыку'}
        </Button>
      }
    >
      {!exp ? (
        <Loading />
      ) : (
        <div className="space-y-4">
          {exp.track_count === 0 ? (
            <p className="text-sm text-muted">В библиотеке аккаунта пока нет файлов для экспорта.</p>
          ) : (
            <p className="text-sm text-muted">
              ZIP-архив со всей музыкой аккаунта из библиотеки: {tracksWord(exp.track_count)} · {fmtSize(exp.total_bytes)}.
              Внутри — папки «Исполнитель / Альбом».
            </p>
          )}
          {exp.error && <Notice kind="error">Экспорт завершился ошибкой: {exp.error}</Notice>}
          {running ? (
            <div>
              <div className="mb-1 flex justify-between text-sm">
                <span>Собираю архив{exp.username ? ` (${exp.username})` : ''}…</span>
                <span className="text-muted">{exp.done} из {exp.total}</span>
              </div>
              <ProgressBar value={exp.total ? exp.done / exp.total : 0} />
              <p className="mt-2 text-xs text-dim">Большая библиотека собирается небыстро. Окно можно закрыть — экспорт продолжится.</p>
            </div>
          ) : files.length > 0 ? (
            <div>
              <div className="mb-1.5 text-xs font-semibold uppercase tracking-wide text-dim">Готовые архивы</div>
              <ul className="overflow-hidden rounded-xl bg-bg">
                {files.map((f) => (
                  <li key={f.name} className="border-b border-line/60 last:border-0">
                    <a href={exportFileUrl(f.name)} download={f.name} className="flex min-h-14 items-center gap-3 px-3 py-2 hover:bg-hover">
                      <Icon name="download" size={20} className="shrink-0 text-accent" />
                      <span className="min-w-0 flex-1">
                        <span className="block truncate text-sm font-medium">{f.name}</span>
                        <span className="block text-xs text-muted">{fmtSize(f.bytes)} · {fmtWhen(f.created_at)}</span>
                      </span>
                      <Icon name="chevron" size={18} className="shrink-0 text-dim" />
                    </a>
                  </li>
                ))}
              </ul>
            </div>
          ) : (
            <p className="text-sm text-dim">Готовых архивов пока нет.</p>
          )}
        </div>
      )}
    </Sheet>
  );
}

function CreateAlbumSheet({ open, onClose }: { open: boolean; onClose: () => void }) {
  const [title, setTitle] = useState('');
  const [artist, setArtist] = useState('');
  const [year, setYear] = useState('');
  const [genre, setGenre] = useState('');
  const [type, setType] = useState<ReleaseType>('compilation');
  const [busy, setBusy] = useState(false);

  const create = async () => {
    setBusy(true);
    const a = await attempt(
      () => api.createAlbum({ title: title.trim(), album_artist: artist.trim() || 'Various Artists', year: toIntOrNull(year), genre: genre.trim() || null, release_type: type }),
      'Альбом создан',
    );
    setBusy(false);
    if (a) {
      onClose();
      navigate(`/library/album/${a.id}`);
    }
  };

  return (
    <Sheet
      open={open}
      onClose={onClose}
      title="Создать свой альбом"
      footer={
        <Button variant="primary" block busy={busy} disabled={!title.trim()} onClick={create}>
          Создать
        </Button>
      }
    >
      <p className="mb-4 text-sm text-muted">Пустой альбом или подборка: потом перенесите в него треки из других альбомов.</p>
      <div className="space-y-4">
        <Field label="Название">
          <input className="input" value={title} onChange={(e) => setTitle(e.target.value)} autoFocus />
        </Field>
        <Field label="Исполнитель альбома">
          <input className="input" value={artist} onChange={(e) => setArtist(e.target.value)} placeholder="Various Artists" />
        </Field>
        <div className="grid grid-cols-2 gap-3">
          <Field label="Год">
            <input className="input" inputMode="numeric" value={year} onChange={(e) => setYear(e.target.value.replace(/\D/g, '').slice(0, 4))} />
          </Field>
          <Field label="Жанр">
            <input className="input" value={genre} onChange={(e) => setGenre(e.target.value)} />
          </Field>
        </div>
        <Field label="Тип">
          <ReleaseTypeSelect value={type} onChange={setType} />
        </Field>
      </div>
    </Sheet>
  );
}

export function ReleaseTypeSelect({ value, onChange }: { value: ReleaseType; onChange: (v: ReleaseType) => void }) {
  return (
    <select className="input" value={value} onChange={(e) => onChange(e.target.value as ReleaseType)}>
      <option value="album">Альбом</option>
      <option value="single">Сингл</option>
      <option value="ep">EP</option>
      <option value="compilation">Сборник</option>
    </select>
  );
}

function LibraryLink({ to, icon, title }: { to: string; icon: IconName; title: string }) {
  return (
    <li className="border-b border-line/60 last:border-0">
      <Link to={to} className="flex min-h-14 items-center gap-4 px-4 py-2 hover:bg-fg/5">
        <Icon name={icon} size={22} className="text-accent" />
        <span className="min-w-0 flex-1">{title}</span>
        <Icon name="chevron" size={18} className="text-dim" />
      </Link>
    </li>
  );
}
