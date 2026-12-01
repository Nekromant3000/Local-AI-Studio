import { AlertTriangle, Check, Download, FileText, Loader2, PieChart, X } from "lucide-react";
import clsx from "clsx";
import type { PythonRun } from "../types";
import { formatBytes } from "../lib/format";
import CodeBlock from "./CodeBlock";

interface PythonRunFramesProps {
  runs: PythonRun[];
  /** id чата — для ссылок скачивания файлов песочницы (/api/sandbox/{chatId}/{name}). */
  chatId?: string;
}

function sandboxUrl(chatId: string | undefined, name: string): string {
  const rel = name.replace(/^\/+/, "");
  return `/api/sandbox/${encodeURIComponent(chatId ?? "")}/${rel
    .split("/")
    .map(encodeURIComponent)
    .join("/")}`;
}

function durationLabel(ms: number): string {
  if (!ms) return "";
  return ms < 1000 ? `${ms} мс` : `${(ms / 1000).toFixed(1)} с`;
}

/**
 * Шаг 7.2: два отдельных сворачиваемых блока на каждый запуск Python-песочницы —
 * «🐍 Python · Код» и «📤 Результат выполнения». Рисуются строго до текста ответа.
 */
export default function PythonRunFrames({ runs, chatId }: PythonRunFramesProps) {
  if (!runs.length) return null;
  return (
    <div className="my-2 space-y-2">
      {runs.map((run) => (
        <PythonRunPair key={`${run.attempt}`} run={run} chatId={chatId} />
      ))}
    </div>
  );
}

function PythonRunPair({ run, chatId }: { run: PythonRun; chatId?: string }) {
  const running = Boolean(run.running);
  const attemptLabel =
    run.attempt > 1 ? `попытка ${run.attempt}` : undefined;
  return (
    <>
      <details open className="rounded-lg border border-emerald-300/15 bg-emerald-300/[0.03]">
        <summary className="flex cursor-pointer list-none items-center gap-1.5 px-3 py-1.5 text-[10.5px] font-medium text-ink-300 hover:text-ink-100">
          <span className="text-[12px] leading-none">🐍</span>
          Python · Код
          {attemptLabel ? (
            <span className="badge border-white/10 bg-white/[0.04] text-[9px] text-ink-400">
              {attemptLabel}
            </span>
          ) : null}
          {running ? (
            <span className="ml-auto inline-flex items-center gap-1 text-[9.5px] text-emerald-300">
              <Loader2 size={11} className="spin" />
              выполняется…
            </span>
          ) : run.durationMs ? (
            <span className="ml-auto text-[9.5px] text-ink-500">{durationLabel(run.durationMs)}</span>
          ) : null}
        </summary>
        <div className="border-t border-white/[0.06] px-2 pb-2">
          <CodeBlock code={run.code} language="python" />
        </div>
      </details>

      {running ? null : (
        <details
          open={!run.success || Boolean(run.stdout.trim())}
          className="rounded-lg border border-white/[0.08] bg-white/[0.015]"
        >
          <summary className="flex cursor-pointer list-none items-center gap-1.5 px-3 py-1.5 text-[10.5px] font-medium text-ink-300 hover:text-ink-100">
            <span className="text-[12px] leading-none">📤</span>
            Результат выполнения
            {run.timedOut ? (
              <span className="badge border-amber-300/25 bg-amber-300/[0.08] text-[9px] text-amber-200">
                таймаут
              </span>
            ) : run.success ? (
              <Check size={12} className="text-emerald-300" />
            ) : (
              <X size={12} className="text-rose-300" />
            )}
            {run.durationMs ? (
              <span className="ml-auto text-[9.5px] text-ink-500">
                {durationLabel(run.durationMs)}
              </span>
            ) : null}
          </summary>
          <div className="space-y-2 border-t border-white/[0.06] p-2">
            {run.stdout.trim() ? <CodeBlock code={run.stdout} language="text" /> : null}

            {run.stderr.trim() ? (
              <div className="flex items-start gap-2 rounded-lg border border-rose-400/25 bg-rose-400/[0.07] px-3 py-2 text-[12px] text-rose-200">
                <AlertTriangle size={14} className="mt-0.5 flex-none" />
                <pre className="max-h-72 flex-1 overflow-auto whitespace-pre-wrap font-mono text-[11.5px] leading-relaxed">
                  {run.stderr}
                </pre>
              </div>
            ) : null}

            {run.images.length ? (
              <div className="grid gap-2 sm:grid-cols-2">
                {run.images.map((img, index) => (
                  <a
                    key={`${run.attempt}-img-${index}`}
                    href={`data:image/png;base64,${img}`}
                    target="_blank"
                    rel="noreferrer noopener"
                    title="Открыть график в новой вкладке"
                    className="overflow-hidden rounded-lg border border-white/[0.08] bg-white/[0.02]"
                  >
                    <img
                      src={`data:image/png;base64,${img}`}
                      alt={`График ${index + 1}`}
                      className="block max-h-96 w-full object-contain"
                      loading="lazy"
                    />
                  </a>
                ))}
              </div>
            ) : null}

            {run.outputFiles.length ? (
              <div className="flex flex-wrap gap-1.5">
                {run.outputFiles.map((file) => (
                  <a
                    key={`${run.attempt}-${file.name}`}
                    className={clsx(
                      "chip inline-flex items-center gap-1.5 py-1 text-[10px] transition-colors",
                      "hover:border-emerald-300/30 hover:bg-emerald-400/[0.08] hover:text-emerald-200",
                    )}
                    href={file.url || sandboxUrl(chatId, file.name)}
                    target="_blank"
                    rel="noreferrer noopener"
                    download={file.name.split("/").pop()}
                    title={`Скачать ${file.name}`}
                  >
                    {/\.(png|jpg|jpeg|gif|webp|svg)$/i.test(file.name) ? (
                      <PieChart size={11} className="flex-none" />
                    ) : (
                      <FileText size={11} className="flex-none" />
                    )}
                    {file.name.split("/").pop()}
                    {typeof file.size === "number" ? (
                      <span className="text-[9px] text-ink-500">{formatBytes(file.size)}</span>
                    ) : null}
                    <Download size={10} className="flex-none text-ink-500" />
                  </a>
                ))}
              </div>
            ) : null}

            {!run.stdout.trim() && !run.stderr.trim() && !run.images.length && !run.outputFiles.length ? (
              <div className="px-1 py-1 text-[11.5px] italic text-ink-500">
                Пустой вывод — скрипт ничего не напечатал
              </div>
            ) : null}
          </div>
        </details>
      )}
    </>
  );
}
