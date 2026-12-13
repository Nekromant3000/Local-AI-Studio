import { useCallback, useEffect, useState } from "react";
import { ChevronRight, Folder, FolderOpen, FolderPlus, HardDrive, Loader2 } from "lucide-react";
import clsx from "clsx";
import { api, extractErrorMessage, type FsBrowseResult, type FsEntry } from "../lib/api";
import Modal from "./Modal";

interface FolderBrowserModalProps {
  open: boolean;
  onClose: () => void;
  /** Выбрана папка: пользователь нажал «Выбрать эту папку». */
  onSelect: (dir: string) => void;
  title?: string;
  subtitle?: string;
  /** Начальный путь (например, текущая рабочая папка). */
  initialPath?: string | null;
}

/**
 * Веб-проводник по папкам ПК (GET /api/fs/browse): замена tkinter-диалога
 * `pick-folder`, который не работал при доступе с телефона по Tailscale/LAN.
 * Корень показывает диски и быстрые папки; внутри — подпапки с двойным кликом.
 */
export default function FolderBrowserModal({
  open,
  onClose,
  onSelect,
  title = "Выбор папки на ПК",
  subtitle = "Диски и папки локального компьютера · выбор применяется к текущему чату",
  initialPath,
}: FolderBrowserModalProps) {
  const [current, setCurrent] = useState<FsBrowseResult | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // Создание подпапки в текущей открытой директории (POST /api/fs/mkdir).
  const [creatingFolder, setCreatingFolder] = useState(false);
  const [folderName, setFolderName] = useState("");
  const [mkdirBusy, setMkdirBusy] = useState(false);

  const load = useCallback(async (path?: string | null) => {
    setLoading(true);
    setError(null);
    try {
      const result = await api.browseFs(path);
      setCurrent(result);
    } catch (err) {
      setError(extractErrorMessage(err));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (!open) return;
    setCurrent(null);
    setCreatingFolder(false);
    setFolderName("");
    void load(initialPath ?? null);
  }, [open, initialPath, load]);

  const openEntry = (entry: FsEntry) => {
    if (!entry.isDir) return;
    void load(entry.path);
  };

  const goParent = () => {
    if (current?.parent) void load(current.parent);
  };

  const createFolder = async () => {
    if (!current || mkdirBusy) return;
    const name = folderName.trim();
    if (!name) return;
    setMkdirBusy(true);
    setError(null);
    try {
      await api.mkdirFs(current.path, name);
      setCreatingFolder(false);
      setFolderName("");
      await load(current.path);
    } catch (err) {
      setError(extractErrorMessage(err));
    } finally {
      setMkdirBusy(false);
    }
  };

  return (
    <Modal
      open={open}
      onClose={onClose}
      icon={<FolderOpen size={16} />}
      title={title}
      subtitle={subtitle}
      size="lg"
      bodyClassName="p-0"
      footer={
        <>
          <button
            type="button"
            className="btn mr-auto"
            onClick={goParent}
            disabled={!current?.parent}
          >
            Наверх
          </button>
          <button
            type="button"
            className="btn"
            onClick={() => {
              setCreatingFolder((value) => !value);
              setFolderName("");
              setError(null);
            }}
            disabled={!current || current.isRoot}
            title="Создать подпапку в текущей открытой директории"
          >
            <FolderPlus size={13} />
            Новая папка
          </button>
          <button type="button" className="btn" onClick={onClose}>
            Отмена
          </button>
          <button
            type="button"
            className="btn btn-primary"
            disabled={!current || current.isRoot}
            onClick={() => current && onSelect(current.path)}
          >
            <FolderOpen size={13} />
            Выбрать эту папку
          </button>
        </>
      }
    >
      {/* Путь и индикатор загрузки */}
      <div className="flex items-center gap-2 border-b border-white/[0.06] bg-white/[0.015] px-4 py-2">
        <HardDrive size={12} className="flex-none text-ink-500" />
        <div className="min-w-0 flex-1 truncate font-mono text-[10.5px] text-ink-300" title={current?.path}>
          {current?.isRoot ? "Этот компьютер" : current?.path ?? "…"}
        </div>
        {loading ? <Loader2 size={12} className="spin flex-none text-ink-500" /> : null}
      </div>

      {/* Создание подпапки в текущей директории */}
      {creatingFolder && current && !current.isRoot ? (
        <div className="flex items-center gap-2 border-b border-white/[0.06] bg-white/[0.02] px-4 py-2">
          <FolderPlus size={12} className="flex-none text-accent-300/80" />
          <input
            autoFocus
            className="field h-7 flex-1 px-2 text-[11.5px]"
            placeholder="Имя новой папки…"
            value={folderName}
            onChange={(event) => setFolderName(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter") {
                event.preventDefault();
                void createFolder();
              } else if (event.key === "Escape") {
                setCreatingFolder(false);
                setFolderName("");
              }
            }}
            disabled={mkdirBusy}
          />
          <button
            type="button"
            className="btn btn-primary h-7 px-2.5 text-[10.5px]"
            onClick={() => void createFolder()}
            disabled={mkdirBusy || !folderName.trim()}
          >
            {mkdirBusy ? <Loader2 size={11} className="spin" /> : null}
            Создать
          </button>
        </div>
      ) : null}

      {error ? (
        <div className="px-4 py-6 text-center text-[11px] text-rose-300/90">{error}</div>
      ) : !current ? (
        <div className="flex items-center justify-center gap-2 px-4 py-10 text-[11px] text-ink-500">
          <Loader2 size={13} className="spin" />
          Загрузка папок…
        </div>
      ) : (
        <div className="max-h-[52vh] overflow-y-auto px-2 py-2">
          {current.entries.length === 0 ? (
            <div className="px-3 py-6 text-center text-[11px] text-ink-500">
              Папка пуста или недоступна
            </div>
          ) : (
            <ul className="space-y-0.5">
              {current.entries.map((entry) => (
                <li key={entry.path}>
                  <button
                    type="button"
                    className={clsx(
                      "flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-[11.5px] transition-colors",
                      entry.isDir
                        ? "text-ink-200 hover:bg-white/[0.05] hover:text-white"
                        : "cursor-default text-ink-500",
                    )}
                    onDoubleClick={() => openEntry(entry)}
                    onClick={() => openEntry(entry)}
                    title={entry.path}
                  >
                    {entry.name.match(/^[A-Z]:\\?$/i) ? (
                      <HardDrive size={13} className="flex-none text-amber-300/80" />
                    ) : (
                      <Folder size={13} className="flex-none text-accent-300/80" />
                    )}
                    <span className="min-w-0 flex-1 truncate">{entry.name}</span>
                    <ChevronRight size={12} className="flex-none text-ink-600" />
                  </button>
                </li>
              ))}
            </ul>
          )}
        </div>
      )}

    </Modal>
  );
}