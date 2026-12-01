import { Children, isValidElement, useMemo, type MouseEvent, type ReactNode } from "react";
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
 */
function linkifyCitations(text: string, maxIndex: number): string {
  return text
    .split(CODE_SPAN_RE)
    .map((part, index) => {
      if (index % 2 === 1) return part;
      return part.replace(/\[(\d{1,2})\]/g, (match, digits: string) => {
        const n = Number(digits);
        if (n < 1 || n > maxIndex) return match;
        return `[\\[${digits}\\]](cite:${digits})`;
      });
    })
    .join("");
}

export interface CitationSource {
  url: string;
  title: string;
}

function domainOf(url: string): string {
  try {
    return new URL(url).hostname;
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
        const title = source
          ? `${source.title || domainOf(source.url)}\n${source.url}`
          : `Источник ${n}`;
        return (
          <a
            href={href}
            {...props}
            className="cite-badge"
            title={title}
            onClick={(event) => jumpToSource(event, `${idPrefix}-${n}`)}
          >
            {children}
          </a>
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
