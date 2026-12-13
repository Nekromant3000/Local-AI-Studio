import { useEffect, useRef, useState } from "react";
import { AlertTriangle, Bot, Check, FolderOpen, X } from "lucide-react";
import type { HarnessRun } from "../types";

interface HarnessRunFramesProps {
  runs: HarnessRun[];
}

function durationLabel(ms: number): string {
  if (!ms) return "";
  return ms < 1000 ? `${ms} мс` : `${(ms / 1000).toFixed(1)} с`;
}

/**
 * CLI-агент (Харнес): сворачиваемая карточка на каждый запуск внешнего агента —
 * заголовок с именем пресета, индикатор выполнения/галочка, живой скроллящийся
 * лог вывода и блок ТЗ. Рисуются строго до текста ответа (по аналогии с
 * PythonRunFrames).
 */
export default function HarnessRunFrames({ runs }: HarnessRunFramesProps) {
  if (!runs.length) return null;
  return (
    <div className="my-2 space-y-2">
      {runs.map((run) => (
        <HarnessRunCard key={`${run.attempt}`} run={run} />
      ))}
    </div>
  );
}

function HarnessRunCard({ run }: { run: HarnessRun }) {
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
      </div>
    </details>
  );
}