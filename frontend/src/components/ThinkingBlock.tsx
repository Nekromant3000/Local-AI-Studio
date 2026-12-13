import { useEffect, useMemo, useState } from "react";
import { Brain, ChevronDown, ChevronRight, MessageSquarePlus, Play, Send, Timer, Trash2 } from "lucide-react";
import clsx from "clsx";
import type { Chunk, DisplayTurn } from "../types";
import { isThought, thoughtDuration } from "../lib/frames";
import { formatDateTime, formatDuration } from "../lib/format";
import { useAppStore } from "../store/useAppStore";
import CopyButton from "./CopyButton";
import ConfirmDialog from "./ConfirmDialog";
import MarkdownView from "./MarkdownView";

function thoughtText(chunk: Chunk): string {
  if (chunk.text) return chunk.text;
  return (chunk.parts || [])
    .map((part) => (part.thought && part.text ? part.text : ""))
    .filter(Boolean)
    .join("\n\n");
}

interface ThinkingBlockProps {
  turn: DisplayTurn;
  chatId: string;
}

/**
 * Этап 2 — Thinking Thread («Обсудить в мыслях»): мини-диалог внутри блока мыслей.
 * Обмен хранится в необязательном поле ``thinkingThread`` модельного чанка;
 * ответы модели бэкенд всегда генерирует в Блиц-режиме (1–2 предложения).
 */
function ThinkingThreadPanel({
  chunk,
  chatId,
}: {
  chunk: Chunk | undefined;
  chatId: string;
}) {
  const [draft, setDraft] = useState("");
  const [busy, setBusy] = useState(false);
  const generating = useAppStore((state) => state.generating);
  const sendThinkingThread = useAppStore((state) => state.sendThinkingThread);
  const resumeThinkingThread = useAppStore((state) => state.resumeThinkingThread);

  const thread = chunk?.thinkingThread;
  const messages = Array.isArray(thread?.messages) ? thread!.messages : [];
  const resumed = Boolean(thread?.resumed);
  const hasModelAnswer = messages.some((item) => item.role === "model");

  const submit = async () => {
    const text = draft.trim();
    if (!text || busy) return;
    setBusy(true);
    try {
      await sendThinkingThread(text);
      setDraft("");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="mt-3 rounded-xl border border-sky-300/15 bg-sky-400/[0.04] px-3 py-2.5">
      <div className="mb-2 flex items-center gap-2">
        <MessageSquarePlus size={13} className="flex-none text-sky-300" />
        <span className="text-[11px] font-medium text-sky-100">Обсудить в мыслях</span>
        <span className="badge border-sky-300/15 bg-sky-300/[0.06] text-sky-200/70">
          блиц · 1–2 предложения
        </span>
      </div>

      {messages.length ? (
        <div className="mb-2 space-y-2">
          {messages.map((item, index) => (
            <div
              key={index}
              className={clsx(
                "rounded-lg border px-2.5 py-1.5 text-[12px] leading-relaxed",
                item.role === "user"
                  ? "ml-6 border-[#293b63]/70 bg-[#101a31]/70 text-ink-200"
                  : "mr-6 border-violet-300/15 bg-violet-400/[0.05] text-ink-300/90",
              )}
            >
              <div className="mb-0.5 text-[9px] uppercase tracking-wider text-ink-500">
                {item.role === "user" ? "Вы" : "Модель"}
                {item.createTime ? ` · ${formatDateTime(item.createTime)}` : ""}
              </div>
              {item.role === "model" ? (
                <MarkdownView compact>{item.text}</MarkdownView>
              ) : (
                <span className="whitespace-pre-wrap">{item.text}</span>
              )}
            </div>
          ))}
        </div>
      ) : (
        <div className="mb-2 text-[10.5px] leading-relaxed text-ink-500">
          Задайте уточняющий вопрос — модель ответит кратко, не прерывая основную задачу.
          Трейл обсуждения не засоряет ленту чата.
        </div>
      )}

      <div className="flex items-center gap-2">
        <input
          className="field h-8 flex-1 px-2.5 py-1 text-[12px]"
          value={draft}
          onChange={(event) => setDraft(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter" && !event.shiftKey) {
              event.preventDefault();
              void submit();
            }
          }}
          placeholder="Вопрос в мыслях…"
          disabled={busy}
        />
        <button
          type="button"
          className="btn h-8 px-2.5 text-[11px]"
          onClick={() => void submit()}
          disabled={busy || !draft.trim()}
          title="Спросить в мыслях (блиц-ответ модели)"
        >
          {busy ? <span className="typing-dot" /> : <Send size={12} />}
          Спросить
        </button>
      </div>

      {hasModelAnswer && !resumed ? (
        <button
          type="button"
          className="btn btn-primary mt-2 h-8 w-full text-[11.5px]"
          onClick={() => void resumeThinkingThread()}
          disabled={generating || busy}
          title="Итоги мини-обсуждения уйдут модели, и она завершит основную задачу"
        >
          <Play size={12} />
          Продолжить основную задачу
        </button>
      ) : null}
      {resumed ? (
        <div className="mt-2 text-[10px] text-ink-500">
          Обсуждение учтено — основная задача продолжена.
        </div>
      ) : null}
    </div>
  );
}

export default function ThinkingBlock({ turn, chatId }: ThinkingBlockProps) {
  // Носитель thinkingThread — последний модельный чанк без isThought (то же
  // правило, что и _find_thread_chunk на бэкенде), а не обязательно mainIndex.
  const carrierChunk = useMemo(() => {
    for (let i = turn.chunks.length - 1; i >= 0; i -= 1) {
      const entry = turn.chunks[i];
      if (entry.chunk.role === "model" && !isThought(entry.chunk)) return entry.chunk;
    }
    return turn.chunks.find((entry) => entry.index === turn.mainIndex)?.chunk;
  }, [turn]);
  const hasThreadMessages = Boolean(carrierChunk?.thinkingThread?.messages?.length);
  const [open, setOpen] = useState(hasThreadMessages);
  // После обновления стора чата блок с идущим мини-обсуждением раскрывается
  // автоматически: реплики, поле «Вопрос в мыслях…» и кнопка «Продолжить
  // основную задачу» не должны пропадать.
  useEffect(() => {
    if (hasThreadMessages) setOpen(true);
  }, [hasThreadMessages]);
  const [deleting, setDeleting] = useState<number | null>(null);
  const deleteFrames = useAppStore((state) => state.deleteFrames);

  if (!turn.thoughts.length) return null;

  const duration = thoughtDuration(turn);
  const allText = turn.thoughts.map(({ chunk }) => thoughtText(chunk)).filter(Boolean).join("\n\n");
  const tokens = turn.thoughts.reduce(
    (sum, { chunk }) => sum + (typeof chunk.tokenCount === "number" ? chunk.tokenCount : 0),
    0,
  );

  return (
    <div className="mb-3 overflow-hidden rounded-xl border border-violet-300/12 bg-violet-400/[0.035]">
      <div className="flex items-center gap-1.5 px-2.5 py-1.5">
        <button
          type="button"
          onClick={() => setOpen((value) => !value)}
          className="flex min-w-0 flex-1 items-center gap-2 rounded-md px-1 py-1 text-left transition-colors hover:bg-white/[0.04]"
        >
          {open ? (
            <ChevronDown size={14} className="flex-none text-violet-300/80" />
          ) : (
            <ChevronRight size={14} className="flex-none text-violet-300/80" />
          )}
          <Brain size={14} className="flex-none text-violet-300" />
          <span className="truncate text-[11.5px] font-medium text-violet-200/90">
            Мысли модели
          </span>
          <span className="badge border-violet-300/15 bg-violet-300/[0.06] text-violet-200/70">
            Thinking
          </span>
          {duration !== null ? (
            <span className="inline-flex items-center gap-1 text-[10.5px] text-ink-400">
              <Timer size={11} />
              {formatDuration(duration)}
            </span>
          ) : null}
          {tokens ? <span className="text-[10px] text-ink-500">{tokens} ток.</span> : null}
          <span className="ml-auto hidden text-[10px] text-ink-500 sm:inline">
            {open ? "Свернуть" : "Развернуть"}
          </span>
        </button>
        {allText ? <CopyButton text={allText} title="Скопировать мысли" /> : null}
      </div>

      {open ? (
        <div className="max-h-[26rem] overflow-y-auto border-t border-violet-300/10 px-4 py-3">
          {turn.thoughts.map(({ chunk, index }, position) => {
            const text = thoughtText(chunk);
            return (
              <div
                key={index}
                className={clsx(
                  "group/thought relative",
                  position > 0 && "mt-3 border-t border-white/[0.06] pt-3",
                )}
              >
                <div className="mb-1 flex items-center gap-2 pr-7 text-[9.5px] uppercase tracking-wider text-ink-500">
                  <span>Мысль {position + 1}</span>
                  {chunk.createTime ? <span>{formatDateTime(chunk.createTime)}</span> : null}
                  {typeof chunk.tokenCount === "number" ? (
                    <span>{chunk.tokenCount} ток.</span>
                  ) : null}
                </div>
                <MarkdownView compact className="text-ink-300/90">
                  {text}
                </MarkdownView>
                <div className="absolute right-0 top-0 flex items-center gap-0.5 opacity-0 transition-opacity group-hover/thought:opacity-100 focus-within:opacity-100">
                  {text ? <CopyButton text={text} title="Скопировать мысль" /> : null}
                  <button
                    type="button"
                    className="icon-btn hover:!text-rose-300"
                    onClick={() => setDeleting(index)}
                    title="Удалить этот блок мыслей"
                  >
                    <Trash2 size={13} />
                  </button>
                </div>
              </div>
            );
          })}
          <div className="mt-3 text-[10px] leading-relaxed text-ink-500">
            Мысли не отправляются в контекст локальной модели.
          </div>
          {/* Этап 2: мини-обсуждение в мыслях (Thinking Thread) */}
          <ThinkingThreadPanel chunk={carrierChunk} chatId={chatId} />
        </div>
      ) : null}

      <ConfirmDialog
        open={deleting !== null}
        title="Удалить блок мыслей?"
        description="Этот фрагмент reasoning будет удалён из JSON чата. Ответ модели останется без изменений."
        confirmLabel="Удалить мысль"
        onConfirm={() => {
          if (deleting !== null) deleteFrames([deleting]);
        }}
        onClose={() => setDeleting(null)}
      />
    </div>
  );
}
