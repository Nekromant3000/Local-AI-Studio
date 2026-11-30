import { useEffect, useMemo, useState } from "react";
import { Braces, Globe, Loader2, MessagesSquare, Search } from "lucide-react";
import clsx from "clsx";
import { api, extractErrorMessage } from "../lib/api";
import { formatDateTime } from "../lib/format";
import type { RequestSnapshot } from "../types";
import CodeBlock from "./CodeBlock";
import Modal from "./Modal";

interface RequestInspectorModalProps {
  open: boolean;
  onClose: () => void;
  chatId: string;
  requestKey: string | null | undefined;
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

function formatTokens(value: number): string {
  return Math.max(0, Math.round(value)).toLocaleString("ru-RU");
}

export default function RequestInspectorModal({
  open,
  onClose,
  chatId,
  requestKey,
}: RequestInspectorModalProps) {
  const [snapshot, setSnapshot] = useState<RequestSnapshot | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!open) return;
    setSnapshot(null);
    setError(null);
    if (!requestKey) {
      setError("У этого ответа нет ключа снимка запроса.");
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
  }, [open, chatId, requestKey]);

  const total = snapshot
    ? snapshot.totalTokens ||
      snapshot.blocks.reduce((sum, block) => sum + (block.tokens || 0), 0)
    : 0;

  const blocksWithText = useMemo(
    () => (snapshot?.blocks ?? []).filter((block) => block.text.trim()),
    [snapshot],
  );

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
