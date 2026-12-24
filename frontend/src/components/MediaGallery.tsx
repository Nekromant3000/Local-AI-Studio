import { Globe, Image as ImageIcon, Play } from "lucide-react";
import { extractYoutubeLink } from "../lib/youtube";
import type { SearchMedia, SearchMediaCard } from "../types";

function domainOf(url: string): string {
  try {
    // Чистый домен без ведущего «www.» — фолбэк автор-строки (youtube.com,
    // tiktok.com вместо www.youtube.com).
    return new URL(url).hostname.replace(/^www\./, "");
  } catch {
    return url;
  }
}

// SearXNG местами отдаёт мусорные заголовок/автор («url», «video», «link») —
// под видео-превью такое смотреться хуже домена. Считаем такие значения
// пустыми: фолбэк — чистый домен (никогда сырой URL и никогда буквальный
// «url»).
const GARBAGE_LABELS = new Set(["url", "video", "link", "http", "https", "web"]);

function cleanLabel(value?: string | null): string {
  const text = String(value ?? "").trim();
  if (!text || GARBAGE_LABELS.has(text.toLowerCase())) return "";
  return text;
}

/** Длительность видео: SearXNG отдаёт секунды («4254.0», «655») либо «mm:ss».
 *  Число-секунды форматируем в H:MM:SS / MM:SS (4254.0 → «1:10:54»,
 *  655 → «10:55»); строку «м:сс/ч:мм:сс» оставляем как есть. */
function formatDuration(raw?: string | null): string {
  const value = String(raw ?? "").trim();
  if (!value) return "";
  if (/^\d{1,3}(:\d{2}){1,2}$/.test(value)) return value;
  const seconds = Number(value);
  if (!Number.isFinite(seconds) || seconds < 0) return value;
  const total = Math.round(seconds);
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const secs = total % 60;
  const pad = (n: number) => String(n).padStart(2, "0");
  return hours > 0 ? `${hours}:${pad(minutes)}:${pad(secs)}` : `${minutes}:${pad(secs)}`;
}

/**
 * Превью карточки: thumbnail SearXNG → первое полноразмерное изображение
 * (media.images Crawl4AI) → hqdefault YouTube по video_id ссылки.
 */
function cardThumb(card: SearchMediaCard): string {
  if (card.thumbnail) return card.thumbnail;
  if (card.images?.length) return card.images[0];
  const yt = extractYoutubeLink(card.url);
  return yt ? `https://i.ytimg.com/vi/${yt.id}/hqdefault.jpg` : "";
}

/** Картинка открывается в оригинале: полноразмерное изображение, иначе — страница. */
function imageTarget(card: SearchMediaCard): string {
  return card.images?.length ? card.images[0] : card.url;
}

function VideoCard({ card }: { card: SearchMediaCard }) {
  const thumb = cardThumb(card);
  const durationText = formatDuration(card.duration);
  // Заголовок/автор: мусор («url») и пустота → чистый домен; сырой URL в
  // подписи не показываем (он остаётся в href и тултипе).
  const fallbackLabel = domainOf(card.url);
  const titleText = cleanLabel(card.title) || fallbackLabel;
  const authorText = cleanLabel(card.author) || fallbackLabel;
  return (
    <a
      href={card.url}
      target="_blank"
      rel="noreferrer noopener"
      title={cleanLabel(card.title) || card.url}
      className="group flex w-44 flex-none flex-col overflow-hidden rounded-lg border border-white/[0.08] bg-white/[0.02] transition-colors hover:border-sky-300/30 hover:bg-sky-400/[0.06]"
    >
      <div className="relative h-24 w-full flex-none overflow-hidden bg-[#0a1120]">
        {thumb ? (
          <img src={thumb} alt="" loading="lazy" className="h-full w-full object-cover" />
        ) : (
          <div className="flex h-full w-full items-center justify-center text-ink-600">
            <Globe size={18} />
          </div>
        )}
        <span className="absolute inset-0 flex items-center justify-center bg-black/25 opacity-0 transition-opacity group-hover:opacity-100">
          <span className="flex h-7 w-7 items-center justify-center rounded-full bg-black/60 text-white">
            <Play size={12} fill="currentColor" />
          </span>
        </span>
        {durationText ? (
          <span className="absolute bottom-1 right-1 rounded bg-black/70 px-1 py-px font-mono text-[9px] text-white">
            {durationText}
          </span>
        ) : null}
      </div>
      <div className="flex min-w-0 flex-col gap-0.5 px-2 py-1.5">
        <span className="line-clamp-2 text-[10.5px] leading-snug text-ink-200">
          {titleText}
        </span>
        <span className="truncate text-[9.5px] text-ink-500">
          {authorText}
          {card.publishedDate ? ` · ${card.publishedDate}` : ""}
        </span>
      </div>
    </a>
  );
}

function ImageCard({ card }: { card: SearchMediaCard }) {
  const thumb = cardThumb(card);
  return (
    <a
      href={imageTarget(card)}
      target="_blank"
      rel="noreferrer noopener"
      title={cleanLabel(card.title) || card.url}
      className="group flex w-36 flex-none flex-col overflow-hidden rounded-lg border border-white/[0.08] bg-white/[0.02] transition-colors hover:border-sky-300/30 hover:bg-sky-400/[0.06]"
    >
      <div className="h-24 w-full flex-none overflow-hidden bg-[#0a1120]">
        {thumb ? (
          <img src={thumb} alt="" loading="lazy" className="h-full w-full object-cover" />
        ) : (
          <div className="flex h-full w-full items-center justify-center text-ink-600">
            <ImageIcon size={18} />
          </div>
        )}
      </div>
      <div className="px-2 py-1.5">
        <span className="block truncate text-[10px] text-ink-300">
          {cleanLabel(card.title) || domainOf(card.url)}
        </span>
      </div>
    </a>
  );
}

/**
 * Компактная галерея медиа-карточек (videos / images) над ответом модели.
 * Горизонтальная прокручиваемая полоса: сначала видео (превью, заголовок,
 * канал/дата, длительность), затем картинки (превью → оригинал в новой
 * вкладке). Пустой media рендерится в null.
 *
 * Карточки БЕЗ реального превью (нет thumbnail/images и не извлекается
 * video_id YouTube) в галерею не берём: серый квадрат с иконкой глобуса
 * выглядит сломанным, лучше вообще не показывать.
 */
export default function MediaGallery({ media }: { media?: SearchMedia | null }) {
  const videos = (media?.videos ?? []).filter((card) => Boolean(cardThumb(card)));
  const images = (media?.images ?? []).filter((card) => Boolean(cardThumb(card)));
  if (!videos.length && !images.length) return null;
  return (
    <div className="mb-2 flex gap-2 overflow-x-auto pb-1">
      {videos.map((card, index) => (
        <VideoCard key={`video-${index}-${card.url}`} card={card} />
      ))}
      {images.map((card, index) => (
        <ImageCard key={`image-${index}-${card.url}`} card={card} />
      ))}
    </div>
  );
}
