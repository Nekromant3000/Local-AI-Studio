import { useEffect, useMemo, useState } from "react";
import {
  AlertTriangle,
  Bot,
  Brain,
  Braces,
  Check,
  ChevronDown,
  ChevronsLeftRight,
  Globe,
  Loader2,
  MessagesSquare,
  Search,
  Terminal,
  Zap,
} from "lucide-react";
import clsx from "clsx";
import { api, extractErrorMessage } from "../lib/api";
import { formatDateTime } from "../lib/format";
import type { RequestSnapshot, TraceQueryResult, TraceStep } from "../types";
import CodeBlock from "./CodeBlock";
import Modal from "./Modal";

interface RequestInspectorModalProps {
  open: boolean;
  onClose: () => void;
  chatId: string;
  requestKey: string | null | undefined;
  /** Шаги live-трассировки текущего/последнего запроса (до появления снимка). */
  liveSteps?: TraceStep[] | null;
  /** Шаг 4: инлайн-снапшот (инкогнито-чат хранит снимок в памяти вкладки):
   *  при наличии модалка не делает fetch — ключа на диске нет. */
  inlineSnapshot?: RequestSnapshot | null;
}

const BLOCK_COLORS: Record<string, string> = {
  system: "bg-violet-400/80",
  depth: "bg-amber-300/80",
  search: "bg-sky-400/80",
  url: "bg-emerald-400/80",
  history: "bg-accent-400/80",
};

const BLOCK_DOT: Record<string, string> = {
  system: "bg-violet-400",
  depth: "bg-amber-300",
  search: "bg-sky-400",
  url: "bg-emerald-400",
  history: "bg-accent-400",
};

const STEP_ACCENT: Record<string, string> = {
  context_built: "border-violet-300/20 bg-violet-400/[0.05]",
  memory_search: "border-fuchsia-300/20 bg-fuchsia-400/[0.05]",
  search_round_start: "border-sky-300/20 bg-sky-400/[0.05]",
  search_round_decision: "border-amber-300/20 bg-amber-300/[0.05]",
  search_query_result: "border-sky-300/15 bg-sky-400/[0.03]",
  search_result: "border-emerald-300/20 bg-emerald-400/[0.05]",
  search_error: "border-rose-400/25 bg-rose-400/[0.07]",
  prompt_ready: "border-accent-300/25 bg-accent-500/[0.07]",
  python_ready: "border-emerald-300/20 bg-emerald-400/[0.05]",
  python_run: "border-emerald-300/20 bg-emerald-400/[0.05]",
  harness_ready: "border-sky-300/20 bg-sky-400/[0.05]",
  harness_run: "border-sky-300/25 bg-sky-400/[0.06]",
};

const QUERY_STATUS_STYLE: Record<string, string> = {
  ok: "text-emerald-300",
  fallback: "text-amber-300",
  error: "text-rose-300",
};

function formatTokens(value: number): string {
  return Math.max(0, Math.round(value)).toLocaleString("ru-RU");
}

function isDetailedQueries(queries: TraceStep["queries"]): queries is TraceQueryResult[] {
  return !!queries && typeof queries[0] === "object";
}

function ThoughtBlock({ thought }: { thought: string }) {
  return (
    <details className="rounded-lg border border-violet-300/15 bg-violet-400/[0.05]">
      <summary className="flex cursor-pointer list-none items-center gap-1.5 px-2.5 py-1.5 text-[10.5px] text-violet-200 hover:text-white">
        <Brain size={11} className="flex-none text-violet-300" />
        <span className="min-w-0 flex-1">Мысли модели</span>
        <span className="text-[9px] normal-case text-violet-300/70">развернуть</span>
      </summary>
      <pre className="max-h-[320px] overflow-auto whitespace-pre-wrap break-words border-t border-violet-300/10 px-2.5 py-2 text-[10.5px] leading-relaxed text-violet-100/90">
        {thought}
      </pre>
    </details>
  );
}

function TraceStepBody({ step }: { step: TraceStep }) {
  // Ссылки веб-поиска: у старых снимков память тоже лежит в sources — без url их не рисуем.
  const webSources = (step.sources ?? []).filter((source) => source.url);
  return (
    <div className="space-y-2 px-3 pb-2.5">
      {step.reason ? (
        <div className="rounded-lg border border-sky-300/15 bg-sky-400/[0.05] px-2.5 py-1.5 text-[10.5px] leading-relaxed text-sky-100">
          <span className="text-[9px] uppercase tracking-wider text-sky-300/80">
            Обоснование модели
          </span>
          <div className="mt-0.5">{step.reason}</div>
        </div>
      ) : null}
      {step.thought ? <ThoughtBlock thought={step.thought} /> : null}
      {step.error ? <div className="text-[10.5px] text-rose-200">{step.error}</div> : null}
      {step.note ? <div className="text-[10px] text-ink-500">{step.note}</div> : null}

      {/* ── CLI-агент (Харнес) и Python-песочница: детали шагов ── */}
      {step.detail ? (
        <div className="rounded-lg border border-white/[0.06] bg-white/[0.02] px-2.5 py-1.5 text-[10.5px] leading-relaxed text-ink-200">
          {step.detail}
        </div>
      ) : null}

      {step.prompt ? (
        <details className="rounded-lg border border-sky-300/15 bg-sky-400/[0.04]">
          <summary className="flex cursor-pointer list-none items-center gap-1.5 px-2.5 py-1.5 text-[10.5px] text-sky-200 hover:text-white">
            📋 ТЗ, переданное CLI-агенту
            <span className="ml-auto font-mono text-[9px] normal-case text-sky-300/70">
              {formatTokens(step.prompt.length)} симв.
            </span>
          </summary>
          <pre className="max-h-[280px] overflow-auto whitespace-pre-wrap break-words border-t border-sky-300/10 px-2.5 py-2 font-mono text-[10.5px] leading-relaxed text-ink-300">
            {step.prompt}
          </pre>
        </details>
      ) : null}

      {step.output !== undefined ? (
        step.output.trim() ? (
          <div className="rounded-lg border border-sky-300/15 bg-black/25">
            <div className="flex items-center gap-1.5 border-b border-white/[0.06] px-2.5 py-1.5 text-[9.5px] uppercase tracking-wider text-sky-300/80">
              Лог работы CLI-агента
              <span className="ml-auto font-mono normal-case text-ink-500">
                {formatTokens(step.output.length)} симв.
              </span>
            </div>
            <pre className="max-h-[360px] overflow-auto whitespace-pre-wrap break-words px-2.5 py-2 font-mono text-[10.5px] leading-relaxed text-ink-300">
              {step.output}
            </pre>
          </div>
        ) : step.durationMs === undefined ? (
          <div className="px-1 text-[10.5px] italic text-ink-500">
            Агент работает — лог вывода появится здесь…
          </div>
        ) : (
          <div className="px-1 text-[10.5px] italic text-ink-500">
            Пустой вывод — агент ничего не напечатал
          </div>
        )
      ) : null}

      {step.code ? (
        <details className="rounded-lg border border-emerald-300/15 bg-emerald-400/[0.04]">
          <summary className="flex cursor-pointer list-none items-center gap-1.5 px-2.5 py-1.5 text-[10.5px] text-emerald-200 hover:text-white">
            💻 Код скрипта
            <span className="ml-auto font-mono text-[9px] normal-case text-emerald-300/70">
              {formatTokens(step.code.length)} симв.
            </span>
          </summary>
          <pre className="max-h-[280px] overflow-auto whitespace-pre-wrap break-words border-t border-emerald-300/10 px-2.5 py-2 font-mono text-[10.5px] leading-relaxed text-ink-300">
            {step.code}
          </pre>
        </details>
      ) : null}

      {step.stdout !== undefined || step.stderr !== undefined ? (
        <div className="grid gap-1 sm:grid-cols-2">
          {step.stdout !== undefined ? (
            <div className="rounded-lg border border-white/[0.06] bg-black/25">
              <div className="border-b border-white/[0.06] px-2.5 py-1 text-[9px] uppercase tracking-wider text-emerald-300/80">
                stdout
              </div>
              <pre className="max-h-[240px] overflow-auto whitespace-pre-wrap break-words px-2.5 py-2 font-mono text-[10px] leading-relaxed text-ink-300">
                {step.stdout || "(пусто)"}
              </pre>
            </div>
          ) : null}
          {step.stderr !== undefined ? (
            <div className="rounded-lg border border-rose-400/20 bg-rose-400/[0.05]">
              <div className="border-b border-white/[0.06] px-2.5 py-1 text-[9px] uppercase tracking-wider text-rose-300/80">
                stderr
              </div>
              <pre className="max-h-[240px] overflow-auto whitespace-pre-wrap break-words px-2.5 py-2 font-mono text-[10px] leading-relaxed text-ink-300">
                {step.stderr || "(пусто)"}
              </pre>
            </div>
          ) : null}
        </div>
      ) : null}

      {step.blocks?.length ? (
        <div className="grid gap-1 sm:grid-cols-2">
          {step.blocks.map((block) => (
            <details
              key={`${step.name}-${block.key}`}
              className="rounded-lg border border-white/[0.05] bg-white/[0.015]"
            >
              <summary className="flex cursor-pointer items-center gap-2 px-2 py-1 text-[10.5px] text-ink-200 hover:text-white">
                <span
                  className={clsx("h-2 w-2 flex-none rounded-full", BLOCK_DOT[block.key] || "bg-ink-400")}
                />
                <span className="min-w-0 flex-1 truncate">{block.label}</span>
                <span className="font-mono text-[9.5px] text-ink-300">{formatTokens(block.tokens)} ток.</span>
                <span className="w-[64px] text-right font-mono text-[9px] text-ink-600">
                  {formatTokens(block.chars)} симв.
                </span>
              </summary>
              {block.text ? (
                <pre className="max-h-[280px] overflow-auto whitespace-pre-wrap break-words border-t border-white/[0.06] px-2.5 py-2 font-mono text-[10px] leading-relaxed text-ink-300">
                  {block.text}
                  {block.truncated ? "\n\n[…обрезано для live-трассировки…]" : ""}
                </pre>
              ) : (
                <div className="border-t border-white/[0.06] px-2.5 py-1.5 text-[10px] text-ink-500">
                  блок пустой
                </div>
              )}
            </details>
          ))}
        </div>
      ) : null}

      {step.queries?.length ? (
        isDetailedQueries(step.queries) ? (
          <div className="space-y-1">
            {step.queries.map((item) => (
              <div
                key={`${step.name}-${item.query}`}
                className="flex items-start gap-2 rounded-lg border border-white/[0.05] bg-white/[0.015] px-2.5 py-1.5"
              >
                <span className={clsx("mt-0.5 font-semibold", QUERY_STATUS_STYLE[item.status] || "text-ink-400")}>
                  {item.status === "ok" ? "●" : item.status === "fallback" ? "◆" : "✕"}
                </span>
                <span className="min-w-0 flex-1 text-[10.5px] text-ink-200">{item.query}</span>
                {item.provider ? <span className="badge normal-case py-0 text-[8.5px]">{item.provider}</span> : null}
                {item.status === "fallback" ? (
                  <span className="text-[9px] text-amber-300">резервный провайдер</span>
                ) : null}
              </div>
            ))}
          </div>
        ) : (
          <div className="flex flex-wrap gap-1">
            {(step.queries as string[]).map((query, index) => (
              <span key={`${query}-${index}`} className="chip py-0.5 text-[9.5px]">
                {query}
              </span>
            ))}
          </div>
        )
      ) : null}

      {step.memorySources?.length ? (
        <div className="space-y-1.5">
          {step.memorySources.map((chunk, index) => (
            <div
              key={`${chunk.chatTitle}-${chunk.frameIndex}-${index}`}
              className="rounded-lg border border-fuchsia-300/15 bg-fuchsia-400/[0.04]"
            >
              <div className="flex items-start gap-2 px-2.5 py-1.5">
                <span className="mt-0.5 flex h-4 w-4 flex-none items-center justify-center rounded border border-white/10 bg-white/[0.04] font-mono text-[8.5px] text-ink-400">
                  {index + 1}
                </span>
                <span className="min-w-0 flex-1">
                  <span className="block truncate text-[10.5px] text-ink-100" title={chunk.chatTitle}>
                    «{chunk.chatTitle || "без названия"}»
                  </span>
                  <span className="block text-[9px] text-ink-500">
                    обмен #{chunk.frameIndex}
                    {chunk.date ? ` · ${formatDateTime(chunk.date)}` : ""}
                    {chunk.statusLabel ? ` · ${chunk.statusLabel}` : ""}
                  </span>
                </span>
                <span className="flex-none font-mono text-[9px] text-ink-500">
                  {formatTokens(chunk.tokens || 0)} ток.
                </span>
                <span
                  className="flex-none rounded border border-fuchsia-300/20 bg-fuchsia-400/[0.08] px-1.5 py-0.5 font-mono text-[9px] text-fuchsia-200"
                  title={`Итоговая релевантность (с реранком и time-decay)${
                    chunk.rerankScore !== undefined ? ` · реранк ${chunk.rerankScore.toFixed(3)}` : ""
                  }`}
                >
                  rel {chunk.score.toFixed(3)}
                </span>
              </div>
              {chunk.snippet ? (
                <details className="border-t border-fuchsia-300/10">
                  <summary className="cursor-pointer list-none px-2.5 py-1 text-[9.5px] text-fuchsia-200/70 hover:text-white">
                    текст фрагмента ({formatTokens(chunk.snippet.length)} симв.)
                  </summary>
                  <pre className="max-h-[260px] overflow-auto whitespace-pre-wrap break-words px-2.5 py-2 text-[10px] leading-relaxed text-ink-300">
                    {chunk.snippet}
                  </pre>
                </details>
              ) : null}
            </div>
          ))}
        </div>
      ) : null}

      {webSources.length ? (
        <div className="space-y-1">
          {webSources.map((source, index) => (
            <a
              key={`${source.url}-${index}`}
              href={source.url}
              target="_blank"
              rel="noreferrer noopener"
              className="flex items-start gap-2 rounded-lg border border-white/[0.06] bg-white/[0.02] px-2.5 py-1.5 transition-colors hover:border-sky-300/30 hover:bg-sky-400/[0.06]"
            >
              <span className="mt-0.5 flex h-4 w-4 flex-none items-center justify-center rounded border border-white/10 bg-white/[0.04] font-mono text-[8.5px] text-ink-400">
                {index + 1}
              </span>
              <span className="min-w-0 flex-1">
                <span className="block truncate text-[10.5px] text-ink-200">
                  {source.title || source.domain || source.url}
                </span>
                <span className="block truncate text-[9.5px] text-ink-500">{source.domain || source.url}</span>
              </span>
              <span className="flex-none font-mono text-[9px] text-ink-500">
                {formatTokens(source.tokens || 0)} ток.
                {source.chars ? ` · ${formatTokens(source.chars)} симв.` : ""}
              </span>
            </a>
          ))}
        </div>
      ) : null}
    </div>
  );
}

/** Есть ли у шага хоть что-то для показа в теле. Если пусты ВСЕ поля —
 *  блок служебный (например «CLI-агент готов»): без стрелки и без клика. */
function stepHasContent(step: TraceStep): boolean {
  return !!(
    (step.output !== undefined && step.output.trim()) ||
    (step.detail ?? "").trim() ||
    (step.reason ?? "").trim() ||
    (step.thought ?? "").trim() ||
    (step.prompt ?? "").trim() ||
    (step.code ?? "").trim() ||
    (step.stdout !== undefined && step.stdout.trim()) ||
    (step.stderr !== undefined && step.stderr.trim()) ||
    step.blocks?.length ||
    step.queries?.length
  );
}

function TraceSection({ steps, live }: { steps: TraceStep[]; live: boolean }) {
  return (
    <section className="rounded-xl border border-white/[0.08] bg-white/[0.015] p-3.5">
      <div className="mb-2 flex flex-wrap items-center gap-2 text-[10.5px] uppercase tracking-wider text-ink-400">
        <Zap size={12} className="text-amber-300" />
        Ход выполнения (Live Trace)
        {live ? (
          <span className="badge normal-case border-accent-400/25 bg-accent-500/[0.08] text-accent-200">
            <Loader2 size={9} className="spin" />
            выполняется
          </span>
        ) : null}
        <span className="ml-auto font-mono text-[9px] normal-case text-ink-600">
          {steps.length} шаг{steps.length === 1 ? "" : steps.length >= 5 ? "ов" : "а"}
        </span>
      </div>
      <div className="space-y-1.5">
        {steps.map((step, index) => {
          const expandable = stepHasContent(step);
          const key = `${step.name}-${step.round ?? ""}-${step.attempt ?? ""}-${index}`;
          const headerMeta = (
            <>
              {step.name === "search_error" ? (
                <AlertTriangle size={12} className="flex-none text-rose-300" />
              ) : step.name === "prompt_ready" ? (
                <Check size={12} className="flex-none text-accent-300" />
              ) : step.name === "harness_run" || step.name === "harness_ready" ? (
                <Bot size={12} className="flex-none text-sky-300" />
              ) : step.name === "python_run" || step.name === "python_ready" ? (
                <Terminal size={12} className="flex-none text-emerald-300" />
              ) : step.name === "search_round_decision" ? (
                <Brain size={12} className="flex-none text-amber-300" />
              ) : step.name === "memory_search" ? (
                <Brain size={12} className="flex-none text-fuchsia-300" />
              ) : (
                <ChevronsLeftRight size={12} className="flex-none rotate-90 text-ink-400" />
              )}
              <span className="min-w-0 flex-1 truncate">{step.title}</span>
              {step.found !== undefined ? (
                <span className="font-mono text-[9px] text-ink-500">найдено: {step.found}</span>
              ) : null}
              {step.tokens !== undefined && step.name !== "context_built" ? (
                <span className="font-mono text-[9.5px] text-ink-300">{formatTokens(step.tokens)} ток.</span>
              ) : null}
              {step.durationMs !== undefined ? (
                <span className="font-mono text-[9px] text-ink-500">
                  {step.durationMs < 1000
                    ? `${step.durationMs} мс`
                    : `${(step.durationMs / 1000).toFixed(1)} с`}
                </span>
              ) : null}
              {step.at ? (
                <span className="hidden font-mono text-[8.5px] text-ink-600 sm:inline">
                  {new Date(step.at).toLocaleTimeString("ru-RU")}
                </span>
              ) : null}
            </>
          );
          if (!expandable) {
            // Пустой служебный шаг: раскрывать нечего — без <details>, стрелки и клика.
            return (
              <div
                key={key}
                className={clsx("rounded-lg border", STEP_ACCENT[step.name] || "border-white/[0.07]")}
              >
                <div className="flex items-center gap-2 px-3 py-2 text-[10.5px] text-ink-200">
                  {headerMeta}
                </div>
              </div>
            );
          }
          return (
            <details
              key={key}
              className={clsx("group rounded-lg border", STEP_ACCENT[step.name] || "border-white/[0.07]")}
              open={step.name === "search_error" || (live && index === steps.length - 1)}
            >
              <summary className="flex cursor-pointer list-none items-center gap-2 px-3 py-2 text-[10.5px] text-ink-200 hover:text-white">
                {headerMeta}
                {/* Стрелка раскрытия: поворачивается, когда шаг развёрнут. */}
                <ChevronDown
                  size={12}
                  className="flex-none text-ink-500 transition-transform group-open:rotate-180"
                />
              </summary>
              <TraceStepBody step={step} />
            </details>
          );
        })}
      </div>
    </section>
  );
}

export default function RequestInspectorModal({
  open,
  onClose,
  chatId,
  requestKey,
  liveSteps,
  inlineSnapshot = null,
}: RequestInspectorModalProps) {
  const [snapshot, setSnapshot] = useState<RequestSnapshot | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const hasLive = !!liveSteps?.length;
  const live = hasLive && !snapshot?.traceSteps?.length;

  useEffect(() => {
    if (!open) return;
    setError(null);
    // Инлайн-снапшот (инкогнито): данные уже в памяти — fetch не нужен.
    if (inlineSnapshot) {
      setSnapshot(inlineSnapshot);
      setLoading(false);
      return;
    }
    setSnapshot(null);
    if (!requestKey) {
      if (!hasLive) setError("У этого ответа нет ключа снимка запроса.");
      return;
    }
    let cancelled = false;
    setLoading(true);
    api
      .getRequestSnapshot(chatId, requestKey)
      .then((data) => {
        if (!cancelled) setSnapshot(data);
      })
      .catch((reason) => {
        if (!cancelled) setError(extractErrorMessage(reason));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [open, chatId, requestKey, hasLive, inlineSnapshot]);

  const total = snapshot
    ? snapshot.totalTokens ||
      snapshot.blocks.reduce((sum, block) => sum + (block.tokens || 0), 0)
    : 0;

  const blocksWithText = useMemo(
    () => (snapshot?.blocks ?? []).filter((block) => block.text.trim()),
    [snapshot],
  );

  const traceSteps = snapshot?.traceSteps?.length ? snapshot.traceSteps : liveSteps ?? [];

  return (
    <Modal
      open={open}
      onClose={onClose}
      icon={<Braces size={17} />}
      title="Инспектор запроса"
      subtitle="Точный снимок контекста и токенов, реально отправленных в модель."
      size="xl"
      bodyClassName="space-y-4"
    >
      {traceSteps.length ? <TraceSection steps={traceSteps} live={live} /> : null}

      {loading ? (
        <div className="flex items-center justify-center gap-2 py-16 text-[12px] text-ink-300">
          <Loader2 size={16} className="spin" />
          Загружаю снимок запроса…
        </div>
      ) : error ? (
        <div className="rounded-xl border border-amber-300/20 bg-amber-300/[0.06] px-4 py-3 text-[12px] leading-relaxed text-amber-200">
          {error}
        </div>
      ) : snapshot ? (
        <>
          <div className="grid gap-2 sm:grid-cols-3">
            <div className="rounded-xl border border-white/[0.08] bg-white/[0.02] px-3.5 py-3">
              <div className="text-[9.5px] uppercase tracking-wider text-ink-500">
                Всего токенов
              </div>
              <div className="mt-1 font-mono text-[18px] font-semibold text-white">
                {formatTokens(total)}
              </div>
              {snapshot.usage?.prompt_tokens ? (
                <div className="mt-0.5 text-[9.5px] text-ink-500">
                  API usage: {formatTokens(snapshot.usage.prompt_tokens)} prompt
                </div>
              ) : null}
            </div>
            <div className="rounded-xl border border-white/[0.08] bg-white/[0.02] px-3.5 py-3">
              <div className="text-[9.5px] uppercase tracking-wider text-ink-500">
                Модель
              </div>
              <div className="mt-1 truncate font-mono text-[12px] text-ink-100" title={snapshot.model}>
                {snapshot.model || "—"}
              </div>
              <div className="mt-0.5 text-[9.5px] text-ink-500">
                {snapshot.messages.length} сообщений в запросе
              </div>
            </div>
            <div className="rounded-xl border border-white/[0.08] bg-white/[0.02] px-3.5 py-3">
              <div className="text-[9.5px] uppercase tracking-wider text-ink-500">
                Отправлено
              </div>
              <div className="mt-1 text-[12px] text-ink-100">
                {formatDateTime(snapshot.finishedAt || snapshot.createdAt)}
              </div>
              <div className="mt-0.5 text-[9.5px] text-ink-500">ответ #{snapshot.answerKey}</div>
            </div>
          </div>

          <section className="rounded-xl border border-white/[0.08] bg-white/[0.015] p-3.5">
            <div className="mb-2 flex items-center gap-1.5 text-[10.5px] uppercase tracking-wider text-ink-400">
              <Braces size={12} className="text-accent-300" />
              Разбивка токенов по блокам
            </div>
            <div className="flex h-2.5 w-full overflow-hidden rounded-full bg-white/[0.05]">
              {snapshot.blocks.map((block) => {
                const pct = total > 0 ? (block.tokens / total) * 100 : 0;
                if (pct <= 0) return null;
                return (
                  <div
                    key={block.key}
                    className={clsx("h-full", BLOCK_COLORS[block.key] || "bg-ink-400")}
                    style={{ width: `${pct}%` }}
                    title={`${block.label}: ${formatTokens(block.tokens)} ток.`}
                  />
                );
              })}
            </div>
            <div className="mt-2.5 grid gap-1.5 sm:grid-cols-2">
              {snapshot.blocks.map((block) => (
                <div
                  key={block.key}
                  className="flex items-center gap-2 rounded-lg border border-white/[0.05] bg-white/[0.015] px-2.5 py-1.5"
                >
                  <span
                    className={clsx(
                      "h-2 w-2 flex-none rounded-full",
                      BLOCK_DOT[block.key] || "bg-ink-400",
                    )}
                  />
                  <span className="min-w-0 flex-1 truncate text-[11px] text-ink-200">
                    {block.label}
                  </span>
                  <span className="font-mono text-[10.5px] text-ink-300">
                    {formatTokens(block.tokens)} ток.
                  </span>
                  <span className="w-[64px] text-right text-[9px] text-ink-600">
                    {formatTokens(block.chars)} симв.
                  </span>
                </div>
              ))}
            </div>
          </section>

          <section className="rounded-xl border border-white/[0.08] bg-white/[0.015] p-3.5">
            <div className="mb-2 flex flex-wrap items-center gap-2 text-[10.5px] uppercase tracking-wider text-ink-400">
              <Search size={12} className="text-sky-300" />
              Поиск
              <span className="badge normal-case">{snapshot.search.mode || "off"}</span>
              {snapshot.search.error ? (
                <span className="normal-case text-amber-200">{snapshot.search.error}</span>
              ) : null}
            </div>
            {snapshot.search.queries.length ? (
              <div className="mb-2 flex flex-wrap gap-1">
                {snapshot.search.queries.map((query, index) => (
                  <span key={`${query}-${index}`} className="chip py-0.5 text-[9.5px]">
                    {query}
                  </span>
                ))}
              </div>
            ) : (
              <div className="text-[11px] text-ink-500">Поисковые запросы не выполнялись.</div>
            )}
            {snapshot.search.sources.length ? (
              <div className="mt-2 space-y-1">
                {snapshot.search.sources.map((source, index) => (
                  <a
                    key={`${source.url}-${index}`}
                    href={source.url}
                    target="_blank"
                    rel="noreferrer noopener"
                    className="flex items-start gap-2 rounded-lg border border-white/[0.06] bg-white/[0.02] px-2.5 py-1.5 transition-colors hover:border-sky-300/30 hover:bg-sky-400/[0.06]"
                  >
                    <span className="mt-0.5 flex h-4 w-4 flex-none items-center justify-center rounded border border-white/10 bg-white/[0.04] font-mono text-[8.5px] text-ink-400">
                      {index + 1}
                    </span>
                    <span className="min-w-0 flex-1">
                      <span className="block truncate text-[11px] text-ink-200">
                        {source.title || source.domain || source.url}
                      </span>
                      <span className="block truncate text-[9.5px] text-ink-500">
                        {source.domain || source.url}
                      </span>
                    </span>
                    <span className="flex-none font-mono text-[9px] text-ink-500">
                      {formatTokens(source.tokens || 0)} ток.
                    </span>
                    <Globe size={11} className="mt-0.5 flex-none text-ink-600" />
                  </a>
                ))}
              </div>
            ) : null}
          </section>

          {blocksWithText.length ? (
            <section className="space-y-2">
              <div className="text-[10.5px] uppercase tracking-wider text-ink-400">
                Полный текст блоков запроса
              </div>
              {blocksWithText.map((block) => (
                <details
                  key={block.key}
                  className="rounded-xl border border-white/[0.07] bg-white/[0.015]"
                >
                  <summary className="flex cursor-pointer items-center gap-2 px-3 py-2 text-[10.5px] text-ink-300 hover:text-white">
                    <span
                      className={clsx(
                        "h-2 w-2 flex-none rounded-full",
                        BLOCK_DOT[block.key] || "bg-ink-400",
                      )}
                    />
                    {block.label}
                    <span className="ml-auto font-mono text-[9px] text-ink-600">
                      {formatTokens(block.tokens)} ток. · {formatTokens(block.chars)} симв.
                    </span>
                  </summary>
                  <pre className="max-h-[420px] overflow-auto whitespace-pre-wrap break-words border-t border-white/[0.06] px-3.5 py-3 font-mono text-[11px] leading-relaxed text-ink-200">
                    {block.text}
                  </pre>
                </details>
              ))}
            </section>
          ) : null}

          <details className="rounded-xl border border-white/[0.07] bg-white/[0.015]">
            <summary className="flex cursor-pointer items-center gap-2 px-3 py-2 text-[10.5px] text-ink-300 hover:text-white">
              <MessagesSquare size={12} className="text-accent-300" />
              Итоговый массив сообщений ({snapshot.messages.length})
              <span className="ml-auto text-[9px] text-ink-600">
                изображения заменены компактными метками
              </span>
            </summary>
            <div className="border-t border-white/[0.06] p-2">
              <CodeBlock
                code={JSON.stringify(snapshot.messages, null, 2)}
                language="json"
              />
            </div>
          </details>
        </>
      ) : null}
    </Modal>
  );
}
