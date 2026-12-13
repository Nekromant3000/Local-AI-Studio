import { useCallback, useEffect, useState } from "react";
import { Loader2, MessageSquare, RotateCcw, Trash2 } from "lucide-react";
import { api, extractErrorMessage, type TrashItem } from "../lib/api";
import { formatDateTime } from "../lib/format";
import { useAppStore } from "../store/useAppStore";
import ConfirmDialog from "./ConfirmDialog";
import Modal from "./Modal";

interface TrashModalProps {
  open: boolean;
  onClose: () => void;
  /** Вызывается после любого изменения корзины (для счётчика в сайдбаре). */
  onChanged?: () => void;
  /** Вызывается после восстановления чата (для обновления списка чатов). */
  onRestored?: () => void;
}

/** Модальное окно «Корзина»: список удалённых чатов, восстановление и
 *  безвозвратное удаление (с подтверждением). */
export default function TrashModal({ open, onClose, onChanged, onRestored }: TrashModalProps) {
  const setNotice = useAppStore((state) => state.setNotice);
  const setError = useAppStore((state) => state.setError);

  const [items, setItems] = useState<TrashItem[]>([]);
  const [loading, setLoading] = useState(false);
  const [restoring, setRestoring] = useState<string | null>(null);
  const [deleting, setDeleting] = useState<TrashItem | null>(null);
  const [clearing, setClearing] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const response = await api.listTrash();
      setItems(response.items);
    } catch (error) {
      setError(`Корзина: ${extractErrorMessage(error)}`);
    } finally {
      setLoading(false);
    }
  }, [setError]);

  useEffect(() => {
    if (open) void load();
  }, [open, load]);

  const handleRestore = async (item: TrashItem) => {
    if (restoring) return;
    setRestoring(item.filename);
    try {
      const result = await api.restoreTrashItem(item.filename);
      setItems((current) => current.filter((entry) => entry.filename !== item.filename));
      setNotice(`Чат «${result.title}» восстановлен`);
      onChanged?.();
      onRestored?.();
    } catch (error) {
      setError(`Восстановление: ${extractErrorMessage(error)}`);
    } finally {
      setRestoring(null);
    }
  };

  const handleDeleteForever = async () => {
    if (!deleting) return;
    try {
      await api.deleteTrashItem(deleting.filename);
      setItems((current) => current.filter((entry) => entry.filename !== deleting.filename));
      setNotice(`Чат «${deleting.title}» удалён безвозвратно`);
      onChanged?.();
    } catch (error) {
      setError(`Удаление: ${extractErrorMessage(error)}`);
    }
  };

  const handleEmpty = async () => {
    if (clearing) return;
    setClearing(true);
    try {
      const result = await api.emptyTrash();
      setItems([]);
      setNotice(`Корзина очищена: удалено ${result.removed} чатов`);
      onChanged?.();
    } catch (error) {
      setError(`Очистка корзины: ${extractErrorMessage(error)}`);
    } finally {
      setClearing(false);
    }
  };

  return (
    <>
      <Modal
        open={open}
        onClose={onClose}
        title="Корзина"
        subtitle={
          items.length
            ? `Удалённых чатов: ${items.length}. Восстановите или удалите их безвозвратно.`
            : "Удалённые чаты появятся здесь."
        }
        icon={<Trash2 size={17} />}
        size="md"
        footer={
          <>
            <button type="button" className="btn btn-ghost" onClick={onClose}>
              Закрыть
            </button>
            <button
              type="button"
              className="btn btn-danger"
              onClick={() => setClearing(true)}
              disabled={!items.length || clearing}
              title="Удалить все чаты из корзины безвозвратно"
            >
              {clearing ? <Loader2 size={14} className="spin" /> : <Trash2 size={14} />}
              Очистить корзину
            </button>
          </>
        }
      >
        {loading && !items.length ? (
          <div className="space-y-1.5">
            {Array.from({ length: 3 }).map((_, index) => (
              <div
                key={index}
                className="h-14 animate-pulse rounded-xl border border-white/[0.04] bg-white/[0.02]"
              />
            ))}
          </div>
        ) : items.length ? (
          <div className="space-y-1.5">
            {items.map((item) => (
              <div
                key={item.filename}
                className="group flex items-center gap-3 rounded-xl border border-white/[0.06] bg-white/[0.02] px-3 py-2.5"
              >
                <div className="min-w-0 flex-1">
                  <div className="truncate text-[12px] font-medium text-ink-200" title={item.title}>
                    {item.title}
                  </div>
                  <div className="mt-0.5 flex items-center gap-2 text-[9.5px] text-ink-500">
                    <span>Удалён: {formatDateTime(item.deletedAt)}</span>
                    {item.messageCount !== null ? (
                      <span className="inline-flex items-center gap-0.5">
                        <MessageSquare size={9} />
                        {item.messageCount} сообщ.
                      </span>
                    ) : null}
                  </div>
                </div>
                <button
                  type="button"
                  className="btn btn-secondary flex-none !py-1 text-[10.5px]"
                  onClick={() => void handleRestore(item)}
                  disabled={restoring !== null}
                  title="Восстановить чат в список"
                >
                  {restoring === item.filename ? (
                    <Loader2 size={12} className="spin" />
                  ) : (
                    <RotateCcw size={12} />
                  )}
                  Восстановить
                </button>
                <button
                  type="button"
                  className="icon-btn flex-none hover:!text-rose-300"
                  onClick={() => setDeleting(item)}
                  title="Удалить навсегда"
                >
                  <Trash2 size={13} />
                </button>
              </div>
            ))}
          </div>
        ) : (
          <div className="px-4 py-12 text-center">
            <Trash2 size={26} className="mx-auto mb-2 text-ink-600" />
            <div className="text-[11.5px] text-ink-300">Корзина пуста</div>
            <div className="mt-1 text-[10px] text-ink-500">
              Удалённые чаты будут появляться здесь.
            </div>
          </div>
        )}
      </Modal>

      <ConfirmDialog
        open={Boolean(deleting)}
        title="Удалить навсегда?"
        description={
          <p>
            Чат <span className="text-white">{deleting?.title}</span> будет удалён из корзины
            безвозвратно. Отменить это действие невозможно.
          </p>
        }
        confirmLabel="Удалить навсегда"
        onConfirm={handleDeleteForever}
        onClose={() => setDeleting(null)}
      />

      <ConfirmDialog
        open={clearing}
        title="Очистить корзину?"
        description={
          <p>
            Удалить все {items.length} чатов из корзины навсегда? Отменить это действие
            невозможно.
          </p>
        }
        confirmLabel="Очистить корзину"
        onConfirm={handleEmpty}
        onClose={() => setClearing(false)}
      />
    </>
  );
}
