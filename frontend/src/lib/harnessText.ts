/**
 * Вырезание сырых блоков <harness>…</harness> из текста ответа модели для
 * отображения в ленте чата.
 *
 * Подробное ТЗ и вывод CLI-агента уже показываются внутри спойлера карточки
 * «CLI-агент» (HarnessRunFrames), поэтому сырые теги в основном тексте — шум.
 * Во время стриминга закрывающий тег ещё мог не прийти: незакрытый открывающий
 * <harness> вырезается вместе со всем, что идёт после него, до конца строки
 * потока. Регистр и пробелы внутри тегов допускаются (как в бэкенде).
 */

const HARNESS_BLOCK_RE = /<\s*harness\s*>[\s\S]*?<\s*\/\s*harness\s*>/gi;
const HARNESS_UNCLOSED_RE = /<\s*harness\s*>[\s\S]*$/i;

/** Убирает закрытые и незакрытые (стриминг) блоки <harness> из текста. */
export function stripHarnessBlocks(text: string): string {
  if (!text) return "";
  return text
    .replace(HARNESS_BLOCK_RE, "")
    .replace(HARNESS_UNCLOSED_RE, "")
    .trim();
}