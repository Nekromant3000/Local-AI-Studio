import { useState } from "react";
import { ExternalLink, ShoppingBag, Star } from "lucide-react";
import clsx from "clsx";
import type { ProductCard } from "../types";
import { formatNumber } from "../lib/format";
import { api, extractErrorMessage } from "../lib/api";
import { useAppStore } from "../store/useAppStore";

/** Цена «27 189 ₽» (рубли, без копеек — витрина, не бухгалтерия). */
function formatPrice(value?: number | null): string {
  if (typeof value !== "number" || !Number.isFinite(value) || value <= 0) return "";
  return `${formatNumber(value)} ₽`;
}

/** reviewsCount → «1 234 отзыва / отзыв / отзывов» (русские склонения). */
function formatReviews(count?: number | null): string {
  if (typeof count !== "number" || !Number.isFinite(count) || count <= 0) return "";
  const mod100 = count % 100;
  const mod10 = count % 10;
  let word = "отзывов";
  if (mod100 >= 11 && mod100 <= 14) word = "отзывов";
  else if (mod10 === 1) word = "отзыв";
  else if (mod10 >= 2 && mod10 <= 4) word = "отзыва";
  return `${formatNumber(count)} ${word}`;
}

/** Бейдж магазина/продавца: официал — зелёный, сторонний — янтарный. */
function SellerBadge({ card }: { card: ProductCard }) {
  const badge = String(card.sellerBadge ?? "").trim();
  if (!badge) return null;
  const official = badge.startsWith("Офиц.");
  return (
    <span
      className={clsx(
        "badge",
        official
          ? "border-emerald-300/25 bg-emerald-400/[0.08] text-emerald-200"
          : "border-amber-300/25 bg-amber-400/[0.08] text-amber-200",
      )}
      title={card.sellerName ? `Продавец: ${card.sellerName}` : badge}
    >
      {badge}
    </span>
  );
}

/**
 * Этап 3 «Вайб-шопинг»: цветные бейджи предупреждений на карточке.
 * — строки ``card.warning`` (детектор бэкенда: сторонний продавец / отзывы
 *   могут относиться к другой карточке) — розовые, с переносом строк;
 * — ``inStock === false`` — серый «Нет в наличии».
 */
function CardWarnings({ card }: { card: ProductCard }) {
  const warnings = String(card.warning ?? "")
    .split("\n")
    .map((line) => line.trim())
    .filter(Boolean);
  const outOfStock = card.inStock === false;
  if (!warnings.length && !outOfStock) return null;
  return (
    <div className="flex flex-col gap-1">
      {warnings.map((text, index) => (
        <span
          key={`warning-${index}`}
          className="rounded-md border border-rose-300/30 bg-rose-400/[0.10] px-1.5 py-0.5 text-[9.5px] leading-snug text-rose-200"
          title="Бэкенд нашёл расхождение между карточкой и отзывами/продавцом"
        >
          {text}
        </span>
      ))}
      {outOfStock ? (
        <span
          className="self-start rounded-md border border-slate-300/25 bg-slate-400/[0.12] px-1.5 py-0.5 text-[9.5px] font-medium leading-snug text-slate-300"
          title="Магазин сообщает: товара нет в наличии"
        >
          Нет в наличии
        </span>
      ) : null}
    </div>
  );
}

function ProductCardItem({ card }: { card: ProductCard }) {
  const price = formatPrice(card.price);
  const reviews = formatReviews(card.reviewsCount);
  const title = String(card.title ?? "").trim();
  return (
    <div
      className={clsx(
        "flex min-w-0 flex-col overflow-hidden rounded-lg border border-white/[0.08]",
        "bg-white/[0.02] transition-colors hover:border-sky-300/30 hover:bg-sky-400/[0.06]",
      )}
    >
      {/* Квадратная СВЕТЛАЯ подложка под фото: object-contain — товар виден
          целиком, фон площадки не спорит с тёмной темой LAS. */}
      <div className="aspect-square w-full flex-none bg-white/[0.92]">
        {card.image ? (
          <img
            src={card.image}
            alt={title}
            loading="lazy"
            className="h-full w-full object-contain p-2"
          />
        ) : (
          <div className="flex h-full w-full items-center justify-center text-slate-400">
            <ShoppingBag size={26} />
          </div>
        )}
      </div>

      <div className="flex min-w-0 flex-1 flex-col gap-1 px-2.5 py-2">
        <CardWarnings card={card} />

        <span className="line-clamp-2 text-[10.5px] leading-snug text-ink-200" title={title}>
          {title || card.marketplace || card.url}
        </span>

        {price ? (
          <span className="text-[13px] font-semibold text-ink-100">{price}</span>
        ) : card.inStock === true ? (
          <span className="text-[11.5px] font-medium text-emerald-300">В наличии</span>
        ) : card.inStock === false ? (
          <span className="text-[11.5px] text-ink-500">Нет в наличии</span>
        ) : null}

        {(card.sellerBadge || card.sellerName || card.marketplace) && (
          <span className="flex min-w-0 flex-wrap items-center gap-1">
            <SellerBadge card={card} />
            <span className="truncate text-[9.5px] text-ink-500">
              {card.sellerName || card.marketplace || ""}
            </span>
          </span>
        )}

        {typeof card.rating === "number" && card.rating > 0 ? (
          <span className="flex items-center gap-1 text-[9.5px] text-ink-500">
            <Star size={10} className="fill-amber-300 text-amber-300" />
            <span className="text-amber-200">{card.rating.toFixed(1)}</span>
            {reviews ? <span>· {reviews}</span> : null}
          </span>
        ) : null}

        {card.deliveryInfo ? (
          <span className="line-clamp-1 text-[9.5px] text-ink-500" title={card.deliveryInfo}>
            🚚 {card.deliveryInfo}
          </span>
        ) : null}

        {card.reviewsSample?.length ? (
          <details className="mt-0.5">
            <summary className="cursor-pointer text-[9.5px] text-ink-500 hover:text-ink-300">
              Отзывы ({card.reviewsSample.length})
            </summary>
            <div className="mt-1 space-y-1">
              {card.reviewsSample.slice(0, 3).map((review, index) => (
                <div
                  key={`${review.date ?? ""}-${index}`}
                  className="rounded border border-white/[0.06] bg-white/[0.02] px-1.5 py-1"
                >
                  <div className="flex items-center gap-1 text-[9px] text-ink-500">
                    {typeof review.rating === "number" && review.rating > 0 ? (
                      <span className="text-amber-200">★ {review.rating.toFixed(1)}</span>
                    ) : null}
                    {review.author ? <span className="truncate">{review.author}</span> : null}
                    {review.date ? <span className="ml-auto flex-none">{review.date}</span> : null}
                  </div>
                  {review.text ? (
                    <div className="line-clamp-2 text-[9.5px] text-ink-400">{review.text}</div>
                  ) : null}
                </div>
              ))}
            </div>
          </details>
        ) : null}

        <a
          href={card.url}
          target="_blank"
          rel="noreferrer noopener"
          title={card.url}
          className="mt-auto inline-flex items-center gap-1 pt-1 text-[10px] text-accent-300 transition-colors hover:text-accent-200"
        >
          Открыть товар
          <ExternalLink size={10} />
        </a>
      </div>
    </div>
  );
}

/**
 * Витрина «Вайб-шопинг»: сетка карточек товаров над ответом модели (в стиле
 * MediaGallery: rounded-lg, white/[0.02], hover sky). Фото — на квадратной
 * светлой подложке (object-contain), цена крупно или статус наличия, бейдж
 * магазина/продавца, рейтинг «★ 4.8», ссылка «Открыть товар ↗».
 *
 * При `captchaRequired` сверху — плашка с кнопкой открытия видимого Chromium
 * (POST /api/search/open-browser-profile): пользователь проходит капчу в
 * постоянном профиле ./crawl4ai_profile, и cookies достаются фоновому обходу.
 */
export default function ProductCards({
  products,
  captchaRequired,
}: {
  products?: ProductCard[] | null;
  captchaRequired?: boolean | null;
}) {
  const [opening, setOpening] = useState(false);
  const setNotice = useAppStore((state) => state.setNotice);
  const setError = useAppStore((state) => state.setError);
  const cards = (products ?? []).filter((card) => Boolean(card?.url));
  if (!cards.length && !captchaRequired) return null;

  const openBrowserProfile = async () => {
    if (opening) return;
    setOpening(true);
    try {
      const result = await api.openBrowserProfile();
      setNotice(
        result.alreadyOpen
          ? "Окно браузера уже открыто: пройдите капчу в нём"
          : "Окно Chromium открыто: пройдите капчу, профиль сохранится для поиска",
      );
    } catch (error) {
      setError(extractErrorMessage(error) || "Не удалось открыть профиль браузера");
    } finally {
      setOpening(false);
    }
  };

  return (
    <div className="mb-2 space-y-2">
      {captchaRequired ? (
        <div className="flex flex-wrap items-center gap-2 rounded-lg border border-amber-300/25 bg-amber-400/[0.07] px-3 py-2">
          <span className="min-w-0 flex-1 text-[10.5px] leading-snug text-amber-200">
            ⚠️ Сайт запросил капчу — часть товаров могла не загрузиться
          </span>
          <button
            type="button"
            className="btn h-[28px] flex-none px-2 text-[10px]"
            onClick={() => void openBrowserProfile()}
            disabled={opening}
            title="Видимое окно Chromium с постоянным профилем ./crawl4ai_profile"
          >
            ⚠️ Сайт запросил капчу — открыть профиль браузера
          </button>
        </div>
      ) : null}
      {cards.length ? (
        <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-4">
          {cards.map((card, index) => (
            <ProductCardItem key={`${card.url}-${index}`} card={card} />
          ))}
        </div>
      ) : null}
    </div>
  );
}
