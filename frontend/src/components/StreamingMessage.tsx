import { useEffect, useState } from "react";
import {
  AlertTriangle,
  Bot,
  Brain,
  ChevronDown,
  ChevronRight,
  Globe,
  Square,
  Timer,
} from "lucide-react";
import { formatElapsed } from "../lib/format";
import { stripRawBlocks } from "../lib/harnessText";
import { useAppStore } from "../store/useAppStore";
import type { SearchProgress } from "../types";
import MarkdownView from "./MarkdownView";
import MediaGallery from "./MediaGallery";
import ProductCards from "./ProductCards";
import PythonRunFrames from "./PythonRunFrames";
import HarnessRunFrames from "./HarnessRunFrames";

function searchStatusLabel(search: SearchProgress): string {
  const deep = search.mode === "deep";
  if (search.phase === "error") return search.message || "Ошибка веб-поиска";
  if (search.phase === "done") {
    return search.sources.length
      ? `Найдено источников: ${search.sources.length}`
      : "Поиск: ничего не найдено";
  }
  if (deep) {
    const found = search.totalSources ? ` · источников: ${search.totalSources}` : "";
    return `Deep Research: раунд ${search.round} из ${search.maxRounds}…${found}`;
  }
  return search.phase === "round" && search.totalSources
    ? `Найдено источников: ${search.totalSources}`
    : "Ищу в сети…";
}

export default function StreamingMessage() {
  const streaming = useAppStore((state) => state.streaming);
  const activeId = useAppStore((state) => state.activeId);
  const stopGeneration = useAppStore((state) => state.stopGeneration);
  const [thinkingOpen, setThinkingOpen] = useState(true);
  const [, setTick] = useState(0);

  useEffect(() => {
    const timer = setInterval(() => setTick((value) => value + 1), 1000);
    return () => clearInterval(timer);
  }, []);

  if (!streaming) return null;
  const hasReasoning = Boolean(streaming.reasoning);
  // Сырые <harness>…</harness> и <python>…</python> блоки (в т.ч. незакрытые
  // открывающие теги во время стриминга) вырезаются из текста: ТЗ и вывод уже
  // идут в карточке «CLI-агент» (HarnessRunFrames), Python-код — в PythonRunFrames.
  const content = stripRawBlocks(streaming.content);
  const hasContent = Boolean(content);
  const search = streaming.search;
  const searchActive = search && search.phase !== "done" && search.phase !== "error";
  // Режим «Авто»: если модель так и не выполнила ни одного поискового запроса,
  // пустая плашка «Поиск: ничего не найдено» только шумит — скрываем её.
  // Этап 2: при выключенном веб-поиске плашка не показывается вовсе
  // (trace_step создаёт дефолтный SearchProgress даже без поиска).
  const searchPlateVisible =
    streaming.searchEnabled &&
    !!search &&
    !(
      search.mode === "auto" &&
      search.phase === "done" &&
      !search.sources.length &&
      !search.queries.length
    );

  return (
    <section className="w-full animate-fade-up">
      <div className="rounded-2xl border border-accent-400/20 bg-accent-500/[0.035] px-4 py-3">
        <div className="mb-2 flex items-center gap-2">
          <div className="relative flex h-6 w-6 items-center justify-center rounded-lg border border-violet-300/25 bg-violet-400/10 text-violet-200">
            <Bot size={13} />
            <span className="absolute -right-0.5 -top-0.5 h-1.5 w-1.5 animate-pulse rounded-full bg-emerald-400" />
          </div>
          <span className="text-[11.5px] font-semibold text-ink-100">Модель</span>
          <span className="badge border-emerald-300/20 bg-emerald-300/[0.06] text-emerald-200">
            генерация
          </span>
          <span className="hidden items-center gap-1 text-[10px] text-ink-400 sm:inline-flex">
            <Timer size={11} />
            {formatElapsed(streaming.startedAt)}
          </span>
          <span className="truncate font-mono text-[9.5px] text-ink-500">{streaming.model}</span>
          <button
            type="button"
            className="btn btn-danger ml-auto h-7 px-2.5 text-[11px]"
            onClick={stopGeneration}
          >
            <Square size={11} fill="currentColor" />
            Остановить
          </button>
        </div>

        {searchPlateVisible ? (
          <div
            className={
              search.phase === "error"
                ? "mb-2 flex items-start gap-2 rounded-lg border border-rose-400/25 bg-rose-400/[0.07] px-2.5 py-1.5 text-[11px] text-rose-200"
                : "mb-2 flex flex-wrap items-center gap-2 rounded-lg border border-sky-300/15 bg-sky-400/[0.05] px-2.5 py-1.5 text-[11px] text-sky-100"
            }
          >
            {search.phase === "error" ? (
              <AlertTriangle size={12} className="mt-0.5 flex-none text-rose-300" />
            ) : (
              <Globe size={12} className={searchActive ? "flex-none animate-pulse text-sky-300" : "flex-none text-sky-300"} />
            )}
            <span>{searchStatusLabel(search)}</span>
            {search.queries.length ? (
              <span className="flex flex-wrap gap-1">
                {search.queries.slice(-3).map((query, index) => (
                  <span key={`${query}-${index}`} className="chip py-0.5 text-[9px]">
                    {query}
                  </span>
                ))}
              </span>
            ) : null}
          </div>
        ) : null}

        {hasReasoning ? (
          <div className="mb-2 overflow-hidden rounded-xl border border-violet-300/15 bg-violet-400/[0.04]">
            <button
              type="button"
              className="flex w-full items-center gap-2 px-2.5 py-1.5 text-left hover:bg-white/[0.03]"
              onClick={() => setThinkingOpen((value) => !value)}
            >
              {thinkingOpen ? (
                <ChevronDown size={13} className="text-violet-300" />
              ) : (
                <ChevronRight size={13} className="text-violet-300" />
              )}
              <Brain size={13} className="text-violet-300" />
              <span className="text-[11px] font-medium text-violet-200">Размышления модели</span>
              <span className="ml-auto text-[9.5px] text-ink-500">
                {streaming.reasoning.length.toLocaleString("ru-RU")} символов
              </span>
            </button>
            {thinkingOpen ? (
              <div className="max-h-64 overflow-y-auto border-t border-violet-300/10 px-3 py-2">
                <MarkdownView compact className="text-ink-300/90">
                  {streaming.reasoning}
                </MarkdownView>
              </div>
            ) : null}
          </div>
        ) : null}

        {/* Шаг 7.2: живые запуски Python — строго до текста ответа модели */}
        {streaming.pythonRuns.length ? (
          <PythonRunFrames runs={streaming.pythonRuns} chatId={activeId ?? undefined} />
        ) : null}

        {/* CLI-агент (Харнес): живые запуски внешнего агента — до текста ответа */}
        {streaming.harnessRuns.length ? (
          <HarnessRunFrames runs={streaming.harnessRuns} chatId={activeId ?? undefined} />
        ) : null}

        {/* Витрина «Вайб-шопинг» из search_done — над ответом модели */}
        {search?.products?.length || search?.captchaRequired ? (
          <ProductCards products={search.products} captchaRequired={search.captchaRequired} />
        ) : null}

        {/* Шаг 3: медиа-галерея из search_done — над ответом модели */}
        {search?.media ? <MediaGallery media={search.media} /> : null}

        {hasContent ? (
          <>
            <MarkdownView
              citations={search?.sources.map((source) => ({
                url: source.url,
                title: source.title,
                domain: source.domain,
                snippet: source.snippet,
                author: source.author,
                publishedDate: source.publishedDate,
              }))}
              citationIdPrefix="cite-stream"
            >
              {content}
            </MarkdownView>
            <span className="stream-caret" />
          </>
        ) : !hasReasoning ? (
          <div className="flex items-center gap-2 py-2 text-[12px] text-ink-400">
            <span className="typing-dot" />
            <span className="typing-dot" />
            <span className="typing-dot" />
            <span className="ml-1">Ожидаю ответ модели…</span>
          </div>
        ) : (
          <div className="flex items-center gap-2 py-1 text-[11px] text-ink-400">
            <span className="typing-dot" />
            <span className="typing-dot" />
            <span className="typing-dot" />
            <span className="ml-1">Формирую ответ…</span>
          </div>
        )}

        <div className="mt-2 flex items-center gap-2 border-t border-white/[0.05] pt-1.5 text-[9.5px] text-ink-500">
          <span>{formatElapsed(streaming.startedAt)}</span>
          <span>·</span>
          <span>
            {streaming.removedCount > 0
              ? `удалено последующих фреймов: ${streaming.removedCount}`
              : "контекст сохранён"}
          </span>
          <span className="ml-auto">SSE · поток</span>
        </div>
      </div>
    </section>
  );
}
