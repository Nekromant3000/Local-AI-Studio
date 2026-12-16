import { useEffect, useRef, useState } from "react";
import { AlertTriangle, Bot, Check, FolderOpen, Loader2, Send, X } from "lucide-react";
import type { HarnessRun } from "../types";
import { pauseHarness, stopHarness, streamHarnessSteer } from "../lib/api";
import { useAppStore } from "../store/useAppStore";

interface HarnessRunFramesProps {
  runs: HarnessRun[];
  /** id чата — для steering «Вклиниться в агента» (POST /harness-steer). */
  chatId?: string;
}

function durationLabel(ms: number): string {
  if (!ms) return "";
  return ms < 1000 ? `${ms} мс` : `${(ms / 1000).toFixed(1)} с`;
}

/**
 * CLI-агент (Харнес): сворачиваемая карточка на каждый запуск внешнего агента —
 * заголовок с именем пресета, индикатор выполнения/галочка, живой скроллящийся
 * лог вывода и блок ТЗ. Рисуются строго до текста ответа (по аналогии с
 * PythonRunFrames). Для запусков opencode — панель «💬 Вклиниться в агента»:
 * вопрос продолжает сессию opencode (`opencode run -s <sid>`) mid-run или после
 * остановки/таймаута; ответ живёт только в состоянии карточки.
 */
export default function HarnessRunFrames({ runs, chatId }: HarnessRunFramesProps) {
  if (!runs.length) return null;
  return (
    <div className="my-2 space-y-2">
      {runs.map((run) => (
        <HarnessRunCard key={`${run.attempt}`} run={run} chatId={chatId} />
      ))}
    </div>
  );
}

function HarnessRunCard({ run, chatId }: { run: HarnessRun; chatId?: string }) {
  const running = Boolean(run.running);
  const logRef = useRef<HTMLPreElement>(null);
  // Карточку можно разворачивать/сворачивать кликом ВСЕГДА: во время запуска
  // она открыта автоматически, а после завершения остаётся открытой — статус,
  // ошибка и исходное ТЗ видны даже при пустом stdout.
  const [open, setOpen] = useState(running);
  useEffect(() => {
    if (running) setOpen(true);
  }, [running]);
  // Живой лог: автопрокрутка к последней строке, пока запуск идёт.
  useEffect(() => {
    if (running && logRef.current) {
      logRef.current.scrollTop = logRef.current.scrollHeight;
    }
  }, [run.output, running]);
  const attemptLabel = run.attempt > 1 ? `попытка ${run.attempt}` : undefined;
  // Панель steering: нужна чат и опencode-основа запуска (sid обнаружен бэкендом
  // ИЛИ пресет opencode — сессия найдётся по БД даже до события harness_session).
  const steerEnabled = Boolean(chatId) && Boolean(run.sessionId || run.preset === "opencode");
  return (
    <details
      className="rounded-lg border border-sky-300/15 bg-sky-300/[0.03]"
      open={open}
      onToggle={(event) => setOpen(event.currentTarget.open)}
    >
      <summary className="flex cursor-pointer list-none items-center gap-1.5 px-3 py-1.5 text-[10.5px] font-medium text-ink-300 hover:text-ink-100">
        <Bot size={12} className="flex-none text-sky-300" />
        CLI-агент · {run.preset || "…"}
        {attemptLabel ? (
          <span className="badge border-white/10 bg-white/[0.04] text-[9px] text-ink-400">
            {attemptLabel}
          </span>
        ) : null}
        {running ? (
          <span className="ml-auto inline-flex items-center gap-1 text-[9.5px] text-sky-300">
            <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-sky-300" />
            работает…
          </span>
        ) : run.cancelled ? (
          <span className="ml-auto inline-flex items-center gap-1 text-[9.5px] text-amber-200">
            <X size={12} className="text-amber-300" />
            прерван · {durationLabel(run.durationMs)}
          </span>
        ) : run.success ? (
          <span className="ml-auto inline-flex items-center gap-1 text-[9.5px] text-emerald-300">
            <Check size={12} />
            готово · {durationLabel(run.durationMs)}
          </span>
        ) : (
          <span className="ml-auto inline-flex items-center gap-1 text-[9.5px] text-rose-300">
            <X size={12} />
            ошибка · {durationLabel(run.durationMs)}
          </span>
        )}
      </summary>
      <div className="space-y-2 border-t border-white/[0.06] p-2">
        {run.workspace ? (
          <div
            className="flex items-center gap-1.5 truncate px-1 text-[9.5px] text-ink-500"
            title={run.workspace}
          >
            <FolderOpen size={11} className="flex-none" />
            <span className="truncate font-mono">{run.workspace}</span>
          </div>
        ) : null}

        {run.prompt.trim() ? (
          <details className="rounded-lg border border-white/[0.07] bg-white/[0.015]">
            <summary className="flex cursor-pointer list-none items-center gap-1.5 px-2.5 py-1.5 text-[10px] font-medium text-ink-400 hover:text-ink-200">
              📋 ТЗ, переданное агенту
            </summary>
            <pre className="max-h-56 overflow-auto whitespace-pre-wrap border-t border-white/[0.06] px-2.5 py-2 font-mono text-[11px] leading-relaxed text-ink-300">
              {run.prompt}
            </pre>
          </details>
        ) : null}

        {run.error ? (
          <div className="flex items-start gap-2 rounded-lg border border-rose-400/25 bg-rose-400/[0.07] px-3 py-2 text-[12px] text-rose-200">
            <AlertTriangle size={14} className="mt-0.5 flex-none" />
            <pre className="max-h-72 flex-1 overflow-auto whitespace-pre-wrap font-mono text-[11.5px] leading-relaxed">
              {run.error}
            </pre>
          </div>
        ) : null}

        {run.output.trim() ? (
          <pre
            ref={logRef}
            className="max-h-72 overflow-auto whitespace-pre-wrap rounded-lg border border-white/[0.07] bg-black/25 px-2.5 py-2 font-mono text-[11px] leading-relaxed text-ink-300"
          >
            {run.output}
          </pre>
        ) : running ? (
          <div className="px-1 py-1 text-[11.5px] italic text-ink-500">
            Агент запущен, вывод появится здесь…
          </div>
        ) : !run.error ? (
          <div className="px-1 py-1 text-[11.5px] italic text-ink-500">
            Пустой вывод — агент ничего не напечатал
          </div>
        ) : null}

        {chatId && steerEnabled ? (
          <HarnessSteerPanel chatId={chatId} run={run} />
        ) : null}
      </div>
    </details>
  );
}

/** Быстрый вопрос чипса «На чём застрял?» — формулировка для агента. */
const QUICK_STUCK_QUESTION = "На чём ты застрял? Ответь ровно в 3 фразах.";

/**
 * «💬 Вклиниться в агента»: вопрос в ТЕКУЩУЮ сессию opencode этого запуска.
 * Бэкенд (POST /harness-steer) убивает дерево основного харнеса, если тот ещё
 * работает, и запускает `opencode run -s <sid>` в той же папке — агент помнит
 * контекст задачи. История вопросов/ответов (steerHistory) живёт в store по
 * chatId и НЕ перезаписывается: каждый ход добавляется в одну скроллящуюся
 * ленту (в чанк не пишется); основная генерация после этого продолжает свой
 * ReAct-цикл.
 *
 * «⏸ Пауза» доступна при ЛЮБОМ активном выполнении агента — и во время
 * основного запуска, и во время ответа на вопрос из «Вклиниться в агента»:
 * POST /harness-pause убивает процесс агента (основного или steering) И мягко
 * останавливает основную генерацию (модель не делегирует заново) — GPU
 * свободен, пока пользователь формулирует вопрос. Окно терминала остаётся
 * открытым (жёлтый разделитель «ожидание вопроса…»): вопрос и ответ агента
 * дописываются в ТОТ ЖЕ лог — весь диалог в одном окне. Панель НЕ закрывается,
 * session_id остаётся активным: «Спросить» продолжит ту же сессию opencode.
 * «■ Завершить» закрывает окно сразу (POST /cancel).
 *
 * После успешного ответа агента — кнопка «▷ Продолжить в чате»: основная
 * модель LAS продолжает ответ в текущем сообщении с учётом отчёта CLI-агента
 * (берётся отчёт ПОСЛЕДНЕГО хода ленты).
 */
function HarnessSteerPanel({ chatId, run }: { chatId: string; run: HarnessRun }) {
  const [question, setQuestion] = useState("");
  const [busy, setBusy] = useState(false);
  // История Q&A чата: массив ходов в store (переживает перемонтирование
  // карточки при переходе стриминг → сохранённое сообщение).
  const steerHistory = useAppStore((state) => state.steerHistory[chatId]);
  const appendSteerTurn = useAppStore((state) => state.appendSteerTurn);
  const patchSteerTurn = useAppStore((state) => state.patchSteerTurn);
  const turns = steerHistory ?? [];
  // «⏸ Пауза»: агент остановлен, GPU свободен — пользователь формулирует
  // вопрос без спешки; session_id остаётся активным для «Спросить».
  const [paused, setPaused] = useState(false);
  const [pauseErr, setPauseErr] = useState("");
  // «■ Завершить»: окно живого лога закрыто — панель больше не нужна.
  const [stopped, setStopped] = useState(false);
  const abortRef = useRef<AbortController | null>(null);
  const feedRef = useRef<HTMLDivElement>(null);
  // «▷ Продолжить в чате»: продолжить ответ основной модели с отчётом агента.
  const continueInChat = useAppStore((state) => state.continueAfterAgentReport);

  const pause = async () => {
    // БЕЗ блокировки по busy: кнопка «⏸ Пауза» обязана работать и во время
    // ответа агента на steering-вопрос (убивает и дерево steering-запуска).
    try {
      await pauseHarness(chatId);
      setPaused(true);
      setPauseErr("");
    } catch (error) {
      setPauseErr(error instanceof Error ? error.message : String(error));
    }
  };

  const stop = async () => {
    if (busy) return;
    try {
      await stopHarness(chatId);
      setStopped(true);
    } catch (error) {
      setPauseErr(error instanceof Error ? error.message : String(error));
    }
  };

  // Прерываем летящий steering-запрос при размонтировании карточки.
  useEffect(() => () => abortRef.current?.abort(), []);
  // Автопрокрутка ленты Q&A к последнему ходу (новый вопрос/строки ответа).
  useEffect(() => {
    const feed = feedRef.current;
    if (feed) feed.scrollTop = feed.scrollHeight;
  }, [steerHistory, busy]);

  // Панель закрыта после «■ Завершить» — карточка запуска остаётся в ленте.
  // (Ранний возврат ПОСЛЕ всех хуков — правила хуков React соблюдены.)
  if (stopped) return null;

  const send = async (text: string) => {
    const q = text.trim();
    if (!q || busy) return;
    setBusy(true);
    // Новый ход ДОБАВЛЯЕТСЯ в историю (предыдущие вопросы/ответы остаются).
    const index = appendSteerTurn(chatId, q);
    const controller = new AbortController();
    abortRef.current = controller;
    try {
      await streamHarnessSteer(
        chatId,
        { text: q, sessionId: run.sessionId ?? null },
        {
          onEvent: (event) => {
            if (event.type === "steer_log") {
              patchSteerTurn(chatId, index, (turn) => ({
                ...turn,
                lines: [...turn.lines, event.line],
              }));
            } else if (event.type === "steer_done") {
              patchSteerTurn(chatId, index, (turn) => ({ ...turn, done: true }));
            } else if (event.type === "error") {
              patchSteerTurn(chatId, index, (turn) => ({
                ...turn,
                done: true,
                error: event.message,
              }));
            }
            // steer_start — служебное, отдельного отображения не требует
          },
        },
        controller.signal,
      );
    } catch (error) {
      if ((error as DOMException)?.name === "AbortError") return;
      patchSteerTurn(chatId, index, (turn) => ({
        ...turn,
        done: true,
        error: error instanceof Error ? error.message : String(error),
      }));
    } finally {
      setBusy(false);
      abortRef.current = null;
    }
  };

  return (
    <div className="space-y-1.5 rounded-lg border border-white/[0.07] bg-white/[0.015] p-2">
      <div className="flex items-center gap-1.5 px-1 text-[10px] font-medium text-ink-400">
        💬 Вклиниться в агента
        {run.sessionId ? (
          <span
            className="badge border-white/10 bg-white/[0.04] text-[9px] text-ink-500"
            title={run.sessionId}
          >
            сессия найдена
          </span>
        ) : null}
      </div>
      <div className="flex gap-1.5">
        <input
          value={question}
          onChange={(event) => setQuestion(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter") void send(question);
          }}
          placeholder={busy ? "Агент отвечает…" : "Вопрос агенту — он продолжит свою сессию…"}
          disabled={busy}
          className="min-w-0 flex-1 rounded-lg border border-white/10 bg-black/25 px-2.5 py-1.5 text-[11.5px] text-ink-200 placeholder:text-ink-500 focus:border-sky-300/40 focus:outline-none disabled:opacity-60"
        />
        <button
          type="button"
          onClick={() => void send(question)}
          disabled={busy || !question.trim()}
          title="Отправить вопрос агенту"
          className="inline-flex flex-none items-center gap-1 rounded-lg border border-sky-300/25 bg-sky-300/10 px-2.5 py-1.5 text-[11px] font-medium text-sky-200 hover:bg-sky-300/20 disabled:cursor-not-allowed disabled:opacity-50"
        >
          {busy ? <Loader2 size={12} className="animate-spin" /> : <Send size={12} />}
          Спросить
        </button>
        {(run.running || busy) && !paused ? (
          <button
            type="button"
            onClick={() => void pause()}
            title="Остановить агента: GPU освободится, сессия сохранится — можно спокойно сформулировать вопрос"
            className="inline-flex flex-none items-center gap-1 rounded-lg border border-amber-300/25 bg-amber-300/10 px-2.5 py-1.5 text-[11px] font-medium text-amber-200 hover:bg-amber-300/20"
          >
            ⏸ Пауза
          </button>
        ) : null}
        {paused ? (
          <button
            type="button"
            onClick={() => void stop()}
            title="Завершить: закрыть окно терминала и остановить все процессы агента"
            className="inline-flex flex-none items-center gap-1 rounded-lg border border-rose-300/25 bg-rose-300/10 px-2.5 py-1.5 text-[11px] font-medium text-rose-200 hover:bg-rose-300/20 disabled:cursor-not-allowed disabled:opacity-50"
          >
            ■ Завершить
          </button>
        ) : null}
      </div>
      {paused ? (
        <div className="rounded-lg border border-amber-300/20 bg-amber-300/[0.06] px-2.5 py-1.5 text-[10.5px] text-amber-200">
          ⏸ Агент остановлен — GPU свободен, сессия сохранена. Окно терминала остаётся
          открытым: вопрос и ответ агента продолжатся в нём (весь диалог — в одном окне).
          Сформулируйте вопрос и нажмите «Спросить»; «■ Завершить» закроет окно.
        </div>
      ) : null}
      {pauseErr ? <div className="px-1 text-[10px] text-rose-300">{pauseErr}</div> : null}
      <button
        type="button"
        onClick={() => void send(QUICK_STUCK_QUESTION)}
        disabled={busy}
        className="rounded-lg border border-white/10 bg-white/[0.03] px-2.5 py-1 text-[10.5px] text-ink-300 hover:bg-white/[0.07] disabled:cursor-not-allowed disabled:opacity-50"
      >
        ❓ На чём застрял? (в 3 фразах)
      </button>
      {turns.length ? (
        // Лента Q&A: ВСЕ ходы в одном скроллящемся блоке (max-h + overflow-y-auto,
        // автопрокрутка вниз); последний завершённый ход — с «▷ Продолжить в чате».
        <div
          ref={feedRef}
          className="max-h-56 space-y-1 overflow-y-auto rounded-lg border border-white/[0.06] bg-black/20 p-2"
        >
          {turns.map((turn, index) => {
            const isLast = index === turns.length - 1;
            return (
              <div
                key={index}
                className={
                  index > 0 ? "space-y-1 border-t border-white/[0.06] pt-1" : "space-y-1"
                }
              >
                <div className="px-0.5 text-[10.5px] text-ink-400">🧑 {turn.question}</div>
                {turn.lines.length ? (
                  <pre className="whitespace-pre-wrap px-0.5 font-mono text-[11px] leading-relaxed text-ink-300">
                    {turn.lines.join("\n")}
                  </pre>
                ) : busy && isLast ? (
                  <div className="px-0.5 text-[10.5px] italic text-ink-500">Агент думает…</div>
                ) : null}
                {turn.error ? (
                  <div className="px-0.5 text-[10.5px] text-rose-300">{turn.error}</div>
                ) : turn.done ? (
                  isLast ? (
                    <div className="flex flex-wrap items-center gap-2 px-0.5">
                      <span className="text-[9.5px] text-emerald-300">
                        ✓ агент ответил — основную задачу можно продолжать
                      </span>
                      <button
                        type="button"
                        onClick={() => void continueInChat(turn.lines.join("\n"))}
                        title="Продолжить ответ основной модели в текущем сообщении с учётом отчёта CLI-агента (без повторного запуска агента)"
                        className="inline-flex items-center gap-1 rounded-lg border border-emerald-300/25 bg-emerald-300/10 px-2 py-0.5 text-[10px] font-medium text-emerald-200 hover:bg-emerald-300/20"
                      >
                        ▷ Продолжить в чате
                      </button>
                    </div>
                  ) : (
                    <div className="px-0.5 text-[9.5px] text-emerald-300/60">
                      ✓ агент ответил
                    </div>
                  )
                ) : null}
              </div>
            );
          })}
        </div>
      ) : null}
    </div>
  );
}
