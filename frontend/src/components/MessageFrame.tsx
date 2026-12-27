import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import {
  AlertTriangle,
  Bot,
  Braces,
  Check,
  Globe,
  Link2,
  Loader2,
  Pencil,
  Play,
  Save,
  Search,
  Trash2,
  User,
  X,
} from "lucide-react";
import clsx from "clsx";
import type { DisplayTurn, GroundingMetadata, ProductCard, SearchMedia } from "../types";
import { formatDateTime } from "../lib/format";
import { isThought } from "../lib/frames";
import { api, extractErrorMessage } from "../lib/api";
import { stripRawBlocks } from "../lib/harnessText";
import { useAppStore } from "../store/useAppStore";
import AttachmentGrid from "./AttachmentGrid";
import CodeBlock from "./CodeBlock";
import ConfirmDialog from "./ConfirmDialog";
import CopyButton from "./CopyButton";
import MarkdownView, { type CitationSource } from "./MarkdownView";
import MediaGallery from "./MediaGallery";
import ProductCards from "./ProductCards";
import PythonRunFrames from "./PythonRunFrames";
import HarnessRunFrames from "./HarnessRunFrames";
import RequestInspectorModal from "./RequestInspectorModal";
import ThinkingBlock from "./ThinkingBlock";
import UrlContextChips from "./UrlContextChips";
import YouTubeCards, { collectVideoIds, isHiddenYoutubeAttachment } from "./YouTubeCards";

interface MessageFrameProps {
  turn: DisplayTurn;
  turns: DisplayTurn[];
  chatId: string;
}

function domainOf(url: string): string {
  try {
    // Чистый домен без ведущего «www.» (единый вид с MediaGallery).
    return new URL(url).hostname.replace(/^www\./, "");
  } catch {
    return url;
  }
}

// Мусорные значения SearXNG («url», «video», «link») считаем пустыми: под
// источником показываем заголовок/автор либо чистый домен, но не сырой URL.
const GARBAGE_LABELS = new Set(["url", "video", "link", "http", "https", "web"]);

function cleanLabel(value?: string | null): string {
  const text = String(value ?? "").trim();
  if (!text || GARBAGE_LABELS.has(text.toLowerCase())) return "";
  return text;
}

/** Источники/запросы/медиа/товары из GAS-совместимого groundingMetadata (работает и для архивных GAS-чатов). */
function readGrounding(metadata: GroundingMetadata | null | undefined): {
  sources: CitationSource[];
  queries: string[];
  media?: SearchMedia;
  /** Витрина «Вайб-шопинг»: карточки товаров над ответом. */
  products?: ProductCard[];
  /** Сайт запросил капчу: кнопка «открыть профиль браузера». */
  captchaRequired?: boolean;
} | null {
  if (!metadata || typeof metadata !== "object") return null;
  const sources = (metadata.groundingChunks ?? [])
    .map((chunk) => {
      const web = chunk?.web;
      const source: CitationSource = {
        url: String(web?.uri || ""),
        title: String(web?.title || ""),
      };
      // Расширение LAS: домен/сниппет/автор/дата — для ховер-тултипа сноски [N].
      if (web?.domain) source.domain = String(web.domain);
      if (web?.snippet) source.snippet = String(web.snippet);
      if (web?.author) source.author = String(web.author);
      if (web?.publishedDate) source.publishedDate = String(web.publishedDate);
      return source;
    })
    .filter((source) => source.url);
  const queries = (metadata.webSearchQueries ?? [])
    .map((query) => String(query).trim())
    .filter(Boolean);
  const media = metadata.media;
  const hasMedia = Boolean(
    media && ((media.videos?.length ?? 0) + (media.images?.length ?? 0)) > 0,
  );
  // «Вайб-шопинг»: карточки товаров и флаг капчи (пишет бэкенд, GAS игнорирует).
  const products = (metadata.products ?? []).filter((card) => Boolean(card?.url));
  const captchaRequired = Boolean(metadata.captcha_required);
  if (!sources.length && !queries.length && !hasMedia && !products.length && !captchaRequired)
    return null;
  return {
    sources,
    queries,
    media: hasMedia ? media : undefined,
    products: products.length ? products : undefined,
    captchaRequired: captchaRequired || undefined,
  };
}

export default function MessageFrame({ turn, turns, chatId }: MessageFrameProps) {
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState(turn.text);
  const [saving, setSaving] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [confirmRun, setConfirmRun] = useState(false);
  const [requestOpen, setRequestOpen] = useState(false);
  const textareaRef = useRef<HTMLTextAreaElement>(null);

  const isUser = turn.kind === "user";
  const updateChunkText = useAppStore((state) => state.updateChunkText);
  const deleteFrames = useAppStore((state) => state.deleteFrames);
  const saveNow = useAppStore((state) => state.saveNow);
  const regenerateFrom = useAppStore((state) => state.regenerateFrom);
  const generating = useAppStore((state) => state.generating);
  const totalChunks = useAppStore(
    (state) => state.doc?.chat.chunkedPrompt?.chunks?.length ?? 0,
  );
  const togglePin = useAppStore((state) => state.togglePin);
  const pinned = useAppStore(
    (state) => state.compaction?.pinnedIndices?.includes(turn.mainIndex) ?? false,
  );

  // Шаг 6.4 — метки качества ответа для RAG (POST /api/memory/mark).
  // frame_index считается как в бэкенде (rag_store.iter_frames): порядковый
  // номер пользовательского вопроса (0-based, без isThought-чанков), к которому
  // относится этот ответ модели.
  const frameIndex = useMemo(() => {
    if (isUser) return -1;
    let questions = 0;
    for (const entry of turns) {
      for (const { index, chunk } of entry.chunks) {
        if (index >= turn.startIndex) break;
        if (chunk.role === "user" && !isThought(chunk)) questions += 1;
      }
      if (entry.startIndex >= turn.startIndex) break;
    }
    return Math.max(0, questions - 1);
  }, [isUser, turn, turns]);

  const setError = useAppStore((state) => state.setError);
  const [mark, setMark] = useState<"neutral" | "verified" | "failed">("neutral");
  const [markBusy, setMarkBusy] = useState(false);

  const applyMark = async (status: "verified" | "failed") => {
    if (markBusy || generating) return;
    const next = mark === status ? "neutral" : status;
    setMarkBusy(true);
    try {
      await api.markMemoryFrame(chatId, frameIndex, next);
      setMark(next);
    } catch (error) {
      setError(`Метка памяти: ${extractErrorMessage(error)}`);
    } finally {
      setMarkBusy(false);
    }
  };

  const mainChunk = turn.chunks.find((entry) => entry.index === turn.mainIndex)?.chunk;
  // Сырые блоки <harness>…</harness> и <python>…</python> вырезаются из основного
  // текста: ТЗ и вывод CLI-агента уже показаны в спойлере карточки «CLI-агент»
  // (HarnessRunFrames), код Python — в карточках PythonRunFrames. В исходнике
  // (draft редактирования) текст остаётся нетронутым.
  const displayText = useMemo(
    () => (isUser ? turn.text : stripRawBlocks(turn.text)),
    [isUser, turn.text],
  );
  // Этап 2: чанк, сохранённый при мягком прерывании (steer) — бейдж «↳ Перебито»
  // в шапке и защита от заглушки «Пустой фрейм» (в чанке есть мысли/Python-шаги).
  const steered = !isUser && Boolean(mainChunk?.steered || mainChunk?.interrupted);
  // YouTube-видео сообщения считаем один раз: по ним рисуются карточки, а
  // серые заглушки вложений тех же роликов скрываются в блоке вложений.
  const youtubeIds = useMemo(() => (isUser ? collectVideoIds(turn) : []), [isUser, turn]);
  const visibleAttachments = useMemo(
    () => turn.attachments.filter((item) => !isHiddenYoutubeAttachment(item, youtubeIds)),
    [turn.attachments, youtubeIds],
  );
  // Grounding поиска (groundingMetadata): и для наших генераций, и для архивных GAS-чатов.
  const grounding = useMemo(
    () => (isUser ? null : readGrounding(mainChunk?.groundingMetadata)),
    [isUser, mainChunk],
  );
  const citePrefix = `cite-${turn.mainIndex}`;
  // Ключ снимка запроса — createTime ответного чанка: именно его бэкенд
  // использует как answerKey в data/chat_meta/*.requests.json.
  const requestKey =
    isUser || !mainChunk ? null : String(mainChunk.createTime || turn.timestamp || "") || null;
  const serviceData: Array<{ label: string; value: unknown }> = [];
  if (mainChunk?.grounding) serviceData.push({ label: "Grounding", value: mainChunk.grounding });
  if (mainChunk?.citations?.length)
    serviceData.push({ label: "Citations", value: mainChunk.citations });
  if (mainChunk?.errorMessage) serviceData.push({ label: "Error", value: mainChunk.errorMessage });

  useEffect(() => {
    setEditing(false);
    setDraft(turn.text);
  }, [turn.mainIndex, turn.text]);

  useEffect(() => {
    if (!editing) return;
    const node = textareaRef.current;
    if (!node) return;
    node.focus();
    node.setSelectionRange(node.value.length, node.value.length);
    node.style.height = "auto";
    node.style.height = `${Math.min(480, Math.max(120, node.scrollHeight))}px`;
  }, [editing]);

  const startEdit = () => {
    setDraft(turn.text);
    setEditing(true);
  };

  const save = async (thenRegenerate = false) => {
    if (saving) return;
    setSaving(true);
    try {
      if (draft !== turn.text) updateChunkText(turn.mainIndex, draft);
      setEditing(false);
      if (thenRegenerate) {
        await regenerateFrom(runIndex);
      } else {
        await saveNow();
      }
    } finally {
      setSaving(false);
    }
  };

  const remove = async () => {
    const indices = Array.from(new Set(turn.chunks.map(({ index }) => index)));
    deleteFrames(indices);
    await saveNow();
  };

  const run = () => {
    if (generating) return;
    void regenerateFrom(runIndex);
  };

  const runIndex = isUser ? turn.endIndex : turn.startIndex;
  const laterChunks = Math.max(0, totalChunks - (runIndex + 1));

  const header = (
    <div className="mb-1.5 flex flex-wrap items-center gap-2">
      <div
        className={clsx(
          "flex h-6 w-6 flex-none items-center justify-center rounded-lg border",
          isUser
            ? "border-sky-300/20 bg-sky-400/10 text-sky-300"
            : "border-violet-300/20 bg-violet-400/10 text-violet-300",
        )}
      >
        {isUser ? <User size={13} /> : <Bot size={13} />}
      </div>
      <span className="text-[11.5px] font-semibold text-ink-100">
        {isUser ? "Вы" : "Модель"}
      </span>
      {turn.timestamp ? (
        <span className="text-[10px] text-ink-500">{formatDateTime(turn.timestamp)}</span>
      ) : null}
      {mainChunk?.finishReason === "MAX_TOKENS" ? (
        <span className="badge border-amber-300/20 bg-amber-300/[0.07] text-amber-200">
          лимит токенов
        </span>
      ) : null}
      {steered ? (
        <span
          className="badge border-sky-300/20 bg-sky-400/[0.07] text-sky-200"
          title="Ответ прерван мягкой инструкцией (steer): частичные мысли и Python-шаги сохранены"
        >
          ↳ Перебито
        </span>
      ) : null}
      {typeof mainChunk?.tokenCount === "number" && mainChunk.tokenCount > 0 ? (
        <span className="hidden text-[9.5px] text-ink-500 sm:inline">
          {mainChunk.tokenCount} ток.
        </span>
      ) : null}
      <span className="ml-auto font-mono text-[9px] text-ink-600">
        #{turn.mainIndex}
      </span>
      <button
        type="button"
        className={clsx(
          "chip !py-0.5 text-[9px] transition-colors",
          pinned
            ? "!border-amber-300/30 !bg-amber-300/[0.1] text-amber-200"
            : "text-ink-500 hover:text-ink-200",
        )}
        onClick={() => void togglePin(turn.mainIndex)}
        title={
          pinned
            ? "Сообщение закреплено: не попадает под сжатие и всегда уходит в запрос целиком. Нажмите, чтобы открепить"
            : "Закрепить сообщение: оно не попадёт под сжатие и всегда уйдёт в запрос целиком"
        }
      >
        📌 {pinned ? "Закреплено" : "Закрепить"}
      </button>
      {!isUser ? (
        <button
          type="button"
          className={clsx(
            "chip !py-0.5 text-[9px] transition-colors",
            mark === "verified"
              ? "!border-emerald-300/30 !bg-emerald-300/[0.1] text-emerald-200"
              : "text-ink-500 hover:text-ink-200",
          )}
          onClick={() => void applyMark("verified")}
          disabled={markBusy || generating}
          title={
            mark === "verified"
              ? "Ответ помечен как рабочее решение: его фрагменты получают вес в глобальном поиске (RAG). Нажмите, чтобы снять метку"
              : "✅ Рабочее решение — фрагменты этого ответа получат вес в глобальном поиске (RAG)"
          }
        >
          ✅
        </button>
      ) : null}
      {!isUser ? (
        <button
          type="button"
          className={clsx(
            "chip !py-0.5 text-[9px] transition-colors",
            mark === "failed"
              ? "!border-rose-400/30 !bg-rose-400/[0.1] text-rose-200"
              : "text-ink-500 hover:text-ink-200",
          )}
          onClick={() => void applyMark("failed")}
          disabled={markBusy || generating}
          title={
            mark === "failed"
              ? "Ответ помечен как неудачная попытка: его фрагменты полностью исключены из глобального поиска (RAG). Нажмите, чтобы снять метку"
              : "❌ Неудачная попытка — фрагменты этого ответа будут исключены из глобального поиска (RAG)"
          }
        >
          ❌
        </button>
      ) : null}
    </div>
  );

  const editingBlock = (
    <div className="rounded-xl border border-accent-400/30 bg-[#080e1b] p-2">
      <textarea
        ref={textareaRef}
        className="field resize-y border-0 bg-transparent px-2 py-1.5 font-mono text-[13px] leading-relaxed focus:shadow-none"
        value={draft}
        onChange={(event) => {
          setDraft(event.target.value);
          const node = event.currentTarget;
          node.style.height = "auto";
          node.style.height = `${Math.min(480, Math.max(120, node.scrollHeight))}px`;
        }}
        onKeyDown={(event) => {
          if (event.key === "Escape") {
            event.preventDefault();
            setEditing(false);
          }
          if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
            event.preventDefault();
            void save(false);
          }
        }}
        placeholder="Текст сообщения…"
      />
      <div className="mt-2 flex flex-wrap items-center gap-2">
        <button
          type="button"
          className="btn btn-primary"
          onClick={() => void save(false)}
          disabled={saving}
        >
          {saving ? <Loader2 size={13} className="spin" /> : <Save size={13} />}
          Сохранить
        </button>
        {isUser ? (
          <button
            type="button"
            className="btn"
            onClick={() => void save(true)}
            disabled={saving || generating}
            title="Сохранить и сгенерировать ответ с этого сообщения"
          >
            <Play size={13} />
            Сохранить и ответить
          </button>
        ) : null}
        <button
          type="button"
          className="btn btn-ghost"
          onClick={() => setEditing(false)}
          disabled={saving}
        >
          <X size={13} />
          Отмена
        </button>
        <span className="ml-auto text-[10px] text-ink-500">
          {draft.length.toLocaleString("ru-RU")} символов · Ctrl+Enter — сохранить
        </span>
      </div>
    </div>
  );

  // Текст/code/служебное — без блока вложений (у user они рисуются отдельными
  // фреймами над текстом; у model остаются внутри, но вертикальным столбиком).
  const textBody = (
    <>
      {/* Витрина «Вайб-шопинг»: карточки товаров (+ плашка капчи) — над ответом */}
      {grounding?.products?.length || grounding?.captchaRequired ? (
        <ProductCards products={grounding.products} captchaRequired={grounding.captchaRequired} />
      ) : null}

      {/* Шаг 3: медиа-галерея (видео/картинки поиска) — над ответом модели */}
      {grounding?.media ? <MediaGallery media={grounding.media} /> : null}

      {mainChunk?.pythonRuns?.length ? (
        <PythonRunFrames runs={mainChunk.pythonRuns} chatId={chatId} />
      ) : null}

      {/* CLI-агент (Харнес): сохранённые запуски внешнего агента этого ответа */}
      {mainChunk?.harnessRuns?.length ? (
        <HarnessRunFrames runs={mainChunk.harnessRuns} chatId={chatId} />
      ) : null}

      {mainChunk?.executableCode?.code ? (
        <CodeBlock
          code={mainChunk.executableCode.code}
          language={mainChunk.executableCode.language}
        />
      ) : null}

      {displayText.trim() ? (
        <MarkdownView citations={grounding?.sources} citationIdPrefix={citePrefix}>
          {displayText}
        </MarkdownView>
      ) : !turn.attachments.length &&
        !mainChunk?.executableCode?.code &&
        !mainChunk?.codeExecutionResult?.output &&
        // Этап 2: «Пустой фрейм» только если реально пусто — без мыслей,
        // Python-шагов, медиа-галереи, витрины товаров и признака перебивания.
        !turn.thoughtIndices.length &&
        !mainChunk?.pythonRuns?.length &&
        !mainChunk?.harnessRuns?.length &&
        !grounding?.media &&
        !grounding?.products?.length &&
        !grounding?.captchaRequired &&
        !steered ? (
        <div className="py-1 text-[12.5px] italic text-ink-500">Пустой фрейм</div>
      ) : null}

      {mainChunk?.codeExecutionResult?.output ? (
        <details className="mt-2 rounded-lg border border-white/[0.08] bg-white/[0.015]">
          <summary className="flex cursor-pointer list-none items-center gap-2 px-3 py-1.5 text-[10px] uppercase tracking-wider text-ink-400 hover:text-ink-200">
            <Check size={12} className="text-emerald-300" />
            Результат выполнения
            {mainChunk.codeExecutionResult.outcome ? (
              <span className="badge">{mainChunk.codeExecutionResult.outcome}</span>
            ) : null}
          </summary>
          <div className="border-t border-white/[0.06] p-2">
            <CodeBlock code={mainChunk.codeExecutionResult.output} language="text" />
          </div>
        </details>
      ) : null}

      {mainChunk?.errorMessage ? (
        <div className="mt-2 flex items-start gap-2 rounded-lg border border-rose-400/25 bg-rose-400/[0.07] px-3 py-2 text-[12px] text-rose-200">
          <AlertTriangle size={14} className="mt-0.5 flex-none" />
          <span className="whitespace-pre-wrap">{mainChunk.errorMessage}</span>
        </div>
      ) : null}

      {isUser ? <UrlContextChips chatId={chatId} text={turn.text} /> : null}

      {grounding ? (
        <div className="mt-3 space-y-1.5">
          {grounding.sources.length ? (
            <details
              open={grounding.sources.length <= 8}
              className="rounded-lg border border-white/[0.07] bg-white/[0.015]"
            >
              <summary className="flex cursor-pointer items-center gap-1.5 px-3 py-1.5 text-[10.5px] text-ink-400 hover:text-ink-200">
                <Globe size={12} className="flex-none text-sky-300" />
                Источники ({grounding.sources.length})
                <span className="ml-auto text-[9px] text-ink-600">клик по [N] в ответе ведёт сюда</span>
              </summary>
              <div className="grid gap-1.5 border-t border-white/[0.06] p-2">
                {grounding.sources.map((source, index) => (
                  <a
                    key={`${source.url}-${index}`}
                    id={`${citePrefix}-${index + 1}`}
                    href={source.url}
                    target="_blank"
                    rel="noreferrer noopener"
                    title={source.url}
                    className="flex min-w-0 items-start gap-2 overflow-hidden rounded-lg border border-white/[0.06] bg-white/[0.02] px-2.5 py-1.5 transition-colors hover:border-sky-300/30 hover:bg-sky-400/[0.06]"
                  >
                    <span className="mt-0.5 flex h-4 w-4 flex-none items-center justify-center rounded border border-white/10 bg-white/[0.04] font-mono text-[8.5px] font-semibold text-ink-400">
                      {index + 1}
                    </span>
                    <span className="min-w-0 flex-1 overflow-hidden">
                      <span className="block truncate text-[11px] text-ink-200">
                        {cleanLabel(source.title) || domainOf(source.url)}
                      </span>
                      <span className="block truncate text-[9.5px] text-ink-500">
                        {cleanLabel(source.author) || cleanLabel(source.domain) || domainOf(source.url)}
                        {source.publishedDate ? ` · ${source.publishedDate}` : ""}
                      </span>
                    </span>
                    <Link2 size={11} className="mt-0.5 flex-none text-ink-600" />
                  </a>
                ))}
              </div>
            </details>
          ) : null}
          {grounding.queries.length ? (
            <details className="rounded-lg border border-white/[0.07] bg-white/[0.015]">
              <summary className="flex cursor-pointer items-center gap-1.5 px-3 py-1.5 text-[10.5px] text-ink-400 hover:text-ink-200">
                <Search size={12} className="flex-none text-ink-400" />
                Поисковые запросы ({grounding.queries.length})
              </summary>
              <div className="flex flex-wrap gap-1 border-t border-white/[0.06] p-2">
                {grounding.queries.map((query, index) => (
                  <span key={`${query}-${index}`} className="chip py-0.5 text-[9.5px]">
                    {query}
                  </span>
                ))}
              </div>
            </details>
          ) : null}
        </div>
      ) : null}

      {serviceData.length ? (
        <details className="mt-3 rounded-lg border border-white/[0.07] bg-white/[0.015]">
          <summary className="cursor-pointer px-3 py-1.5 text-[10.5px] text-ink-400 hover:text-ink-200">
            Служебные данные ({serviceData.map((entry) => entry.label).join(", ")})
          </summary>
          <div className="border-t border-white/[0.06] p-2">
            {serviceData.map((entry) => (
              <div key={entry.label} className="mb-1 last:mb-0">
                <div className="px-1 py-1 text-[10px] uppercase tracking-wider text-ink-500">
                  {entry.label}
                </div>
                <CodeBlock
                  code={
                    typeof entry.value === "string"
                      ? entry.value
                      : JSON.stringify(entry.value, null, 2)
                  }
                  language={typeof entry.value === "string" ? "text" : "json"}
                />
              </div>
            ))}
          </div>
        </details>
      ) : null}
    </>
  );

  const actions = (
    <div
      className={clsx(
        "mt-2 flex flex-wrap items-center gap-0.5 border-t border-white/[0.05] pt-1.5 transition-opacity",
        "opacity-70 sm:opacity-0 sm:group-hover/frame:opacity-100 sm:focus-within:opacity-100",
      )}
    >
      {displayText ? (
        <CopyButton
          text={displayText}
          label="Копировать"
          className="rounded-md px-1.5 py-1 text-[10.5px]"
          iconSize={13}
        />
      ) : null}
      <button
        type="button"
        className="inline-flex items-center gap-1 rounded-md px-1.5 py-1 text-[10.5px] text-ink-400 transition-colors hover:bg-white/[0.06] hover:text-white disabled:opacity-40"
        onClick={startEdit}
        disabled={generating}
        title="Редактировать без генерации"
      >
        <Pencil size={13} />
        Изменить
      </button>
      {!isUser ? (
        <button
          type="button"
          className="inline-flex items-center gap-1 rounded-md px-1.5 py-1 font-mono text-[10.5px] text-ink-400 transition-colors hover:bg-accent-500/10 hover:text-accent-200 disabled:opacity-40"
          onClick={() => setRequestOpen(true)}
          title="Точный снимок запроса: токены по блокам, поиск и итоговые сообщения"
        >
          <Braces size={13} />
          Запрос
        </button>
      ) : null}
      <button
        type="button"
        className="inline-flex items-center gap-1 rounded-md px-1.5 py-1 text-[10.5px] text-accent-300 transition-colors hover:bg-accent-500/10 hover:text-accent-200 disabled:opacity-40"
        onClick={() => setConfirmRun(true)}
        disabled={generating}
        title={
          isUser
            ? "Сгенерировать ответ с этого сообщения (последующие фреймы будут удалены)"
            : "Перегенерировать этот ответ и удалить последующие фреймы"
        }
      >
        <Play size={13} />
        {isUser ? "Ответить отсюда" : "Перегенерировать"}
      </button>
      <button
        type="button"
        className="ml-auto inline-flex items-center gap-1 rounded-md px-1.5 py-1 text-[10.5px] text-ink-500 transition-colors hover:bg-rose-400/10 hover:text-rose-300 disabled:opacity-40"
        onClick={() => setConfirmDelete(true)}
        disabled={generating}
        title="Удалить фрейм"
      >
        <Trash2 size={13} />
        Удалить
      </button>
    </div>
  );

  const confirmDialogs = (
    <>
      <RequestInspectorModal
        open={requestOpen}
        onClose={() => setRequestOpen(false)}
        chatId={chatId}
        requestKey={requestKey}
      />
      <ConfirmDialog
        open={confirmDelete}
        title={isUser ? "Удалить сообщение?" : "Удалить ответ модели?"}
        description={
          <div className="space-y-2">
            <p>
              {isUser
                ? "Сообщение пользователя и его вложения будут удалены из JSON чата."
                : "Ответ модели, блок мыслей и вложения этого фрейма будут удалены из JSON чата."}
            </p>
            <p className="text-ink-400">
              Последующие сообщения останутся на месте. Резервная копия файла будет создана
              автоматически.
            </p>
          </div>
        }
        confirmLabel="Удалить фрейм"
        onConfirm={remove}
        onClose={() => setConfirmDelete(false)}
      />

      <ConfirmDialog
        open={confirmRun}
        title={isUser ? "Сгенерировать ответ отсюда?" : "Перегенерировать ответ?"}
        description={
          <div className="space-y-2">
            <p>
              {isUser
                ? "Модель получит контекст до этого сообщения включительно и создаст новый ответ."
                : "Текущий ответ (включая мысли) будет заменён новым."}
            </p>
            {laterChunks > 0 ? (
              <p className="rounded-lg border border-amber-300/20 bg-amber-300/[0.06] px-2.5 py-2 text-amber-200">
                Будут удалены последующие фреймы: {laterChunks}. Текущая версия файла сохранится в
                резервных копиях.
              </p>
            ) : null}
          </div>
        }
        confirmLabel={isUser ? "Сгенерировать" : "Перегенерировать"}
        danger={false}
        onConfirm={run}
        onClose={() => setConfirmRun(false)}
      />
    </>
  );

  // Легаси-заглушки YouTube (серые `application/octet-stream`) скрыты: их уже
  // показывает карточка ролика, и удалить их можно корзиной на самой карточке.
  const attachmentsBlock: ReactNode = visibleAttachments.length ? (
    <AttachmentGrid chatId={chatId} attachments={visibleAttachments} />
  ) : null;

  // Компактные управляющие плашки steering: чанки с isSteer (чипсы и
  // продолжение из мыслей) рендерятся НЕ громоздким пузырём «Вы», а тонкой
  // строчной строкой-разделителем с короткой меткой. Полный текст инструкции
  // остаётся в чанке (уходит модели), но на экране показывается только label.
  if (isUser && mainChunk?.isSteer) {
    const steerLabel = String(mainChunk.steerLabel || turn.text || "").trim();
    const isResume = mainChunk.steerKind === "resume";
    return (
      <section className="animate-fade-up flex justify-center py-0.5">
        <div
          className={clsx(
            "flex max-w-[min(820px,94%)] items-center gap-1.5 rounded-full border px-3 py-1 text-[11px]",
            isResume
              ? "border-emerald-300/20 bg-emerald-400/[0.06] text-emerald-200/90"
              : "border-sky-300/20 bg-sky-400/[0.06] text-sky-200/90",
          )}
          title={turn.text || steerLabel}
        >
          <span className={clsx("flex-none", isResume ? "text-emerald-300" : "text-sky-300")}>
            {isResume ? "▶" : "↳"}
          </span>
          <span className="truncate">
            {isResume ? steerLabel : `Направление: ${steerLabel}`}
          </span>
        </div>
      </section>
    );
  }

  // Сообщения пользователя: вложения — самостоятельные блоки-фреймы сверху,
  // а текст сообщения идёт отдельным фреймом-плашкой под ними.
  if (isUser) {
    return (
      <section className="group/frame animate-fade-up flex justify-end">
        <div className="ml-auto flex w-full max-w-[min(820px,94%)] flex-col items-end gap-3">
          {!editing ? <YouTubeCards turn={turn} videoIds={youtubeIds} /> : null}
          {!editing ? attachmentsBlock : null}

          <div className="w-full rounded-2xl border border-[#293b63]/80 bg-[#101a31]/75 px-4 py-3 shadow-[0_1px_0_rgba(255,255,255,.03)_inset]">
            {header}
            {editing ? editingBlock : textBody}
            {!editing ? actions : null}
          </div>
        </div>

        {confirmDialogs}
      </section>
    );
  }

  // Ответы модели: без рамок, вложения — вертикальный столбик над текстом.
  return (
    <section className="group/frame animate-fade-up w-full">
      <div className="min-w-0 w-full px-0.5">
        {header}

        <ThinkingBlock turn={turn} chatId={chatId} />

        {editing ? (
          editingBlock
        ) : (
          <>
            {attachmentsBlock}
            {textBody}
          </>
        )}

        {!editing ? actions : null}
      </div>

      {confirmDialogs}
    </section>
  );
}
