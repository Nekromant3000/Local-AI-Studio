import {
  Children,
  isValidElement,
  useEffect,
  useMemo,
  useRef,
  useState,
  type MouseEvent,
  type ReactNode,
} from "react";
import { createPortal } from "react-dom";
import ReactMarkdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";
import remarkMath from "remark-math";
import rehypeKatex from "rehype-katex";
import "katex/dist/katex.min.css";
import clsx from "clsx";
import CodeBlock from "./CodeBlock";

function nodeText(value: ReactNode): string {
  return Children.toArray(value)
    .map((child) => {
      if (typeof child === "string" || typeof child === "number") return String(child);
      if (isValidElement<{ children?: ReactNode }>(child)) return nodeText(child.props.children);
      return "";
    })
    .join("");
}

// Код (фенсы и inline) не линкуем: ссылки-цитаты [N] ищем только в обычном тексте.
const CODE_SPAN_RE = /(```[\s\S]*?```|~~~[\s\S]*?~~~|`[^`\n]*`)/g;

/**
 * Превращает ссылки вида [1], [2] в markdown-ссылки cite:N — их рисует
 * кастомный компонент `a` кликабельными бейджами (Шаг 5.2, Grounding UI).
 * `[N](` НЕ трогаем: это готовая markdown-ссылка вида [3](https://...) — её
 * перехватывает компонент `a` (числовой текст → бейдж с тултипом источника).
 */
function linkifyCitations(text: string, maxIndex: number): string {
  return text
    .split(CODE_SPAN_RE)
    .map((part, index) => {
      if (index % 2 === 1) return part;
      return part.replace(/\[(\d{1,2})\](?!\()/g, (match, digits: string) => {
        const n = Number(digits);
        if (n < 1 || n > maxIndex) return match;
        return `[\\[${digits}\\]](cite:${digits})`;
      });
    })
    .join("");
}

/** Номер сноски из текста ссылки: «3», «[3]» или «\[3\]» → 3; иначе null.
 *  Нужно для markdown-ссылок [3](https://...), которые модель пишет сама. */
function citationLinkNumber(text: string): number | null {
  const normalized = text
    .trim()
    .replace(/\\\[/g, "[")
    .replace(/\\\]/g, "]");
  const match = /^\[?(\d{1,2})\]?$/.exec(normalized);
  if (!match) return null;
  return Number(match[1]);
}

export interface CitationSource {
  url: string;
  title: string;
  /** Расширение LAS ( groundingMetadata web-чанка / search_done): для ховер-тултипа. */
  domain?: string;
  snippet?: string;
  author?: string;
  publishedDate?: string;
}

function domainOf(url: string): string {
  try {
    // Чистый домен без ведущего «www.» (единый вид с MediaGallery/MessageFrame).
    return new URL(url).hostname.replace(/^www\./, "");
  } catch {
    return url;
  }
}

function jumpToSource(event: MouseEvent<HTMLAnchorElement>, id: string) {
  event.preventDefault();
  const target = document.getElementById(id);
  if (!target) return;
  target.scrollIntoView({ behavior: "smooth", block: "center" });
  target.classList.add("cite-flash");
  setTimeout(() => target.classList.remove("cite-flash"), 1600);
}

/** Задержка закрытия тултипа (мс): курсор успевает «переехать» с бейджа на карточку. */
const CITE_TOOLTIP_CLOSE_DELAY = 200;

/**
 * Бейдж сноски [N] с ховер-тултипом источника (Шаг 3: метаданные поиска).
 * Карточка рендерится порталом в body (position:fixed): фавиконка, домен,
 * автор/канал, дата публикации, кликабельный заголовок (новая вкладка) и
 * сниппет в 2–3 строки. Клик по бейджу по-прежнему ведёт к плашке «Источники».
 */
function CitationBadge({
  href,
  n,
  source,
  idPrefix,
  children,
}: {
  href: string;
  n: number;
  source?: CitationSource;
  idPrefix: string;
  children?: ReactNode;
}) {
  const [pos, setPos] = useState<{ x: number; y: number; below: boolean } | null>(null);
  const timerRef = useRef<number | null>(null);

  const clearTimer = () => {
    if (timerRef.current !== null) {
      window.clearTimeout(timerRef.current);
      timerRef.current = null;
    }
  };

  const scheduleHide = () => {
    clearTimer();
    timerRef.current = window.setTimeout(() => setPos(null), CITE_TOOLTIP_CLOSE_DELAY);
  };

  // Пока тултип открыт: скролл/ресайз закрывают его (иначе карточка «уезжает»).
  useEffect(() => {
    if (!pos) return undefined;
    const close = () => {
      clearTimer();
      setPos(null);
    };
    window.addEventListener("scroll", close, true);
    window.addEventListener("resize", close);
    return () => {
      window.removeEventListener("scroll", close, true);
      window.removeEventListener("resize", close);
      clearTimer();
    };
  }, [Boolean(pos)]); // eslint-disable-line react-hooks/exhaustive-deps

  const show = (event: MouseEvent<HTMLAnchorElement>) => {
    clearTimer();
    const rect = event.currentTarget.getBoundingClientRect();
    const half = 168; // половина ширины тултипа (320px) + запас
    const x = Math.min(
      Math.max(rect.left + rect.width / 2, half + 8),
      Math.max(window.innerWidth - half - 8, half + 8),
    );
    // У верхнего края экрана карточка раскрывается вниз, иначе — вверх.
    setPos({ x, y: rect.top < 170 ? rect.bottom : rect.top, below: rect.top < 170 });
  };

  const domain = source ? source.domain || domainOf(source.url) : "";

  return (
    <>
      <a
        href={href}
        className="cite-badge"
        onMouseEnter={show}
        onMouseLeave={scheduleHide}
        onClick={(event) => jumpToSource(event, `${idPrefix}-${n}`)}
      >
        {children}
      </a>
      {pos && source
        ? createPortal(
            <div
              className={pos.below ? "cite-tooltip cite-tooltip-below" : "cite-tooltip"}
              style={{ left: pos.x, top: pos.y }}
              onMouseEnter={clearTimer}
              onMouseLeave={scheduleHide}
            >
              <div className="flex items-center gap-1.5">
                <img
                  src={`https://www.google.com/s2/favicons?domain=${encodeURIComponent(domain)}&sz=32`}
                  alt=""
                  width={16}
                  height={16}
                  className="h-4 w-4 flex-none rounded-sm"
                />
                <span className="truncate text-[10px] font-medium text-ink-300">{domain}</span>
                {source.author ? (
                  <span className="truncate text-[10px] text-ink-500">· {source.author}</span>
                ) : null}
                {source.publishedDate ? (
                  <span className="ml-auto flex-none pl-1.5 text-[9.5px] text-ink-600">
                    {source.publishedDate}
                  </span>
                ) : null}
              </div>
              <a
                href={source.url}
                target="_blank"
                rel="noreferrer noopener"
                className="mt-1 block line-clamp-2 text-[12px] font-medium leading-snug text-sky-200 hover:text-sky-100 hover:underline"
              >
                {source.title || domain}
              </a>
              {source.snippet ? (
                <p className="mt-1 line-clamp-3 text-[11px] leading-snug text-ink-400">
                  {source.snippet}
                </p>
              ) : null}
            </div>,
            document.body,
          )
        : null}
    </>
  );
}

function buildComponents(citations: CitationSource[], idPrefix: string): Components {
  return {
    pre({ children }) {
      const child = Children.toArray(children)[0];
      if (isValidElement<{ className?: string; children?: ReactNode }>(child)) {
        const className = child.props.className || "";
        const language = /language-([^\s]+)/.exec(className)?.[1] || "";
        return <CodeBlock code={nodeText(child.props.children).replace(/\n$/, "")} language={language} />;
      }
      return <pre>{children}</pre>;
    },
    code({ className, children, ...props }) {
      return (
        <code className={className} {...props}>
          {children}
        </code>
      );
    },
    a({ href, children, ...props }) {
      if (href && href.startsWith("cite:")) {
        const n = Number(href.slice(5));
        const source = citations[n - 1];
        return (
          <CitationBadge href={href} n={n} source={source} idPrefix={idPrefix}>
            {children}
          </CitationBadge>
        );
      }
      // Сноски, которые модель оформила как markdown-ссылку [3](https://...):
      // числовой текст в диапазоне источников → тот же бейдж с ховер-тултипом
      // (клик ведёт к плашке «Источники»). Обычные ссылки с цифрами
      // («2024», [10] при 3 источниках и т.п.) не трогаем.
      const n = citationLinkNumber(nodeText(children));
      if (n !== null && n >= 1 && n <= citations.length) {
        return (
          <CitationBadge href={href ?? ""} n={n} idPrefix={idPrefix} source={citations[n - 1]}>
            {children}
          </CitationBadge>
        );
      }
      const external = Boolean(href && /^https?:\/\//i.test(href));
      return (
        <a
          href={href}
          {...props}
          {...(external ? { target: "_blank", rel: "noreferrer noopener" } : {})}
        >
          {children}
        </a>
      );
    },
    img({ src, alt, ...props }) {
      return <img src={src} alt={alt || ""} loading="lazy" {...props} />;
    },
    table({ children, ...props }) {
      return (
        <div className="my-3 overflow-x-auto rounded-lg border border-white/10">
          <table {...props}>{children}</table>
        </div>
      );
    },
    input({ checked, ...props }) {
      return <input type="checkbox" checked={checked} readOnly {...props} />;
    },
  };
}

interface MarkdownViewProps {
  children: string;
  className?: string;
  compact?: boolean;
  /** Источники Grounding: [N] в тексте становятся кликабельными бейджами. */
  citations?: CitationSource[];
  /** Префикс DOM-id списка источников (у каждого сообщения свой). */
  citationIdPrefix?: string;
}

export default function MarkdownView({
  children,
  className,
  compact,
  citations,
  citationIdPrefix = "cite",
}: MarkdownViewProps) {
  const components = useMemo(
    () => buildComponents(citations ?? [], citationIdPrefix),
    [citations, citationIdPrefix],
  );
  const text = citations?.length ? linkifyCitations(children || "", citations.length) : children || "";
  return (
    <div className={clsx(compact ? "prose-compact" : "prose-chat", className)}>
      <ReactMarkdown
        remarkPlugins={[remarkGfm, remarkMath]}
        rehypePlugins={[rehypeKatex]}
        components={components}
      >
        {text}
      </ReactMarkdown>
    </div>
  );
}
