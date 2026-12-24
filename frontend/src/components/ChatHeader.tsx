import { useEffect, useRef, useState } from "react";
import {
  Brain,
  Check,
  Cloud,
  CloudOff,
  Loader2,
  Menu,
  PanelRight,
  Pencil,
  RefreshCw,
  Save,
  VenetianMask,
  X,
  Zap,
} from "lucide-react";
import clsx from "clsx";
import { api, extractErrorMessage } from "../lib/api";
import { isThought } from "../lib/frames";
import { useAppStore } from "../store/useAppStore";
import ConfirmDialog from "./ConfirmDialog";
import RequestInspectorModal from "./RequestInspectorModal";

interface ChatHeaderProps {
  onToggleSidebar: () => void;
  onToggleRight: () => void;
  rightOpen: boolean;
  sidebarOpen: boolean;
}

function SaveIndicator() {
  const saveState = useAppStore((state) => state.saveState);
  const dirty = useAppStore((state) => state.dirty);
  const generating = useAppStore((state) => state.generating);

  if (generating) {
    return (
      <span className="badge border-accent-400/25 bg-accent-500/[0.08] text-accent-200">
        <Loader2 size={10} className="spin" />
        генерация
      </span>
    );
  }
  if (saveState === "saving") {
    return (
      <span className="badge">
        <Loader2 size={10} className="spin" />
        сохранение
      </span>
    );
  }
  if (saveState === "error") {
    return (
      <span className="badge border-rose-400/25 bg-rose-400/[0.08] text-rose-200">
        <CloudOff size={10} />
        ошибка сохранения
      </span>
    );
  }
  if (dirty) {
    return (
      <span className="badge border-amber-300/20 bg-amber-300/[0.06] text-amber-200">
        <Cloud size={10} />
        не сохранено
      </span>
    );
  }
  if (saveState === "saved") {
    return (
      <span className="badge border-emerald-300/20 bg-emerald-300/[0.06] text-emerald-200">
        <Check size={10} />
        сохранено
      </span>
    );
  }
  return null;
}

function TraceRequestButton() {
  const doc = useAppStore((state) => state.doc);
  const streaming = useAppStore((state) => state.streaming);
  const generating = useAppStore((state) => state.generating);
  const [open, setOpen] = useState(false);

  if (!doc) return null;
  const liveSteps = generating ? (streaming?.search?.traceSteps ?? []) : [];
  const archivedSteps = doc.trace?.steps ?? [];
  const steps = generating ? liveSteps : archivedSteps;
  // Шаг 4: инкогнито-чат хранит снапшот инспектора инлайн (doc.snapshot) —
  // кнопки достаточно даже без trace-шагов и requestKeys.
  if (!generating && !archivedSteps.length && !doc.requestKeys?.length && !doc.snapshot)
    return null;

  const tokenCount = [...steps]
    .reverse()
    .find((step) => step.tokens !== undefined)?.tokens;
  const requestKey = generating ? null : doc.trace?.key || doc.requestKeys?.[0] || null;

  return (
    <>
      <button
        type="button"
        className={clsx(
          "icon-btn !w-auto shrink-0 !gap-2 whitespace-nowrap rounded-full border border-white/[0.08] bg-white/[0.03] px-2.5",
          generating ? "text-amber-300" : "text-ink-400 hover:!text-white",
        )}
        onClick={() => setOpen(true)}
        title="Ход запроса: блоки контекста, раунды поиска и токены в реальном времени"
      >
        <Zap size={13} className={clsx("flex-none", generating && "animate-pulse")} />
        <span className="hidden whitespace-nowrap text-[10px] font-medium sm:inline">
          Ход запроса
        </span>
        {tokenCount ? (
          <span className="flex-none whitespace-nowrap font-mono text-[9.5px] text-ink-500">
            {Math.round(tokenCount).toLocaleString("ru-RU")}
          </span>
        ) : null}
      </button>
      <RequestInspectorModal
        open={open}
        onClose={() => setOpen(false)}
        chatId={doc.id}
        requestKey={requestKey}
        liveSteps={steps.length ? steps : null}
        inlineSnapshot={doc.snapshot ?? null}
      />
    </>
  );
}

/**
 * Шаг 6.4 — переключатель «Исключить из общей памяти» (POST /api/memory/exclude).
 * Ручной чёрный список RAG: исключённый чат вычёркивается из базы и больше
 * не участвует в глобальном поиске «Вспомнить из чатов».
 */
function MemoryExcludeToggle() {
  const doc = useAppStore((state) => state.doc);
  const setNotice = useAppStore((state) => state.setNotice);
  const setError = useAppStore((state) => state.setError);
  const [excluded, setExcluded] = useState(false);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    const id = doc?.id;
    setExcluded(false);
    if (!id) return;
    let cancelled = false;
    void api
      .getMemoryStatus()
      .then((res) => {
        if (!cancelled) setExcluded(res.excludedChatIds.includes(id));
      })
      .catch(() => {
        // без статуса базы кнопка просто остаётся в нейтральном состоянии
      });
    return () => {
      cancelled = true;
    };
  }, [doc?.id]);

  const toggle = async () => {
    if (!doc || busy) return;
    setBusy(true);
    try {
      const res = await api.setMemoryExcluded(doc.id, !excluded);
      setExcluded(res.excluded);
      setNotice(
        res.excluded
          ? "Чат исключён из общей памяти (RAG) — его чанки удалены из базы"
          : "Чат возвращён в общую память — он попадёт в базу после «Индексировать» в сайдбаре",
      );
    } catch (error) {
      setError(`Общая память: ${extractErrorMessage(error)}`);
    } finally {
      setBusy(false);
    }
  };

  if (!doc) return null;
  return (
    <button
      type="button"
      className={clsx(
        "icon-btn !w-auto shrink-0 !gap-1.5 whitespace-nowrap rounded-full border px-2.5",
        excluded
          ? "border-amber-300/25 bg-amber-300/[0.07] !text-amber-200"
          : "border-white/[0.08] bg-white/[0.03] text-ink-400 hover:!text-white",
      )}
      onClick={() => void toggle()}
      disabled={busy}
      title={
        excluded
          ? "Этот чат исключён из общей памяти (RAG) и не участвует в глобальном поиске. Нажмите, чтобы вернуть его в базу"
          : "Исключить этот чат из общей памяти (RAG) — например, чаты-архитекторы промптов"
      }
    >
      {busy ? <Loader2 size={12} className="spin" /> : <Brain size={12} className="flex-none" />}
      <span className="hidden whitespace-nowrap text-[10px] font-medium sm:inline">
        {excluded ? "Вне памяти" : "В памяти"}
      </span>
    </button>
  );
}

export default function ChatHeader({
  onToggleSidebar,
  onToggleRight,
  rightOpen,
  sidebarOpen,
}: ChatHeaderProps) {
  const doc = useAppStore((state) => state.doc);
  const chatDir = useAppStore((state) => state.chatDir);
  const dirty = useAppStore((state) => state.dirty);
  const saveNow = useAppStore((state) => state.saveNow);
  const renameActive = useAppStore((state) => state.renameActive);
  const refreshActive = useAppStore((state) => state.refreshActive);
  const generating = useAppStore((state) => state.generating);
  // Шаг 4: режим «Инкогнито» — переключатель + «💾 Сохранить в чаты».
  const incognitoActive = useAppStore((state) => state.incognitoActive);
  const toggleIncognito = useAppStore((state) => state.toggleIncognito);
  const saveTemporaryChat = useAppStore((state) => state.saveTemporaryChat);
  const [savingTemp, setSavingTemp] = useState(false);
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState("");
  const [saving, setSaving] = useState(false);
  const [confirmReload, setConfirmReload] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);

  // «Сохранить в чаты» показываем, когда в временном чате есть хотя бы одно
  // сообщение (пользователь/модель, не мысль) — иначе кнопка бессмысленна.
  const tempChunks = doc?.chat.chunkedPrompt?.chunks ?? [];
  const canSaveTemp = tempChunks.some(
    (chunk) =>
      chunk &&
      !isThought(chunk) &&
      (chunk.role === "user" || chunk.role === "model") &&
      Boolean(String(chunk.text || "").trim() || chunk.inlineImage || chunk.inlineFile),
  );

  useEffect(() => {
    if (!editing) return;
    inputRef.current?.focus();
    inputRef.current?.select();
  }, [editing]);

  useEffect(() => {
    setEditing(false);
  }, [doc?.id]);

  const summary = doc?.summary;

  const beginRename = () => {
    if (!doc) return;
    setDraft(doc.title);
    setEditing(true);
  };

  const commitRename = async () => {
    if (!doc) return;
    const value = draft.trim();
    setEditing(false);
    if (!value || value === doc.title) return;
    setSaving(true);
    try {
      await renameActive(value);
    } finally {
      setSaving(false);
    }
  };

  const reload = async () => {
    await refreshActive();
    setEditing(false);
  };

  return (
    <header className="flex-none border-b border-white/[0.07] bg-[#080d19]/65 px-2.5 py-2.5 backdrop-blur-xl sm:px-4">
      <div className="mx-auto flex w-full max-w-[1120px] items-center gap-2">
        {!sidebarOpen ? (
          <button
            type="button"
            className="icon-btn h-8 w-8 flex-none rounded-full border border-white/[0.08] bg-white/[0.03]"
            onClick={onToggleSidebar}
            title="Развернуть меню"
            aria-label="Развернуть меню"
          >
            <Menu size={17} />
          </button>
        ) : null}

        <div className="min-w-0 flex-1">
          {doc && editing ? (
            <div className="flex items-center gap-1.5">
              <input
                ref={inputRef}
                className="field h-8 max-w-xl font-medium"
                value={draft}
                onChange={(event) => setDraft(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key === "Enter") {
                    event.preventDefault();
                    void commitRename();
                  }
                  if (event.key === "Escape") {
                    event.preventDefault();
                    setEditing(false);
                  }
                }}
                onBlur={() => {
                  if (!saving) void commitRename();
                }}
                spellCheck={false}
                aria-label="Название чата"
              />
              <button
                type="button"
                className="icon-btn"
                onMouseDown={(event) => event.preventDefault()}
                onClick={() => void commitRename()}
                title="Сохранить название"
              >
                {saving ? <Loader2 size={14} className="spin" /> : <Check size={14} />}
              </button>
              <button
                type="button"
                className="icon-btn"
                onMouseDown={(event) => event.preventDefault()}
                onClick={() => setEditing(false)}
                title="Отмена"
              >
                <X size={14} />
              </button>
            </div>
          ) : (
            <div className="flex min-w-0 items-center gap-2">
              {doc ? (
                incognitoActive ? (
                  // Инкогнито: временный чат не переименовывается (файла нет).
                  <h1 className="truncate px-1 text-[13.5px] font-semibold text-ink-100">
                    {doc.title}
                  </h1>
                ) : (
                  <button
                    type="button"
                    className="group flex min-w-0 items-center gap-1.5 rounded-md px-1 py-0.5 text-left transition-colors hover:bg-white/[0.04]"
                    onClick={beginRename}
                    title={`${doc.title}\nКликните, чтобы переименовать`}
                  >
                    <h1 className="truncate text-[13.5px] font-semibold text-ink-100">
                      {doc.title}
                    </h1>
                    <Pencil
                      size={11}
                      className="flex-none text-ink-500 opacity-0 transition-opacity group-hover:opacity-100"
                    />
                  </button>
                )
              ) : (
                <h1 className="truncate px-1 text-[13.5px] font-semibold text-ink-100">
                  Local AI Studio
                </h1>
              )}
              {doc ? (
                incognitoActive ? (
                  <span className="badge hidden border-violet-400/25 bg-violet-500/[0.1] !text-violet-200 md:inline-flex">
                    <VenetianMask size={10} />
                    Инкогнито
                  </span>
                ) : (
                  <span className="badge hidden font-mono md:inline-flex">GAS JSON</span>
                )
              ) : null}
              {summary?.model ? (
                <span
                  className="badge hidden max-w-[170px] truncate normal-case lg:inline-flex"
                  title={summary.model}
                >
                  {summary.model}
                </span>
              ) : null}
            </div>
          )}

          <div className="mt-0.5 flex items-center gap-2 overflow-hidden px-1 text-[9.5px] text-ink-500">
            {summary ? (
              <>
                <span>{summary.messageCount} сообщений</span>
                {summary.thoughtCount ? <span>· {summary.thoughtCount} мыслей</span> : null}
                {summary.attachmentCount ? (
                  <span>· {summary.attachmentCount} вложений</span>
                ) : null}
                <span className="hidden sm:inline">
                  · {summary.size ? `${Math.round(summary.size / 1024)} КБ` : ""}
                </span>
              </>
            ) : (
              <span>Выберите чат в меню или создайте новый</span>
            )}
          </div>
        </div>

        <div className="flex flex-none items-center gap-1">
          {incognitoActive ? (
            <>
              {/* Инкогнито: инспектор запроса работает полностью (снапшот
                  инлайн), а SaveIndicator/память/перечитывание не применимы. */}
              <TraceRequestButton />
              {canSaveTemp ? (
                <button
                  type="button"
                  className="icon-btn !w-auto shrink-0 !gap-1.5 whitespace-nowrap rounded-full border border-emerald-400/25 bg-emerald-500/[0.08] px-2.5 !text-emerald-200 hover:!text-white"
                  onClick={() => {
                    if (savingTemp) return;
                    setSavingTemp(true);
                    void saveTemporaryChat().finally(() => setSavingTemp(false));
                  }}
                  disabled={savingTemp}
                  title="Записать временный чат в историю: сообщения, мысли, источники и снапшот инспектора — одним запросом"
                >
                  {savingTemp ? (
                    <Loader2 size={12} className="spin" />
                  ) : (
                    <Save size={12} className="flex-none" />
                  )}
                  <span className="hidden whitespace-nowrap text-[10px] font-medium sm:inline">
                    Сохранить в чаты
                  </span>
                </button>
              ) : null}
            </>
          ) : doc ? (
            <>
              <SaveIndicator />
              <MemoryExcludeToggle />
              <TraceRequestButton />
              {dirty && !generating ? (
                <button
                  type="button"
                  className="icon-btn hidden sm:inline-flex"
                  onClick={() => void saveNow()}
                  title="Сохранить сейчас"
                >
                  <Save size={15} />
                </button>
              ) : null}
              <button
                type="button"
                className="icon-btn"
                onClick={() => {
                  if (dirty) setConfirmReload(true);
                  else void reload();
                }}
                disabled={generating}
                title={`Перечитать JSON с диска\n${chatDir}`}
              >
                <RefreshCw size={15} />
              </button>
            </>
          ) : null}
          <button
            type="button"
            className={clsx(
              "icon-btn",
              incognitoActive &&
                "border-violet-400/40 bg-violet-500/20 !text-violet-200 shadow-glow",
            )}
            onClick={() => toggleIncognito()}
            title={
              incognitoActive
                ? "Выйти из инкогнито (временный чат будет уничтожен)"
                : "Инкогнито: временный чат без записи в историю и без памяти"
            }
            aria-label="Режим инкогнито"
            aria-pressed={incognitoActive}
          >
            <VenetianMask size={16} />
          </button>
          <button
            type="button"
            className={clsx("icon-btn ml-0.5", rightOpen && "bg-white/[0.07] !text-white")}
            onClick={onToggleRight}
            title={rightOpen ? "Скрыть правую панель" : "Показать настройки и токены"}
          >
            <PanelRight size={17} />
          </button>
        </div>
      </div>

      <ConfirmDialog
        open={confirmReload}
        title="Перечитать чат с диска?"
        description="В файле есть несохранённые изменения. При перечитывании они будут потеряны."
        confirmLabel="Перечитать"
        danger={false}
        onConfirm={reload}
        onClose={() => setConfirmReload(false)}
      />
    </header>
  );
}
